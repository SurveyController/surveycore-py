from surveycore.core.questions.answer_context import (
    AnsweredQuestion,
    build_ai_context_prompt,
    get_answered,
    record_answer,
    reset_context,
)

__all__ = [
    "AnsweredQuestion",
    "apply_persona_boost",
    "build_ai_context_prompt",
    "get_answered",
    "record_answer",
    "reset_context",
]


def apply_persona_boost(option_texts: list[str], base_weights: list[float]) -> list[float]:
    return list(base_weights)
