from __future__ import annotations

from typing import Any, Optional

from surveycore.core.task import ExecutionState
from surveycore.providers.answering import AnswerAction
from surveycore.providers.answering.ai import generate_indices
from surveycore.providers.answering.builders import (
    build_choice_action,
    build_matrix_action,
    build_multiple_action,
    build_score_action,
    build_text_action,
)
from surveycore.providers.contracts import SurveyQuestionMeta


async def _build_qq_score_like_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
) -> Optional[AnswerAction]:
    raw_option_count = int(question.options or 0)
    if raw_option_count <= 0:
        return None
    return build_score_action(
        question, config_index, ctx, option_count=max(2, raw_option_count),
        psycho_plan=psycho_plan, answer_type="score",
    )


async def _build_qq_matrix_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
) -> Optional[AnswerAction]:
    raw_option_count = int(question.options or 0)
    if raw_option_count <= 0:
        return None
    return build_matrix_action(
        question, config_index, ctx, option_count=max(2, raw_option_count),
        question_id=str(question.provider_question_id or ""), psycho_plan=psycho_plan,
    )


async def build_answer_action(
    driver: Any | None,
    question: SurveyQuestionMeta,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
    thread_name: str = "",
    allow_ai_placeholder: bool = False,
) -> Optional[AnswerAction]:
    question_id = str(getattr(question, "provider_question_id", "") or "").strip()
    if not question_id:
        return None
    config_entry = ctx.config.question_config_index_map.get(int(question.num or 0))
    if not config_entry:
        return None
    entry_type, config_index = config_entry
    required_config_fields = {
        "single": ("single_prob", "single_option_fill_texts"),
        "multiple": ("multiple_prob", "multiple_option_fill_texts"),
        "dropdown": ("droplist_prob", "droplist_option_fill_texts"),
        "text": ("texts", "texts_prob", "text_ai_flags"),
        "multi_text": ("texts", "texts_prob", "text_ai_flags"),
        "scale": ("scale_prob",),
        "score": ("scale_prob",),
        "matrix": ("matrix_prob",),
    }.get(entry_type)
    if not required_config_fields or not all(hasattr(ctx.config, field_name) for field_name in required_config_fields):
        return None
    if entry_type in {"single", "dropdown"}:
        action = await build_choice_action(
            driver, question, config_index, ctx, provider="qq", entry_type=entry_type,
            psycho_plan=psycho_plan, thread_name=thread_name,
            allow_ai_placeholder=allow_ai_placeholder,
        )
        return action
    if entry_type == "multiple":
        return await build_multiple_action(
            driver, question, config_index, ctx, provider="qq",
            thread_name=thread_name, allow_ai_placeholder=allow_ai_placeholder,
        )
    if entry_type in {"text", "multi_text"}:
        return await build_text_action(
            question, config_index, ctx, provider="qq",
            thread_name=thread_name, allow_ai_placeholder=allow_ai_placeholder,
        )
    if entry_type in {"scale", "score", "matrix"} and question.num in getattr(ctx.config, "ai_question_nums", ()):
        indices = await generate_indices(question, entry_type, ctx, question.option_texts)
        if entry_type == "matrix":
            return AnswerAction(
                question_num=question.num, question_id=question_id, kind="matrix",
                record_type="matrix", matrix_indices=indices,
            )
        return AnswerAction(
            question_num=question.num, question_id=question_id, kind="choice",
            input_type="radio", record_type="score", selected_indices=indices, scalar_value=indices[0],
        )
    if entry_type in {"scale", "score"}:
        return await _build_qq_score_like_action(question, config_index, ctx, psycho_plan=psycho_plan)
    if entry_type == "matrix":
        return await _build_qq_matrix_action(question, config_index, ctx, psycho_plan=psycho_plan)
    return None
