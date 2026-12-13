from __future__ import annotations

import math
import random
from collections.abc import Sequence
from typing import Any, Literal

from surveycore.app.config import DEFAULT_FILL_TEXT
from surveycore.core.ai.runtime import (
    AIRuntimeError,
    agenerate_ai_answer,
    build_free_ai_option_fill_placeholder,
    build_free_ai_text_placeholder,
)
from surveycore.core.persona.context import apply_persona_boost
from surveycore.core.questions.consistency import (
    apply_matrix_row_consistency,
    apply_single_like_consistency,
    get_multiple_rule_constraint,
)
from surveycore.core.questions.distribution import resolve_distribution_probabilities
from surveycore.core.questions.strict_ratio import (
    enforce_reference_rank_order,
    is_strict_ratio_question,
    stochastic_round,
    weighted_sample_without_replacement,
)
from surveycore.core.questions.tendency import get_tendency_index
from surveycore.core.questions.text_values import (
    resolve_option_fill_text_from_config,
    resolve_text_values_from_config,
)
from surveycore.core.questions.utils import normalize_droplist_probs, weighted_index
from surveycore.core.task import ExecutionState
from surveycore.models import OptionFillText
from surveycore.providers.contracts import SurveyQuestionMeta

from .actions import AnswerAction
from .ai import generate_indices
from .option_fill import default_missing_option_fill
from .selection import (
    apply_multiple_constraints,
    coerce_positive_int,
    normalize_selected_indices,
    ordered_selected_indices,
    valid_forced_choice_index,
)


def wjx_option_texts(question: SurveyQuestionMeta) -> list[str]:
    return [text for item in question.option_texts or [] if (text := str(item or "").strip())]


async def _option_fill_text(
    driver: Any,
    question: SurveyQuestionMeta,
    fill_entries: Sequence[OptionFillText] | None,
    option_index: int,
    option_text: str,
    ctx: ExecutionState,
    thread_name: str,
    allow_ai_placeholder: bool,
) -> str | None:
    current = int(question.num or 0)
    value = await resolve_option_fill_text_from_config(
        fill_entries,
        option_index,
        driver=driver,
        question_title=str(question.title or ""),
        question_number=current,
        option_text=option_text,
        ctx=ctx,
        thread_name=thread_name,
        allow_ai_placeholder=allow_ai_placeholder,
        ai_placeholder_text=build_free_ai_option_fill_placeholder(current, option_index),
    )
    return default_missing_option_fill(question, option_index, value)


async def build_choice_action(
    driver: Any,
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    provider: Literal["wjx", "qq", "credamo"],
    entry_type: str,
    psycho_plan: Any,
    thread_name: str,
    allow_ai_placeholder: bool,
) -> AnswerAction | None:
    config = ctx.config
    current = int(question.num or 0)
    wjx = provider == "wjx"
    single = entry_type == "single"
    option_texts = wjx_option_texts(question) if wjx else list(question.option_texts or [])
    raw_option_count = len(option_texts) or int(question.options or 0)
    if raw_option_count <= 0 and not wjx:
        return None
    option_count = max(1, raw_option_count)
    forced = valid_forced_choice_index(question.forced_option_index, option_count) if wjx else None
    track_distribution = False
    if current in getattr(config, "ai_question_nums", ()):
        selected, = await generate_indices(question, entry_type, ctx, option_texts)
    elif forced is not None:
        selected = forced
    else:
        weights = config.single_prob if single else config.droplist_prob
        probabilities = normalize_droplist_probs(
            weights[config_index] if config_index < len(weights) else -1, option_count
        )
        strict = is_strict_ratio_question(ctx, current)
        dimension = config.question_dimension_map.get(current)
        reliable = isinstance(dimension, str) and bool(str(dimension).strip())
        if not strict:
            probabilities = apply_persona_boost(option_texts, probabilities)
        if single and not reliable:
            probabilities = apply_single_like_consistency(probabilities, current)
        track_distribution = strict or reliable
        if track_distribution:
            reference = list(probabilities)
            probabilities = resolve_distribution_probabilities(
                probabilities, option_count, ctx, current, psycho_plan=psycho_plan
            )
            if single or strict:
                probabilities = enforce_reference_rank_order(probabilities, reference)
        selected = (
            get_tendency_index(
                option_count, probabilities, dimension=dimension,
                psycho_plan=psycho_plan, question_index=current,
            )
            if reliable else weighted_index(probabilities)
        )
    selected_text = option_texts[selected] if selected < len(option_texts) else ""
    fills = config.single_option_fill_texts if single else config.droplist_option_fill_texts
    fill = await _option_fill_text(
        driver, question, fills[config_index] if config_index < len(fills) else None,
        selected, selected_text, ctx, thread_name, allow_ai_placeholder,
    )
    selected_text = f"{selected_text} / {fill}" if selected_text and fill else (fill or selected_text)
    return AnswerAction(
        question_num=current,
        question_id="" if wjx else str(question.provider_question_id or ""),
        kind="choice" if single else "select",
        input_type="radio" if single else "",
        selected_indices=(selected,),
        option_fill_texts=((selected, fill),) if fill else (),
        selected_texts=(selected_text,),
        record_type=entry_type,
        pending_distribution_choices=((selected, option_count, None),) if track_distribution else (),
    )


