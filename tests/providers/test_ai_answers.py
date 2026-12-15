import pytest

from surveycore import QuestionConfig, RunConfig
from surveycore.config import dumps_config, loads_config
from surveycore.core.ai.runtime import AIRuntimeError
from surveycore.core.questions.normalization import configure_probabilities
from surveycore.core.questions.schema import QuestionEntry
from surveycore.core.questions.utils import OPTION_FILL_AI_TOKEN
from surveycore.core.questions.validation import validate_question_config
from surveycore.core.task import ExecutionConfig, ExecutionState
from surveycore.credamo.provider.http_runtime import _build_actions
from surveycore.providers.contracts import SurveyQuestionMeta
from surveycore.tencent.provider.answering_builders import build_answer_action as qq_action
from surveycore.wjx.provider.answering_builders import build_answer_action as wjx_action
from surveycore.wjx.provider.http_runtime import _submitdata_answer


def test_ai_config_roundtrip():
    config = RunConfig(url="example", questions=[QuestionConfig("multiple", ai_enabled=True)])
    assert loads_config(dumps_config(config)).questions == config.questions


async def _action(kind, value, provider="wjx", fills=None, **kwargs):
    question = SurveyQuestionMeta(
        num=4, title="评价", options=3, option_texts=["差", "中", "好"], provider_question_id="qid",
        rows=2, row_texts=["质量", "价格"], slider_min=0, slider_max=5, slider_step=0.5,
        text_inputs=2 if kind == "multi_text" else 1, multi_min_limit=2, multi_max_limit=2, **kwargs,
    )
    entry = QuestionEntry(kind, None, question_num=4, ai_enabled=True, option_fill_texts=fills)
    assert validate_question_config([entry], [question]) is None

    async def generate(prompt, *, question_type, question_number, blank_count):
        assert question_number == 4
        if fills and question_type == "fill_blank":
            assert "当前选择项：好" in prompt
            return "附加答案"
        assert question_type == {"text": "fill_blank", "multi_text": "multi_fill_blank"}.get(kind, kind)
        if kind == "matrix":
            assert "质量" in prompt and "价格" in prompt and "3. 好" in prompt
        return value

    config = ExecutionConfig(questions_metadata={4: question}, answer_generator=generate)
    configure_probabilities([entry], config)
    state = ExecutionState(config=config)
    if provider == "credamo":
        raw = {"questionType": 4, "choices": [{}, {}], "answers": [{}, {}, {}]} if kind == "matrix" else {}
        actions = await _build_actions(config, state, raw_by_num={4: raw}, psycho_plan=None, stop_signal=None)
        return actions[0]
    builder = qq_action if provider == "qq" else wjx_action
    return await builder(None, question, state, psycho_plan=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["wjx", "qq", "credamo"])
@pytest.mark.parametrize(("kind", "value", "field", "expected"), [
    ("single", "3", "selected_indices", (2,)),
    ("dropdown", "2", "selected_indices", (1,)),
    ("scale", "3", "selected_indices", (2,)),
    ("score", "1", "selected_indices", (0,)),
    ("multiple", ["1", "3"], "selected_indices", (0, 2)),
    ("matrix", "2||2", "matrix_indices", (1, 1)),
    ("text", "满意", "text_values", ("满意",)),
    ("multi_text", "甲||乙", "text_values", ("甲", "乙")),
])
async def test_ai_action(provider, kind, value, field, expected):
    action = await _action(kind, value, provider)
    assert getattr(action, field) == expected
    if provider == "qq":
        assert action.question_id == "qid"
    if provider == "credamo":
        assert action.root_index == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["wjx", "qq", "credamo"])
async def test_selected_option_fill(provider):
    action = await _action("single", "3", provider, fills=[None, None, OPTION_FILL_AI_TOKEN])
    assert action.option_fill_texts == ((2, "附加答案"),)


@pytest.mark.asyncio
async def test_order_slider_and_forced_choice():
    for provider in ("wjx", "credamo"):
        order = await _action("order", "3||1||2", provider)
        assert order.selected_indices == (2, 0, 1)
    assert _submitdata_answer(await _action("slider", "2.5")) == "2.5"
    assert _submitdata_answer(await _action("single", "无效", forced_option_index=1)) == "2"
    assert _submitdata_answer(await _action("matrix", "3||1")) == "1!3,2!1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "value"), [
    ("single", "0"), ("score", "4"), ("dropdown", "1||2"), ("multiple", "1||1"),
    ("multiple", "2"), ("multiple", "1||2||3"), ("matrix", "1"), ("order", "1||2||1"),
    ("slider", "nan"), ("slider", "5.5"), ("slider", "0.1"),
])
async def test_invalid_ai_answers(kind, value):
    with pytest.raises(AIRuntimeError, match="第4题"):
        await _action(kind, value)
