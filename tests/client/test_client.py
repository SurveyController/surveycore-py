import re
from datetime import datetime
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import pytest

import surveycore.client as client_module
from surveycore import (
    QuestionConfig,
    RunConfig,
    SubmissionRequest,
    SubmissionResult,
    SurveyClient,
    SurveyDefinition,
    SurveyParseError,
    SurveyQuestion,
    SurveyUnavailableError,
    UnsupportedSurveyError,
)
from surveycore.core.task import ExecutionState
from surveycore.providers import http_progress
from surveycore.providers.common import detect_survey_provider, normalize_survey_parse_url
from surveycore.providers.errors import SurveyNotOpenError, SurveyPausedError, SurveyStoppedError


def test_url_detection_and_normalization() -> None:
    assert detect_survey_provider("wjx.cn/vj/example.aspx", default="") == "wjx"
    assert detect_survey_provider("https://wj.qq.com/s1/123/abc", default="") == "qq"
    assert detect_survey_provider("https://www.credamo.com/s/example_", default="") == "credamo"
    assert normalize_survey_parse_url("wjx.cn/vj/example.aspx").startswith("https://")
    assert detect_survey_provider("https://wjx.cn.evil.example/vj/example.aspx", default="") == ""


@pytest.mark.asyncio
async def test_client_keeps_callers_client_open() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="")))
    SurveyClient(client)
    await client.get("https://example.test")
    assert not client.is_closed
    await client.aclose()
    assert client.is_closed


