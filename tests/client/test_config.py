import pytest

from surveycore import ConfigError, QuestionConfig, RunConfig
from surveycore.config import deserialize_config, dumps_config, loads_config, serialize_config


def test_config_round_trip_excludes_answer_generator() -> None:
    config = RunConfig(
        url="https://www.wjx.cn/vj/example.aspx",
        questions=[QuestionConfig(
            question_type="single",
            probabilities=[1, 0, 0],
            option_fill_texts=[["候选一", "候选二"], "固定答案", None],
        )],
        answer_generator=lambda *_args, **_kwargs: "answer",
    )
    payload = serialize_config(config)
    assert payload["schema_version"] == 1
    assert "answer_generator" not in payload
    assert "ai_enabled" not in payload["questions"][0]
    restored = loads_config(dumps_config(config))
    assert restored.url == config.url
    assert restored.questions == config.questions


@pytest.mark.parametrize("option_fill_texts", ["固定答案", [False], [["候选一", 2]]])
def test_config_rejects_invalid_option_fill_texts(option_fill_texts) -> None:
    payload = {
        "schema_version": 1,
        "url": "https://www.wjx.cn/vj/example.aspx",
        "questions": [{"question_type": "single", "option_fill_texts": option_fill_texts}],
    }
    with pytest.raises(ConfigError, match="option_fill_texts"):
        deserialize_config(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 2},
        {"schema_version": True, "url": "https://www.wjx.cn/vj/example.aspx"},
        {"schema_version": 1.0, "url": "https://www.wjx.cn/vj/example.aspx"},
        {"schema_version": 1, "url": "x", "proxy_source": "none"},
        {"schema_version": 1, "url": "x", "target": "1"},
    ],
)
def test_invalid_config_is_rejected(payload: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        deserialize_config(payload)


def test_serialize_config_and_question_conversions_deep_copy_nested_data() -> None:
    from surveycore.client import _question_from_meta
    from surveycore.providers.contracts import SurveyQuestionMeta, clone_survey_question_metas

    config = RunConfig(
        url="https://www.wjx.cn/vj/example.aspx",
        answer_rules=[{"weight": 1, "nested": [1, 2]}],
    )
    serialized = serialize_config(config)
    serialized["answer_rules"][0]["weight"] = 2
    serialized["answer_rules"][0]["nested"].append(3)
    assert config.answer_rules == [{"weight": 1, "nested": [1, 2]}]

    meta = SurveyQuestionMeta(
        num=1,
        title="Q1",
        display_conditions=[{"condition_option_indices": [0]}],
        provider_page_raw={"levels": ["A"]},
    )
    public_q = _question_from_meta(meta)
    public_q.display_conditions[0]["condition_option_indices"].append(1)
    public_q.provider_page_raw["levels"].append("B")
    assert meta.display_conditions == [{"condition_option_indices": [0]}]
    assert meta.provider_page_raw == {"levels": ["A"]}

    cloned = clone_survey_question_metas([meta])[0]
    cloned.display_conditions[0]["condition_option_indices"].append(2)
    cloned.provider_page_raw["levels"].append("C")
    assert meta.display_conditions == [{"condition_option_indices": [0]}]
    assert meta.provider_page_raw == {"levels": ["A"]}
