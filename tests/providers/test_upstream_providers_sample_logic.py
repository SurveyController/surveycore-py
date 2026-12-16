from __future__ import annotations

import json

import httpx
import pytest

from surveycore import RunConfig, SurveyClient
from surveycore._question_metas import to_question_metas
from surveycore.core.task import ExecutionState
from surveycore.credamo.provider.http_runtime import (
    _answer_payload_items,
    _build_actions,
    _raw_questions_for_submission,
)
from surveycore.credamo.provider.parser import _attach_credamo_logic
from surveycore.providers.answering import AnswerAction
from surveycore.providers.contracts import ensure_survey_question_metas
from surveycore.providers.http_logic import build_http_logic_plan


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["q-4", "END"])
@pytest.mark.parametrize("source_type", ["radio", "checkbox"])
@pytest.mark.parametrize(("degree", "internship", "expected"), [
    (2, 0, [1, 4]),
    (1, 0, [1, 4]),
    (0, 0, [1, 2, 3, 4]),
    (0, 1, [1, 2, 4]),
    (0, 2, [1, 2, 3, 4]),
])
async def test_tencent_meta_rule_resolves_option_and_question_ids(
    degree, internship, expected, destination, source_type,
):
    statements = []
    for subject, action in [
        (["q-1::o-b", "q-1::o-c"], {"action": "BranchToAction", "from": "q-1", "to": destination, "objects": []}),
        (["q-2::o-a", "q-2::o-c"], {"action": "ShowAction", "objects": ["q-3"]}),
    ]:
        statements.append({
            "type": "ConditionStatement",
            "condition": [{"condition": {"subjects": subject, "action": "selectOn", "operator": "&&"}, "operator": "&&"}],
            "expects": [action],
        })
    rule = json.dumps({"version": "3.0", "model": statements})
    questions = [
        {"id": "q-1", "type": source_type, "page_id": "p-1", "options": [
            {"id": "o-a", "text": "A"}, {"id": "o-b", "text": "B"}, {"id": "o-c", "text": "C"},
        ]},
        {"id": "q-2", "type": source_type, "page_id": "p-1", "options": [
            {"id": "o-a", "text": "是"}, {"id": "o-b", "text": "否"}, {"id": "o-c", "text": "曾经"},
        ]},
        {"id": "q-3", "type": "text", "title": "实习岗位", "page_id": "p-1", "hidden": False},
        {"id": "q-4", "type": "text", "title": "跳转目标", "page_id": "p-2"},
    ]
    data = {"session": {}, "meta": {"title": "样卷", "rule": rule}, "questions": {"questions": questions}}

    def handle(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"code": "OK", "data": data[request.url.path.rsplit("/", 1)[-1]]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        survey = await SurveyClient(http).parse("https://wj.qq.com/s2/123/demo/")
    async def answer(question):
        index = {1: degree, 2: internship}.get(question.num, 0)
        return AnswerAction(question_num=question.num, selected_indices=(index,))

    plan = await build_http_logic_plan(to_question_metas(survey.questions), build_action=answer)
    if destination == "END" and degree in (1, 2):
        expected = [1]
    assert [action.question_num for action in plan.actions] == expected
    assert plan.terminated_early is (destination == "END" and degree in (1, 2))


@pytest.mark.asyncio
@pytest.mark.parametrize(("first_choice", "source_choice", "forward", "expected"), [
    (0, 0, False, [101, 102, 103, 104]),
    (0, 1, False, [101, 102, 104]),
    (0, 0, True, [101, 102, 104]),
    (1, 0, False, [101, 104]),
])
async def test_credamo_routes_and_encodes_by_provider_id(first_choice, source_choice, forward, expected):
    choice_options = [
        {"choiceId": 200, "choiceNo": 2, "display": '<img src="https://example.com/a.png">'},
        {"choiceId": 201, "choiceNo": 7, "display": "其他", "extend": {"isTextEntry": True}},
    ]
    first = {
        "qstId": 101, "qstNo": "Q1", "questionId": "first", "questionType": 2, "selector": 1,
        "questionText": '<img src="https://example.com/title.png">', "qstTip": "第一题说明",
        "choices": choice_options, "skipLogic": [
            {"questionId": "first", "condition": 1, "choiceLocator": "7", "skipToDestination": "last"},
        ],
    }
    source = {
        "qstId": 102, "qstNo": "Q2", "questionId": "source", "questionType": 2, "selector": 2,
        "choices": choice_options,
    }
    optional = {"qstId": 103, "qstNo": "Q11", "questionId": "optional", "questionType": 1, "displayLogic": [
        {"sourceQuestionId": "source", "logicType": 1, "operator": 1, "choiceLocator": "2"},
    ]}
    last = {"qstId": 104, "qstNo": "Q11", "questionId": "last", "questionType": 1}
    raw = [first, optional, source, last] if forward else [first, source, optional, last]
    for index, item in enumerate(raw, 1):
        item["sortNo"] = index

    def handle(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"success": True, "data": {
            "surveyName": "样卷", "blocks": [{"blockElements": raw}],
        }})

    url = "https://www.credamo.com/s/demoano"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = SurveyClient(http)
        survey = await client.parse(url)
        config = client._execution_config(RunConfig(url=url, reliability_mode=False), survey)
    config.single_prob[0] = [float(index == first_choice) for index in range(2)]
    config.multiple_prob[0] = [100 * (index == source_choice) for index in range(2)]
    by_id = {question.provider_question_id: question for question in survey.questions}
    assert by_id["optional"].display_num == by_id["last"].display_num == 11
    assert by_id["optional"].num != by_id["last"].num
    assert by_id["first"].description == "第一题说明"
    assert [(item["scope"], item["index"]) for item in by_id["first"].question_media] == [
        ("title", None), ("option", 0),
    ]
    assert by_id["first"].fillable_options == (1,)
    mapped = _raw_questions_for_submission(config, raw)
    actions = await _build_actions(config, ExecutionState(config=config), raw_by_num=mapped, psycho_plan=None, stop_signal=None)
    assert [item["qstId"] for item in _answer_payload_items(mapped, actions, config=config)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("question_type", "condition"), [(1, 6), (2, 3)])
async def test_credamo_error_destination_stops_before_completed_submission(question_type, condition):
    raw = {1: {"questionId": "one", "questionType": question_type, "skipLogic": [
        {"questionId": "one", "condition": condition, "inputValue": "示例", "skipToDestination": "ENDOFERROR"},
    ]}}
    questions = [{"num": 1, "provider_question_id": "one", "has_display_condition": False, "jump_rules": []}]
    _attach_credamo_logic(questions, raw)

    async def answer(question):
        return AnswerAction(question_num=question.num, text_values=("其他",))

    with pytest.raises(RuntimeError, match="触发问卷拒收规则"):
        await build_http_logic_plan(ensure_survey_question_metas(questions), build_action=answer)