async def build_text_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    provider: Literal["wjx", "qq", "credamo"],
    thread_name: str,
    allow_ai_placeholder: bool,
) -> AnswerAction:
    config = ctx.config
    current = int(question.num or 0)
    blank_count = max(1, int(getattr(question, "text_inputs", 1) or 1))
    ai_enabled = config_index < len(config.text_ai_flags) and bool(config.text_ai_flags[config_index])
    if not ai_enabled:
        entry_types = list(getattr(config, "text_entry_types", []) or [])
        blank_modes = list(getattr(config, "multi_text_blank_modes", []) or [])
        blank_ranges = list(getattr(config, "multi_text_blank_int_ranges", []) or [])
        text_values = resolve_text_values_from_config(
            config.texts[config_index] if config_index < len(config.texts) else [DEFAULT_FILL_TEXT],
            config.texts_prob[config_index] if config_index < len(config.texts_prob) else [1.0],
            blank_count=blank_count,
            entry_type=str(entry_types[config_index] if config_index < len(entry_types) else "text"),
            blank_modes=blank_modes[config_index] if config_index < len(blank_modes) else [],
            blank_int_ranges=blank_ranges[config_index] if config_index < len(blank_ranges) else [],
        )
    else:
        text_values = []
    if ai_enabled:
        cached = ctx.get_free_ai_prefill_answer(thread_name, current)
        if cached:
            text_values = [str(item or "").strip() or DEFAULT_FILL_TEXT for item in cached]
        elif allow_ai_placeholder:
            text_values = [build_free_ai_text_placeholder(current, index) for index in range(blank_count)]
        else:
            try:
                generated = await agenerate_ai_answer(
                    str(question.title or ""),
                    question_type="multi_fill_blank" if blank_count > 1 else "fill_blank",
                    blank_count=blank_count,
                    description=str(question.description or ""),
                    question_number=current,
                    ctx=ctx,
                )
            except AIRuntimeError as exc:
                provider_name = {"wjx": "问卷星", "qq": "腾讯问卷", "credamo": "见数"}[provider]
                raise AIRuntimeError(f"{provider_name}第{current}题 AI 生成失败：{exc}") from exc
            if isinstance(generated, Sequence) and not isinstance(generated, (str, bytes, bytearray)):
                values = list(generated)
            else:
                values = [generated]
            text_values = [str(item or "").strip() or DEFAULT_FILL_TEXT for item in values]
    if len(text_values) < blank_count:
        filler = text_values[-1] if text_values else DEFAULT_FILL_TEXT
        text_values.extend([filler] * (blank_count - len(text_values)))
    return AnswerAction(
        question_num=current,
        question_id=str(question.provider_question_id or "") if provider == "qq" else "",
        kind="text",
        text_values=tuple(str(item or "").strip() or DEFAULT_FILL_TEXT for item in text_values[:blank_count]),
        record_type="text",
    )


