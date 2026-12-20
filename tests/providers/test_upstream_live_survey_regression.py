from __future__ import annotations

import asyncio
import traceback
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest

from surveycore import RunConfig, SubmissionRequest, SurveyClient
from surveycore._question_metas import to_question_metas
from surveycore.core.questions.default_builder import build_default_question_entries
from surveycore.models import QuestionConfig, SurveyDefinition, SurveyQuestion

SURVEYS = {
    "wjx": "https://v.wjx.cn/vm/ei3sVrE.aspx",
    "qq": "https://wj.qq.com/s2/26070328/fa89/",
    "credamo": "https://www.credamo.com/s/A73QR3ano",
}


def sample_config(provider: str, survey: SurveyDefinition) -> list[QuestionConfig]:
    by_id = {question.provider_question_id: question for question in survey.questions}
    sample_choices: dict[str, int] = {}
    sample_texts: dict[str, list[str]] = {}
    if provider == "wjx":
        source, target = by_id["1"], by_id["2"]
        assert any(rule["jumpto"] == by_id["6"].num for rule in source.jump_rules)
        assert target.display_conditions[0]["condition_question_num"] == source.num
        assert any(rule["terminates_survey"] for rule in target.jump_rules)
        assert by_id["10"].forced_option_index == 0
        assert by_id["14"].text_input_labels == ("姓名", "年龄", "电话")
        assert [by_id[key].display_num for key in ("13", "14", "15", "16")] == [11, 12, 13, 14]
        assert [by_id[key].type_code for key in ("13", "14", "15", "16")] == ["7", "9", "2", "1"]
        sample_choices = {"1": 0, "2": 0, "11": 0}
        sample_texts = {
            "5": ["真实问卷回归测试"],
            "14": ["测试员||22||13800138000"],
            "15": ["本次提交用于验证样卷解析与作答流程。"],
            "16": ["测试员"],
        }
    if provider == "qq":
        source, target = by_id["q-0-abcd"], by_id["q-11-abcd"]
        assert any(rule["jumpto"] == target.num and rule["option_index"] == 2 for rule in source.jump_rules)
        internship = next(question for question in survey.questions if question.title == "实习岗位")
        assert internship.display_conditions[0]["condition_question_num"] == by_id["q-9-abcd"].num
        assert internship.display_conditions[0]["condition_option_indices"] == [0]
        sample_choices = {"q-0-abcd": 0, "q-9-abcd": 0}
        sample_texts = {
            "q-14-4a3b": ["8000-10000"],
            internship.provider_question_id: ["软件测试实习生"],
            "q-17-5301": ["希望增加职业技能培训和校园招聘活动。"],
            "q-19-e8d2": ["建议提供更多实习岗位与就业指导。"],
        }
    if provider == "credamo":
        source, target = by_id["e94c31fa"], by_id["d6004ef9"]
        optional, matrix = by_id["8c304818"], by_id["34d12f97"]
        assert optional.display_num == matrix.display_num == 11
        assert optional.num != matrix.num
        assert any(rule["jumpto"] == target.num and rule["option_index"] == 1 for rule in source.jump_rules)
        assert optional.display_conditions[0]["condition_question_num"] == by_id["f836f863"].num
        assert optional.display_conditions[0]["condition_option_indices"] == [0]
        assert {(item["scope"], item["index"]) for item in source.question_media} >= {("title", None), ("option", 0)}
        assert source.fillable_options == (2, 3)
        sample_choices = {"e94c31fa": 1, "47400aac": 0, "1feb9e1a": 2, "513f8b01": 0}
    entries = build_default_question_entries(
        to_question_metas(survey.questions), survey_url=survey.url, existing_entries=[],
    )
    for entry in entries:
        choice = sample_choices.get(entry.provider_question_id or "")
        if choice is not None:
            weights = [float(index == choice) for index in range(entry.option_count)]
            entry.probabilities = weights
            entry.custom_weights = weights
            entry.distribution_mode = "custom"
        texts = sample_texts.get(entry.provider_question_id or "")
        if texts is not None:
            entry.texts = texts
            entry.text_random_mode = "none"
            entry.multi_text_blank_modes = ["none"] * by_id[entry.provider_question_id or ""].text_inputs
    return [QuestionConfig(**asdict(entry)) for entry in entries]


def test_wjx_sample_config_preserves_full_route_and_required_answers() -> None:
    questions = (
        SurveyQuestion(1, "这是一个单选题", "3", "1", options=2,
                       fillable_options=(0,), jump_rules=({"jumpto": 6},)),
        SurveyQuestion(2, "关联与跳至结尾", "3", "2", options=2,
                       display_conditions=({"condition_question_num": 1},),
                       jump_rules=({"terminates_survey": True},)),
        SurveyQuestion(5, "啥？", "1", "5", text_inputs=1),
        SurveyQuestion(6, "标题", "4", "6", options=3),
        SurveyQuestion(10, "此题请选A选项", "3", "10", options=2,
                       forced_option_index=0),
        SurveyQuestion(11, "标题", "3", "11", options=2),
        SurveyQuestion(13, "请选择", "7", "13", options=2, display_num=11),
        SurveyQuestion(14, "姓名，年龄，电话", "9", "14", text_inputs=3,
                       text_input_labels=("姓名", "年龄", "电话"), is_multi_text=True,
                       display_num=12),
        SurveyQuestion(15, "简答题", "2", "15", text_inputs=1, display_num=13),
        SurveyQuestion(16, "您的姓名", "1", "16", text_inputs=1,
                       text_input_labels=("姓名",), display_num=14),
    )
    survey = SurveyDefinition("wjx", "example", SURVEYS["wjx"], questions)
    entries = {entry.provider_question_id: entry for entry in sample_config("wjx", survey)}
    for question_id in ("1", "2", "10", "11"):
        assert entries[question_id].probabilities == [1.0, 0.0]
        assert entries[question_id].distribution_mode == "custom"
    assert entries["1"].fillable_option_indices == [0]
    assert entries["14"].texts == ["测试员||22||13800138000"]
    assert entries["14"].multi_text_blank_modes == ["none"] * 3
    assert entries["16"].texts == ["测试员"]
    assert entries["16"].text_random_mode == "none"
    assert entries["5"].texts == ["真实问卷回归测试"]
    assert entries["15"].texts == ["本次提交用于验证样卷解析与作答流程。"]


