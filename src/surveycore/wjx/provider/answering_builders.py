from __future__ import annotations

import random
from typing import Any, Optional

from surveycore.core.reverse_fill.actions import build_reverse_fill_action
from surveycore.core.task import ExecutionState
from surveycore.providers.answering import AnswerAction
from surveycore.providers.answering.ai import generate_indices, generate_slider
from surveycore.providers.answering.builders import (
    build_choice_action,
    build_matrix_action,
    build_multiple_action,
    build_score_action,
    build_text_action,
    wjx_option_texts,
)
from surveycore.providers.contracts import SurveyQuestionMeta
from surveycore.wjx.provider.multilevel import multilevel_answer_action


async def _resolve_runtime_option_texts(
    _driver: Any,
    question: SurveyQuestionMeta,
) -> list[str]:
    return wjx_option_texts(question)


async def _build_wjx_score_like_action(
    driver: Any,
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
    answer_type: str,
    thread_name: str = "",
) -> Optional[AnswerAction]:
    option_texts = await _resolve_runtime_option_texts(driver, question)
    return build_score_action(
        question, config_index, ctx,
        option_count=max(2, len(option_texts) or int(question.options or 0)),
        psycho_plan=psycho_plan, answer_type=answer_type, option_texts=option_texts,
    )


async def _build_wjx_matrix_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
    thread_name: str = "",
) -> Optional[AnswerAction]:
    return build_matrix_action(
        question, config_index, ctx,
        option_count=max(2, len(question.option_texts or []) or int(question.options or 0)),
        question_id="", psycho_plan=psycho_plan,
    )


async def _build_wjx_slider_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
) -> Optional[AnswerAction]:
    target_value = 50.0
    if config_index < len(ctx.config.slider_targets):
        try:
            target_value = float(ctx.config.slider_targets[config_index])
        except Exception:
            target_value = 50.0
    return AnswerAction(
        question_num=int(question.num or 0),
        kind="slider",
        slider_value=target_value,
        record_type="slider",
    )


async def _build_wjx_order_action(
    driver: Any,
    question: SurveyQuestionMeta,
) -> AnswerAction:
    option_texts = await _resolve_runtime_option_texts(driver, question)
    option_count = max(1, len(option_texts) or int(question.options or 0))
    ordered_indices = list(range(option_count))
    random.shuffle(ordered_indices)
    return AnswerAction(
        question_num=int(question.num or 0),
        kind="order",
        selected_indices=tuple(ordered_indices),
        selected_texts=tuple(option_texts[index] for index in ordered_indices if index < len(option_texts)),
        record_type="order",
    )


async def build_answer_action(
    driver: Any,
    question: SurveyQuestionMeta,
    ctx: ExecutionState,
    *,
    psycho_plan: Optional[Any],
    thread_name: str = "",
    allow_ai_placeholder: bool = False,
) -> Optional[AnswerAction]:
    config_entry = ctx.config.question_config_index_map.get(int(question.num or 0))
    if not config_entry:
        return None
    entry_type, config_index = config_entry
    reverse_fill_answer = ctx.get_reverse_fill_answer(int(question.num), thread_name or None)
    if reverse_fill_answer is not None:
        return multilevel_answer_action(
            build_reverse_fill_action(reverse_fill_answer, question, entry_type), question
        )
    if question.num in getattr(ctx.config, "ai_question_nums", ()):
        if entry_type == "slider":
            return AnswerAction(
                question_num=question.num, kind="slider", record_type="slider",
                slider_value=await generate_slider(question, ctx),
            )
        if entry_type in {"scale", "score", "matrix", "order"}:
            texts = wjx_option_texts(question)
            indices = await generate_indices(question, entry_type, ctx, texts)
            if entry_type == "matrix":
                return AnswerAction(
                    question_num=question.num, kind="matrix", record_type="matrix", matrix_indices=indices,
                )
            order = entry_type == "order"
            return AnswerAction(
                question_num=question.num, kind="order" if order else "choice",
                input_type="" if order else "radio", record_type=entry_type,
                selected_indices=indices, selected_texts=tuple(texts[i] for i in indices if i < len(texts)),
            )
    if entry_type in {"single", "dropdown"}:
        action = await build_choice_action(
            driver, question, config_index, ctx, provider="wjx", entry_type=entry_type,
            psycho_plan=psycho_plan, thread_name=thread_name,
            allow_ai_placeholder=allow_ai_placeholder,
        )
        if entry_type == "dropdown" and action is not None:
            return multilevel_answer_action(action, question)
        return action
    if entry_type == "multiple":
        return await build_multiple_action(
            driver, question, config_index, ctx, provider="wjx",
            thread_name=thread_name, allow_ai_placeholder=allow_ai_placeholder,
        )
    if entry_type in {"text", "multi_text"}:
        return await build_text_action(
            question, config_index, ctx, provider="wjx",
            thread_name=thread_name, allow_ai_placeholder=allow_ai_placeholder,
        )
    if entry_type == "matrix":
        return await _build_wjx_matrix_action(
            question, config_index, ctx, psycho_plan=psycho_plan, thread_name=thread_name,
        )
    if entry_type in {"scale", "score"}:
        return await _build_wjx_score_like_action(
            driver, question, config_index, ctx, psycho_plan=psycho_plan,
            answer_type=entry_type, thread_name=thread_name,
        )
    if entry_type == "slider":
        return await _build_wjx_slider_action(question, config_index, ctx)
    if entry_type == "order":
        return await _build_wjx_order_action(driver, question)
    return None