def build_score_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    option_count: int,
    psycho_plan: Any,
    answer_type: str,
    option_texts: list[str] | None = None,
) -> AnswerAction:
    config = ctx.config
    current = int(question.num or 0)
    forced = None if option_texts is None else valid_forced_choice_index(question.forced_option_index, option_count)
    if forced is not None:
        selected = forced
    else:
        weights = config.scale_prob[config_index] if config_index < len(config.scale_prob) else -1
        probs = apply_single_like_consistency(normalize_droplist_probs(weights, option_count), current)
        probs = resolve_distribution_probabilities(probs, option_count, ctx, current, psycho_plan=psycho_plan)
        selected = get_tendency_index(
            option_count, probs, dimension=config.question_dimension_map.get(current),
            psycho_plan=psycho_plan, question_index=current,
        )
    return AnswerAction(
        question_num=current,
        question_id=str(question.provider_question_id or "") if option_texts is None else "",
        kind="choice",
        input_type="radio",
        selected_indices=(selected,),
        scalar_value=selected if option_texts is None else None,
        selected_texts=() if option_texts is None else (option_texts[selected] if selected < len(option_texts) else "",),
        record_type=answer_type,
        pending_distribution_choices=((selected, option_count, None),) if forced is None else (),
    )


def build_matrix_action(
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    option_count: int,
    question_id: str,
    psycho_plan: Any,
) -> AnswerAction:
    config = ctx.config
    current = int(question.num or 0)
    row_count = max(1, int(question.rows or 1))
    strict = is_strict_ratio_question(ctx, current)
    pending = []
    for row in range(row_count):
        index = config_index + row
        weights = config.matrix_prob[index] if index < len(config.matrix_prob) else -1
        reference = None
        probs = [1.0] * option_count
        if isinstance(weights, list):
            try:
                numeric = [float(value) for value in weights]
            except Exception:
                numeric = []
            if len(numeric) == option_count:
                probs = numeric
            reference = list(probs)
        probs = apply_matrix_row_consistency(probs, current, row)
        row_probabilities = (
            resolve_distribution_probabilities(
                probs, option_count, ctx, current, row_index=row, psycho_plan=psycho_plan,
            )
            if any(prob > 0 for prob in probs) else -1
        )
        if strict and isinstance(row_probabilities, list):
            row_probabilities = enforce_reference_rank_order(row_probabilities, reference or row_probabilities)
        selected = get_tendency_index(
            option_count, row_probabilities, dimension=config.question_dimension_map.get(current),
            psycho_plan=psycho_plan, question_index=current, row_index=row,
        )
        pending.append((selected, option_count, row))
    return AnswerAction(
        question_num=current,
        question_id=question_id,
        kind="matrix",
        matrix_indices=tuple(index for index, _, _ in pending),
        record_type="matrix",
        pending_distribution_choices=tuple(pending),
    )