def test_qq_sample_config_includes_internship_and_salary_range() -> None:
    questions = (
        SurveyQuestion(1, "您的学历阶段名", "3", "q-0-abcd", options=3,
                       jump_rules=({"jumpto": 16, "option_index": 2},)),
        SurveyQuestion(7, "期望税前月薪范围", "1", "q-14-4a3b", text_inputs=1),
        SurveyQuestion(10, "是否已有实习经历", "3", "q-9-abcd", options=2),
        SurveyQuestion(11, "实习岗位", "1", "q-24-Vd6v", text_inputs=1,
                       display_conditions=({"condition_question_num": 10,
                                            "condition_option_indices": [0]},)),
        SurveyQuestion(14, "最希望学校提供的就业支持", "1", "q-17-5301", text_inputs=1),
        SurveyQuestion(15, "其他就业相关建议", "1", "q-19-e8d2", text_inputs=1),
        SurveyQuestion(16, "您认为当前就业形势", "3", "q-11-abcd", options=5),
    )
    survey = SurveyDefinition("qq", "大学生就业意向调研问卷", SURVEYS["qq"], questions)
    entries = {entry.provider_question_id: entry for entry in sample_config("qq", survey)}
    assert entries["q-0-abcd"].probabilities == [1.0, 0.0, 0.0]
    assert entries["q-9-abcd"].probabilities == [1.0, 0.0]
    assert entries["q-14-4a3b"].texts == ["8000-10000"]
    assert entries["q-24-Vd6v"].texts == ["软件测试实习生"]
    assert entries["q-17-5301"].texts == ["希望增加职业技能培训和校园招聘活动。"]
    assert entries["q-19-e8d2"].texts == ["建议提供更多实习岗位与就业指导。"]


async def run_case(provider: str, url: str) -> None:
    async with asyncio.timeout(240), httpx.AsyncClient(
        timeout=60,
        follow_redirects=True,
    ) as http:
        client = SurveyClient(http)
        survey = await client.parse(url)
        if survey.provider != provider or not survey.questions:
            raise RuntimeError(f"{provider}: 解析结果平台不匹配或没有题目")

        config = RunConfig(
            url=url,
            provider=provider,
            target=1,
            concurrency=1,
            answer_duration=(0, 0),
            submit_interval=(0, 0),
            questions=sample_config(provider, survey),
            reliability_mode=provider != "credamo",
        )
        result = await client.submit(SubmissionRequest(config=config, survey=survey))
        if not result.success:
            raise RuntimeError(f"{provider}: {result.error}")
        print(f"[PASS] {provider}: submitted 1 response", flush=True)


async def run_regression() -> int:
    results = await asyncio.gather(
        *(run_case(provider, url) for provider, url in SURVEYS.items()),
        return_exceptions=True,
    )
    failed = False
    for provider, result in zip(SURVEYS, results, strict=True):
        if isinstance(result, BaseException):
            failed = True
            print(f"[FAIL] {provider}", flush=True)
            traceback.print_exception(result)
    return int(failed)


@pytest.mark.parametrize(
    ("parse_failure", "submit_failure"),
    [(None, None), (None, "wjx"), (None, "qq"), (None, "credamo"), ("wjx", None)],
)
@pytest.mark.asyncio
async def test_live_survey_regression(
    monkeypatch: pytest.MonkeyPatch, parse_failure: str | None, submit_failure: str | None
) -> None:
    providers = {url: provider for provider, url in SURVEYS.items()}
    parsed: list[str] = []
    submitted: list[SubmissionRequest] = []

    class Client:
        def __init__(self, http: httpx.AsyncClient) -> None:
            self.http = http

        async def parse(self, url: str) -> SimpleNamespace:
            provider = providers[url]
            parsed.append(provider)
            if provider == parse_failure:
                raise RuntimeError("unparseable survey")
            return SimpleNamespace(provider=provider, questions=(object(),))

        async def submit(self, request: SubmissionRequest) -> SimpleNamespace:
            submitted.append(request)
            return SimpleNamespace(
                success=request.config.provider != submit_failure,
                error="submission rejected",
            )

    monkeypatch.setitem(globals(), "SurveyClient", Client)
    monkeypatch.setitem(globals(), "sample_config", lambda provider, survey: [])

    assert await run_regression() == int(parse_failure is not None or submit_failure is not None)
    assert sorted(parsed) == ["credamo", "qq", "wjx"]
    expected = {"credamo", "qq", "wjx"} - {parse_failure}
    assert len(submitted) == len(expected)
    assert {request.config.provider for request in submitted} == expected
    for request in submitted:
        assert request.config.target == request.config.concurrency == 1
        assert request.survey is not None
        assert request.survey.provider == request.config.provider


def main() -> int:
    return asyncio.run(run_regression())


if __name__ == "__main__":
    raise SystemExit(main())
