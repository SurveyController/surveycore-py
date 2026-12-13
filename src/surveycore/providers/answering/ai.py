from __future__ import annotations

import math

from surveycore.core.ai.runtime import AIRuntimeError, agenerate_ai_answer
from surveycore.core.questions.consistency import get_multiple_rule_constraint
from surveycore.core.task import ExecutionState
from surveycore.providers.contracts import SurveyQuestionMeta

from .selection import valid_forced_choice_index


async def _answers(question: SurveyQuestionMeta, kind: str, ctx: ExecutionState, instructions: str) -> list[str]:
    try:
        result = await agenerate_ai_answer(
            question.title, question_number=question.num, question_type=kind, ctx=ctx,
            description=f"{question.description}\n{instructions}".strip(),
        )
    except AIRuntimeError as exc:
        raise AIRuntimeError(f"第{question.num}题 AI 生成失败：{exc}") from exc
    if not isinstance(result, list):
        raise AIRuntimeError(f"第{question.num}题不支持 AI 选择：{kind}")
    return result


async def generate_indices(
    question: SurveyQuestionMeta, kind: str, ctx: ExecutionState, texts: list[str],
) -> tuple[int, ...]:
    count = len(texts) or question.options
    error = f"第{question.num}题 AI 答案无效"
    if count < 1:
        raise AIRuntimeError(f"{error}，缺少选项")
    lines = [f"{i + 1}. {text}" for i, text in enumerate(texts)] or [f"可选编号 1 到 {count}"]
    minimum = maximum = 1
    required, blocked = set(), set()
    if kind == "matrix":
        minimum = maximum = max(1, question.rows)
        lines.append(f"按行依次返回 {maximum} 个列编号，每行一个。")
        lines.extend(f"第{i + 1}行：{text}" for i, text in enumerate(question.row_texts))
    elif kind == "order":
        minimum = maximum = count
        lines.append("按排序结果返回全部选项编号，不可重复。")
    elif kind == "multiple":
        minimum = max(1, int(question.multi_min_limit or 1))
        maximum = min(count, int(question.multi_max_limit or count))
        lines.append(f"选择 {minimum} 到 {maximum} 项，不可重复。")
        required, blocked, _ = get_multiple_rule_constraint(question.num, count)
        for label, indices in (("必选", required), ("禁选", blocked)):
            if indices:
                lines.append(f"{label}：{[i + 1 for i in sorted(indices)]}")
    else:
        forced = valid_forced_choice_index(question.forced_option_index, count)
        if forced is not None:
            return (forced,)
        lines.append("仅选一项。")
    lines.append("只返回从 1 开始的选项编号，多项用 || 分隔。")
    values = await _answers(question, kind, ctx, "\n".join(lines))
    if not minimum <= len(values) <= maximum:
        raise AIRuntimeError(f"{error}，需要 {minimum} 到 {maximum} 项")
    lookup = {str(i + 1): i for i in range(count)}
    if any(value not in lookup for value in values):
        raise AIRuntimeError(f"{error}，请输入 1 到 {count} 的编号")
    selected = tuple(lookup[value] for value in values)
    if kind != "matrix" and len(set(selected)) != len(selected):
        raise AIRuntimeError(f"{error}，选项重复")
    if not required.issubset(selected) or blocked.intersection(selected):
        raise AIRuntimeError(f"{error}，违反必选或禁选规则")
    return selected


async def generate_slider(question: SurveyQuestionMeta, ctx: ExecutionState) -> float:
    low = 0 if question.slider_min is None else float(question.slider_min)
    high = 100 if question.slider_max is None else float(question.slider_max)
    step = None if question.slider_step is None else float(question.slider_step)
    instructions = f"只返回一个数值，范围 {low} 到 {high}。"
    if step is not None:
        instructions += f"步长为 {step}。"
    values = await _answers(question, "slider", ctx, instructions)
    error = f"第{question.num}题 AI 滑块答案无效"
    try:
        value, = values
        number = float(value)
    except ValueError as exc:
        raise AIRuntimeError(error) from exc
    if not math.isfinite(number) or not low <= number <= high:
        raise AIRuntimeError(f"{error}，超出范围")
    if step is not None:
        if not math.isfinite(step) or step <= 0:
            raise AIRuntimeError(f"{error}，步长无效")
        ticks = (number - low) / step
        if not math.isfinite(ticks) or not math.isclose(ticks, round(ticks), rel_tol=0, abs_tol=1e-8):
            raise AIRuntimeError(f"{error}，不符合步长")
    return number