async def build_multiple_action(
    driver: Any,
    question: SurveyQuestionMeta,
    config_index: int,
    ctx: ExecutionState,
    *,
    provider: Literal["wjx", "qq", "credamo"],
    thread_name: str,
    allow_ai_placeholder: bool,
) -> AnswerAction | None:
    config = ctx.config
    current = int(question.num or 0)
    wjx = provider == "wjx"
    texts = wjx_option_texts(question) if wjx else list(question.option_texts or [])
    raw_option_count = len(texts) or int(question.options or 0)
    if raw_option_count <= 0 and not wjx:
        return None
    option_count = max(1, raw_option_count)
    if wjx:
        minimum = coerce_positive_int(question.multi_min_limit, 1)
        maximum = coerce_positive_int(question.multi_max_limit, option_count) or option_count
    else:
        minimum = int(question.multi_min_limit or 1)
        maximum = int(question.multi_max_limit or option_count)
    maximum = max(1, min(maximum, option_count))
    minimum = max(1, min(minimum, maximum))
    normalize = ordered_selected_indices if wjx else normalize_selected_indices
    must_select, must_not_select, _ = get_multiple_rule_constraint(current, option_count)
    required = normalize(sorted(must_select or []), option_count)
    blocked = normalize(sorted(must_not_select or []), option_count)
    weights = config.multiple_prob[config_index] if config_index < len(config.multiple_prob) else [50.0] * option_count
    if current in getattr(config, "ai_question_nums", ()):
        selected = list(await generate_indices(question, "multiple", ctx, texts))
    elif weights == -1 or (isinstance(weights, list) and weights == [-1]):
        pool = [index for index in range(option_count) if index not in blocked and index not in required]
        extra_max = max(0, min(maximum - len(required), len(pool)))
        extra_min = min(extra_max, max(0, minimum - len(required)))
        extra = random.randint(extra_min, extra_max)
        selected = required + (random.sample(pool, extra) if extra > 0 else [])
        if not wjx:
            selected = apply_multiple_constraints(selected, option_count, minimum, maximum, required, blocked, pool)
    else:
        probabilities = []
        for value in weights:
            try:
                probability = float(value)
            except Exception:
                probability = 0.0
            if wjx and not math.isfinite(probability):
                probability = 0.0
            probabilities.append(max(0.0, min(100.0, probability)))
        probabilities = (probabilities + [0.0] * max(0, option_count - len(probabilities)))[:option_count]
        strict = is_strict_ratio_question(ctx, current)
        if not strict:
            probabilities = [min(100.0, prob) for prob in apply_persona_boost(texts, probabilities)]
        for index in blocked + required:
            probabilities[index] = 0.0
        positive = [index for index, probability in enumerate(probabilities) if probability > 0]
        if strict:
            required = required[:maximum]
            max_total = min(maximum, len(required) + len(positive))
            min_total = min(max_total, max(minimum, len(required)))
            positive_weights = [probabilities[index] for index in positive]
            total = len(required) + stochastic_round(sum(positive_weights) / 100.0)
            selected = required + weighted_sample_without_replacement(
                positive, positive_weights, max(0, max(min_total, min(max_total, total)) - len(required)),
            )
        else:
            if not positive and not required:
                return None
            selected = []
            if positive:
                for _ in range(32):
                    selected = [
                        index for index, probability in enumerate(probabilities)
                        if random.random() < probability / 100.0
                    ]
                    if selected:
                        break
                if not selected:
                    selected = [random.choice(positive)]
            selected = [index for index in selected if probabilities[index] > 0]
            if wjx:
                selected = normalize(required + selected, option_count)
                if len(selected) < minimum:
                    missing = [index for index in positive if index not in selected]
                    selected.extend(missing[:minimum - len(selected)])
                selected = selected[:maximum]
            else:
                selected = apply_multiple_constraints(
                    selected, option_count, minimum, maximum, required, blocked, positive
                )
                if not selected and positive:
                    selected = [random.choice(positive)]
    selected = normalize(selected, option_count)
    if not selected:
        return None
    fills = config.multiple_option_fill_texts
    entries = fills[config_index] if config_index < len(fills) else None
    fill_texts = []
    selected_texts = []
    for index in selected:
        text = texts[index] if index < len(texts) else ""
        fill = await _option_fill_text(
            driver, question, entries, index, text, ctx, thread_name, allow_ai_placeholder,
        )
        if fill:
            fill_texts.append((index, fill))
            text = f"{text} / {fill}" if text else fill
        selected_texts.append(text)
    return AnswerAction(
        question_num=current,
        question_id="" if wjx else str(question.provider_question_id or ""),
        kind="choice",
        input_type="checkbox",
        selected_indices=tuple(selected),
        option_fill_texts=tuple(fill_texts),
        selected_texts=tuple(selected_texts),
        record_type="multiple",
    )
