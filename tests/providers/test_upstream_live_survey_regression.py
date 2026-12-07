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
from surveycore.models import QuestionConfig, SurveyDefinition

SURVEYS = {
    "wjx": "https://v.wjx.cn/vm/ei3sVrE.aspx",
    "qq": "https://wj.qq.com/s2/26070328/fa89/",
    "credamo": "https://www.credamo.com/s/A73QR3ano",
}


def sample_config(provider: str, survey: SurveyDefinition) -> list[QuestionConfig]:
    by_id = {question.provider_question_id: question for question in survey.questions}
    if provider == "wjx":
        source, target = by_id["1"], by_id["2"]
        assert any(rule["jumpto"] == by_id["6"].num for rule in source.jump_rules)
        assert target.display_conditions[0]["condition_question_num"] == source.num
        assert any(rule["terminates_survey"] for rule in target.jump_rules)
    if provider == "qq":
        source, target = by_id["q-0-abcd"], by_id["q-11-abcd"]
        assert any(rule["jumpto"] == target.num and rule["option_index"] == 2 for rule in source.jump_rules)
        internship = next(question for question in survey.questions if question.title == "实习岗位")
        assert internship.display_conditions[0]["condition_question_num"] == by_id["q-9-abcd"].num
        assert internship.display_conditions[0]["condition_option_indices"] == [0]
    if provider != "credamo":
        return []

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
    return [QuestionConfig(**asdict(entry)) for entry in entries]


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