@pytest.mark.asyncio
async def test_parse_rejects_unknown_url_without_request() -> None:
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(UnsupportedSurveyError):
            await SurveyClient(http_client).parse("https://example.invalid/survey")
    assert not called


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [2, 3])
async def test_parse_tencent_checks_meta_status(status: int) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        requests.append(endpoint)
        if endpoint == "session":
            data = {}
        elif endpoint == "meta":
            data = {"status": status, "title": "问卷已停止", "started_on": 1796659200}
        else:
            assert endpoint == "questions"
            data = {"code": 0, "questions": [{"id": "q-1", "type": "text", "title": "题目"}]}
        return httpx.Response(200, json={"code": "OK", "status": 1, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SurveyClient(http)
        url = "https://wj.qq.com/s2/123/hash/"
        if status == 3:
            with pytest.raises(SurveyUnavailableError) as caught:
                await client.parse(url)
            assert isinstance(caught.value.__cause__, SurveyStoppedError)
            assert requests == ["session", "meta"]
        else:
            survey = await client.parse(url)
            assert len(survey.questions) == 1
            assert requests == ["session", "meta", "questions"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("started_on", "expected"), [
    (1796659200, "2026-12-08T00:00:00+08:00"),
    (None, None),
    (10**20, None),
])
async def test_parse_tencent_reports_scheduled_opening(
    started_on: int | None, expected: str | None,
) -> None:
    requests: list[str] = []
    responses = {
        "session": {},
        "meta": {"status": 2, "started_on": started_on, "answer_by_schedule": False},
        "questions": {"code": 20001, "questions": [], "registration_redirect_url": ""},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        requests.append(endpoint)
        return httpx.Response(200, json={"code": "OK", "status": 1, "data": responses[endpoint]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(SurveyUnavailableError) as caught:
            await SurveyClient(http).parse("https://wj.qq.com/s2/123/hash/")

    cause = caught.value.__cause__
    assert isinstance(cause, SurveyNotOpenError)
    assert cause.opens_at == (datetime.fromisoformat(expected) if expected else None)
    if expected:
        assert "2026-12-08 00:00:00（北京时间）" in str(caught.value)
    assert requests == ["session", "meta", "questions"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "paused"), [(1, True), (2, False), (True, False)])
async def test_parse_credamo_checks_detail_status(status: int | bool, paused: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/survey/noauth/detail/get/demoano"
        return httpx.Response(200, json={
            "success": True,
            "data": {
                "surveyStatus": status,
                "surveyName": "问卷已暂停",
                "blocks": [{"blockElements": [
                    {"qstId": 1, "questionId": "q1", "qstNo": "Q1", "questionType": 1},
                ]}],
            },
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SurveyClient(http)
        url = "https://www.credamo.com/s/demoano"
        if paused:
            with pytest.raises(SurveyUnavailableError) as caught:
                await client.parse(url)
            assert isinstance(caught.value.__cause__, SurveyPausedError)
        else:
            survey = await client.parse(url)
            assert len(survey.questions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker_html", "allow_weixin"),
    [
        ("<script>var allowWeiXin=1;</script>", True),
        ("<script>var allowWeiXin = 0;</script>", False),
        ("<script>var allowWeiXin=10;</script>", None),
        ("<p>var allowWeiXin=1;</p>", None),
        ("", None),
    ],
)
async def test_parse_wjx_returns_public_definition(
    marker_html: str, allow_weixin: bool | None,
) -> None:
    html = """
    <html><head><title>集成测试 - 问卷星</title></head><body>
      <div id="divQuestion"><fieldset>
        <div topic="1" id="div1" type="3">
          <div class="topichtml">1. 选择</div>
          <div class="ui-controlgroup"><div><span class="label">甲</span></div><div><span class="label">乙</span></div></div>
        </div>
      </fieldset></div>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.wjx.cn"
        return httpx.Response(200, text=html.replace("</head>", f"{marker_html}</head>"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        definition = await SurveyClient(http_client).parse("https://www.wjx.cn/vj/integration.aspx")

    assert definition.provider == "wjx"
    assert definition.title == "集成测试"
    assert definition.allow_weixin is allow_weixin
    assert definition.questions[0].type_code == "3"
    assert definition.questions[0].provider_type == "3"
    assert definition.questions[0].option_texts == ("甲", "乙")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_choice", "second_choice", "expected"),
    [
        pytest.param(1, 2, "1$1}2$2}3$-3}4$}5$(跳过)^(跳过)^(跳过)}6$(跳过)}7$(跳过)", id="end"),
        pytest.param(1, 1, "1$1}2$1}3$1}4$}5$张三^28^13800000000}6$简答内容}7$李四", id="continue"),
        pytest.param(2, 2, "1$2}2$-3}3$1}4$}5$张三^28^13800000000}6$简答内容}7$李四", id="hidden"),
    ],
)
async def test_wjx_submit_with_related_question_and_jump_to_end(
    first_choice: int, second_choice: int, expected: str,
) -> None:
    url = "https://v.wjx.cn/vm/branch.aspx"
    html = """
    <div id="divQuestion"><fieldset>
      <div topic="1" type="3">
        <div class="ui-controlgroup">
          <div><input type="radio" value="1"><span class="label">显示</span></div>
          <div><input type="radio" value="2"><span class="label">隐藏</span></div>
        </div>
      </div>
      <div topic="2" type="3" relation="1,1" style="display:none;" hasjump="1">
        <div class="ui-controlgroup">
          <div><input type="radio" value="1"><span class="label">选项一</span></div>
          <div><input type="radio" value="2" jumpto="1"><span class="label">选项二</span></div>
        </div>
      </div>
      <div topic="3" type="3"><input type="radio" value="1"></div>
      <div topic="4" type="9" gapfill="1" relation="0" style="display:none;"></div>
      <div topic="5" type="9" gapfill="1" req="1">
        姓名：<input type="text" style="display:none" id="q5_1">
        <label class="textEdit"><span class="textCont" contenteditable="true"></span></label>
        年龄：<input type="text" style="display:none" id="q5_2">
        <label class="textEdit"><span class="textCont" contenteditable="true"></span></label>岁
        <div style="margin-top:8px;"></div>电话：<input type="text" style="display:none" id="q5_3">
        <label class="textEdit"><span class="textCont" contenteditable="true"></span></label>
      </div>
      <div topic="6" type="2" req="1"><textarea id="q6"></textarea></div>
      <div topic="7" type="1" req="1"><input type="text" id="q7" verify="姓名"></div>
    </fieldset></div>
    """
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=html)
        assert request.method == "POST"
        assert request.url.path == "/joinnew/processjq.ashx"
        posted.extend(parse_qs(request.content.decode())["submitdata"])
        return httpx.Response(200, text="10〒/wjx/join/complete.aspx")

    questions = [
        QuestionConfig("single", [int(first_choice == n) for n in (1, 2)], option_count=2, question_num=1),
        QuestionConfig("single", [int(second_choice == n) for n in (1, 2)], option_count=2, question_num=2),
        QuestionConfig("single", [1], option_count=1, question_num=3),
        QuestionConfig("multi_text", [1], texts=["张三||28||13800000000"], question_num=5),
        QuestionConfig("text", [1], texts=["简答内容"], question_num=6),
        QuestionConfig("text", [1], texts=["李四"], question_num=7),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = SurveyClient(http_client)
        survey = await client.parse(url)
        config = RunConfig(url=url, questions=questions, reliability_mode=False)
        result = await client.submit(SubmissionRequest(config, survey))

    assert result.success, result.error
    assert posted == [expected]
    assert [question.num for question in survey.questions] == [1, 2, 3, 5, 6, 7]
    assert [question.text_inputs for question in survey.questions[-3:]] == [3, 1, 1]
    assert survey.questions[-3].text_input_labels == ("姓名", "年龄", "电话")
    assert survey.questions[-1].text_input_labels == ("姓名",)


@pytest.mark.asyncio
async def test_wjx_name_question_default_uses_name_text() -> None:
    url = "https://v.wjx.cn/vm/name.aspx"
    html = """
    <div id="divQuestion"><div topic="1" type="1" req="1">
      <input type="text" id="q1" verify="姓名">
    </div></div>
    """
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=html)
        posted.extend(parse_qs(request.content.decode())["submitdata"])
        return httpx.Response(200, text="10〒/wjx/join/complete.aspx")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        results = [result async for result in SurveyClient(http_client).run(RunConfig(url=url))]

    assert len(results) == 1 and results[0].success
    assert len(posted) == 1
    assert re.fullmatch(r"1\$[\u3400-\u4db5\u4e00-\u9fcb·]{2,15}", posted[0])


@pytest.mark.asyncio
async def test_parse_classifies_provider_errors(monkeypatch) -> None:
    async def unavailable(_url):
        raise SurveyStoppedError("停止状态")

    async def broken(_url):
        raise RuntimeError("响应格式损坏，原文提到了问卷已停止")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        client = SurveyClient(http_client)
        monkeypatch.setattr(client_module, "parse_survey", unavailable)
        with pytest.raises(SurveyUnavailableError, match="停止状态"):
            await client.parse("https://www.wjx.cn/vj/error.aspx")

        monkeypatch.setattr(client_module, "parse_survey", broken)
        with pytest.raises(SurveyParseError, match="响应格式损坏"):
            await client.parse("https://www.wjx.cn/vj/error.aspx")


@pytest.mark.asyncio
async def test_parse_preserves_wjx_scheduled_opening_time() -> None:
    html = (
        '<script>var nowTime = "2026-12-07 22:53:06";</script>'
        '<div id="divstarttime" left="172733"></div>'
        '<script>var isRunning=1;</script>'
    )
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text=html))
    async with httpx.AsyncClient(transport=transport) as http_client:
        with pytest.raises(SurveyUnavailableError, match="2026-12-09 22:51:59") as caught:
            await SurveyClient(http_client).parse("https://www.wjx.cn/vm/scheduled.aspx")
    cause = caught.value.__cause__
    assert isinstance(cause, SurveyNotOpenError)
    assert cause.opens_at is not None
    assert cause.opens_at.isoformat() == "2026-12-09T22:51:59+08:00"


def test_resolve_provider_rejects_unknown_and_mismatched_configuration() -> None:
    with pytest.raises(UnsupportedSurveyError, match="不支持"):
        SurveyClient._resolve_provider(RunConfig(url="https://example.invalid"))
    with pytest.raises(UnsupportedSurveyError, match="不一致"):
        SurveyClient._resolve_provider(
            RunConfig(url="https://www.wjx.cn/vj/demo.aspx", provider="qq")
        )
    assert (
        SurveyClient._resolve_provider(RunConfig(url="https://wj.qq.com/s/123", provider="qq"))
        == "qq"
    )


@pytest.mark.asyncio
async def test_submit_builds_one_attempt_and_preserves_failure_as_result(monkeypatch) -> None:
    captured = []

    async def successful_fill(execution, state, **kwargs):
        captured.append((execution, state, kwargs))
        return True

    config = RunConfig(
        url="https://www.wjx.cn/vj/demo.aspx",
        provider="wjx",
        target=8,
        concurrency=4,
        questions=[
            QuestionConfig(
                question_type="single",
                probabilities=[1, 0],
                question_num=1,
                option_count=2,
            )
        ],
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        client = SurveyClient(http_client)
        monkeypatch.setattr(client_module, "fill_survey_http", successful_fill)
        success = await client.submit(config)

        async def failing_fill(*_args, **_kwargs):
            raise RuntimeError("提交端拒绝")

        monkeypatch.setattr(client_module, "fill_survey_http", failing_fill)
        failure = await client.submit(SubmissionRequest(config=config))

    execution, state, kwargs = captured[0]
    assert success.success is True and success.error is None
    assert execution.target_num == 8
    assert execution.num_threads == 4
    assert execution.question_config_index_map == {1: ("single", 0)}
    assert state.config is execution
    assert kwargs["provider"] == "wjx"
    assert kwargs["thread_name"] == "surveycore"
    assert failure.success is False and failure.error == "提交端拒绝"


@pytest.mark.asyncio
async def test_submit_preserves_legacy_string_question_number(monkeypatch) -> None:
    async def fill(execution, *_args, **_kwargs):
        assert execution.questions_metadata[1].num == 1
        assert execution.question_config_index_map == {1: ("single", 0)}
        return True

    url = "https://www.wjx.cn/vj/demo.aspx"
    question = SurveyQuestion(num=cast(Any, "1"), title="选择", type_code="3", options=2)
    survey = SurveyDefinition(provider="wjx", title="测试", url=url, questions=(question,))
    request = SubmissionRequest(config=RunConfig(url=url), survey=survey)
    monkeypatch.setattr(client_module, "fill_survey_http", fill)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        result = await SurveyClient(http_client).submit(request)

    assert result.success is True


@pytest.mark.asyncio
async def test_submit_reports_unconfirmed_provider_result(monkeypatch) -> None:
    async def unconfirmed(*_args, **_kwargs):
        return False

    config = RunConfig(url="https://wj.qq.com/s/123", provider="qq")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        monkeypatch.setattr(client_module, "fill_survey_http", unconfirmed)
        result = await SurveyClient(http_client).submit(config)

    assert result.provider == "qq"
    assert result.success is False
    assert result.error == "平台未确认提交成功"


@pytest.mark.asyncio
async def test_submit_omits_display_delay_and_keeps_progress_updates(monkeypatch) -> None:
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    async def fill(_execution, state, *, thread_name, **_kwargs):
        await http_progress.update_http_submit_step(state, thread_name, "提交问卷")
        assert state.thread_progress[thread_name].step_current == 3
        return True

    monkeypatch.setattr(http_progress.asyncio, "sleep", sleep)
    monkeypatch.setattr(client_module, "fill_survey_http", fill)
    config = RunConfig(url="https://wj.qq.com/s/123", provider="qq")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        result = await SurveyClient(http_client).submit(config)

    assert result.success
    assert sleeps == []
    await http_progress.update_http_submit_step(ExecutionState(), "desktop", "提交问卷")
    assert sleeps == [http_progress.HTTP_SUBMIT_STEP_MIN_VISIBLE_SECONDS]


@pytest.mark.asyncio
async def test_submit_normalizes_url_before_provider_http_runtime(monkeypatch) -> None:
    captured = []

    async def fake_fill(execution, *_args, **_kwargs):
        captured.append(execution)
        return True

    config = RunConfig(url="www.wjx.cn/vj/demo.aspx", provider="wjx")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        monkeypatch.setattr(client_module, "fill_survey_http", fake_fill)
        result = await SurveyClient(http_client).submit(config)

    assert result.success is True
    assert captured[0].url == "https://www.wjx.cn/vj/demo.aspx"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allow_weixin", "config_ratios", "expected_wechat"),
    [
        (True, {"wechat": 10, "mobile": 45, "pc": 45}, 100),
        (False, {"wechat": 10, "mobile": 45, "pc": 45}, 10),
        (None, {"wechat": 10, "mobile": 45, "pc": 45}, 10),
    ],
)
async def test_submit_forces_weixin_ua_ratio_for_weixin_only_survey(
    monkeypatch, allow_weixin: bool | None, config_ratios: dict, expected_wechat: int
) -> None:
    captured: list[Any] = []

    async def fake_fill(execution, *_args, **_kwargs):
        captured.append(execution)
        return True

    url = "https://www.wjx.cn/vj/demo.aspx"
    survey = SurveyDefinition(
        provider="wjx",
        title="测试",
        url=url,
        questions=(),
        allow_weixin=allow_weixin,
    )
    config = RunConfig(url=url, provider="wjx", user_agent_ratios=config_ratios)
    monkeypatch.setattr(client_module, "fill_survey_http", fake_fill)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        await SurveyClient(http_client).submit(SubmissionRequest(config=config, survey=survey))

    ratios = captured[0].user_agent_ratios
    assert ratios["wechat"] == expected_wechat
    if allow_weixin is True:
        assert ratios["mobile"] == 0
        assert ratios["pc"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("weixin_only", "random_ua", "ratios", "expected_source"),
    [
        (True, False, {"wechat": 0, "mobile": 0, "pc": 100}, "微信"),
        (False, False, {"wechat": 100, "mobile": 0, "pc": 0}, "直链访问"),
        (False, True, {"wechat": 100, "mobile": 0, "pc": 0}, "微信"),
        (False, True, {"wechat": 0, "mobile": 100, "pc": 0}, "手机访问"),
        (False, True, {"wechat": 0, "mobile": 0, "pc": 100}, "直链访问"),
    ],
)
async def test_submission_sends_selected_headers_and_channel(
    weixin_only, random_ua, ratios, expected_source,
) -> None:
    url = "https://v.wjx.cn/vm/demo.aspx"
    html = '<div id="divQuestion"><fieldset><div topic="1" type="3"><input type="radio" value="1"></div></fieldset></div>'
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, text=html)
        assert request.url.params["source"] == expected_source
        if expected_source == "微信":
            assert request.url.params["iwx"] == "1"
        else:
            assert "iwx" not in request.url.params
        return httpx.Response(200, text="10〒/wjx/join/complete.aspx")

    survey = SurveyDefinition(
        provider="wjx", title="微信问卷", url=url, allow_weixin=weixin_only,
        questions=(SurveyQuestion(num=1, title="单选", type_code="3", options=1),),
    )
    config = RunConfig(
        url=url, reliability_mode=False,
        random_user_agent=random_ua, user_agent_ratios=ratios,
        questions=[QuestionConfig("single", probabilities=[1], option_count=1)],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await SurveyClient(http).submit(SubmissionRequest(config, survey))
    assert result.success, result.error
    assert len(requests) == 2
    assert requests[0].headers["User-Agent"] == requests[1].headers["User-Agent"]
    ua = requests[0].headers["User-Agent"]
    assert ("MicroMessenger/" in ua) == (expected_source == "微信")
    assert ("Mobile" in ua) == (expected_source != "直链访问")


@pytest.mark.asyncio
async def test_run_parses_once_submits_each_attempt_and_applies_interval(monkeypatch) -> None:
    survey = SurveyDefinition(
        provider="wjx",
        title="测试问卷",
        url="https://www.wjx.cn/vj/demo.aspx",
        questions=(SurveyQuestion(num=1, title="单选", type_code="3", options=2),),
    )
    submitted = []
    sleeps = []
    config = RunConfig(
        url=survey.url,
        provider="wjx",
        target=3,
        concurrency=1,
        submit_interval=(2, 4),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as http_client:
        client = SurveyClient(http_client)

        async def fake_parse(url):
            assert url == survey.url
            return survey

        async def fake_submit(request):
            submitted.append(request)
            return SubmissionResult(0, "wjx", True, 0.01)

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        monkeypatch.setattr(client, "parse", fake_parse)
        monkeypatch.setattr(client, "submit", fake_submit)
        monkeypatch.setattr(client_module.random, "uniform", lambda low, high: (low + high) / 2)
        monkeypatch.setattr(client_module.asyncio, "sleep", fake_sleep)

        results = [result async for result in client.run(config)]

    assert [result.attempt for result in results] == [1, 2, 3]
    assert sleeps == [3.0, 3.0]
    assert len(submitted) == 3
    assert all(request.config.target == 1 for request in submitted)
    assert all(request.survey is survey for request in submitted)


@pytest.mark.asyncio
async def test_run_uses_one_joint_sample_per_attempt(monkeypatch) -> None:
    url = "https://www.wjx.cn/vj/demo.aspx"
    config = RunConfig(
        url=url, target=20, concurrency=4,
        questions=[QuestionConfig("scale", option_count=5, probabilities=[1, 2, 3, 4, 0]) for _ in range(3)],
    )
    plans = []

    async def parse(url):
        return SurveyDefinition(provider="wjx", title="测试", url=url, questions=())

    async def fill(*args, psycho_plan, **kwargs):
        await client_module.asyncio.sleep(0)
        plans.append(psycho_plan)
        return True

    async with httpx.AsyncClient() as http_client:
        client = SurveyClient(http_client)
        monkeypatch.setattr(client, "parse", parse)
        monkeypatch.setattr(client_module, "fill_survey_http", fill)
        results = [result async for result in client.run(config)]
    assert len(results) == 20
    assert sorted(plan.sample_index for plan in plans) == list(range(20))
    for q in range(1, 4):
        choices = [plan.get_choice(q) for plan in plans]
        assert [choices.count(i) for i in range(5)] == [2, 4, 6, 8, 0]


def test_execution_config_propagates_credamo_answer_datetime_window() -> None:
    from surveycore import ConfigError
    from surveycore.credamo.provider.http_runtime import _sample_answer_start_time_ms

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    client = SurveyClient(http_client)
    config = RunConfig(
        url="https://www.credamo.com/s/demo_",
        provider="credamo",
        answer_datetime_window=("2026-01-01", "2026-01-02"),
    )
    execution = client._execution_config(config, None)
    expected_start = int(datetime.fromisoformat("2026-01-01").timestamp() * 1000)
    expected_end = int(datetime.fromisoformat("2026-01-02").timestamp() * 1000)
    assert execution.answer_datetime_window_ms == (expected_start, expected_end)

    sampled = _sample_answer_start_time_ms(
        execution,
        init_started_at_ms=123,
        duration_seconds=10.0,
    )
    assert expected_start <= sampled <= expected_end - 10_000

    with pytest.raises(ConfigError):
        client._execution_config(
            RunConfig(
                url="https://www.credamo.com/s/demo_",
                provider="credamo",
                answer_datetime_window=("2026-01-02", "2026-01-01"),
            ),
            None,
        )
    with pytest.raises(ConfigError):
        client._execution_config(
            RunConfig(
                url="https://www.credamo.com/s/demo_",
                provider="credamo",
                answer_datetime_window=("2026-01-01", ""),
            ),
            None,
        )


@pytest.mark.parametrize(
    ("provider", "url"),
    [
        ("qq", "https://wj.qq.com/s2/12345/abcd/"),
        ("credamo", "https://www.credamo.com/s/demo_"),
    ],
)
def test_execution_config_preserves_provider_on_metas_and_default_entries(
    provider: str, url: str
) -> None:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(200)))
    client = SurveyClient(http_client)
    survey = SurveyDefinition(
        provider=provider,
        title="平台归属测试",
        url=url,
        questions=(
            SurveyQuestion(
                num=1,
                title="单选题",
                type_code="3",
                provider_page_id="p",
                provider_question_id="q",
                options=2,
                option_texts=("A", "B"),
            ),
        ),
    )
    execution = client._execution_config(RunConfig(url=url, provider=provider), survey)
    assert execution.survey_provider == provider
    assert execution.questions_metadata[1].provider == provider
    assert execution.question_entries[0].survey_provider == provider
    assert f"{provider}:p:q" in execution.provider_question_config_index_map
    assert "wjx:p:q" not in execution.provider_question_config_index_map
