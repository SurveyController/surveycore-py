from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from surveycore.core.psychometrics.orientation import (
    build_bias_target_probabilities,
    infer_dimension_orientation,
    normalize_probability_list,
)
from surveycore.core.psychometrics.psychometric import (
    PsychometricItem,
    _choice_index_for_score,
    compute_sigma_e_from_alpha,
    normalize_target_alpha,
)
from surveycore.core.psychometrics.utils import cronbach_alpha, randn
from surveycore.core.questions.utils import normalize_droplist_probs
from surveycore.providers.contracts import ensure_survey_question_meta

if TYPE_CHECKING:
    from surveycore.core.task import ExecutionConfig

logger = logging.getLogger(__name__)

JOINT_PSYCHOMETRIC_SUPPORTED_TYPES = frozenset({"single", "scale", "score", "dropdown", "matrix"})
_PSYCHO_BIAS_CHOICES = {"left", "center", "right"}
_MICRO_JITTER_SIGMA = 0.03


def build_psychometric_choice_key(question_index: int, row_index: Optional[int] = None) -> str:
    if row_index is None:
        return f"q:{int(question_index)}"
    return f"q:{int(question_index)}:row:{int(row_index)}"


def _resolve_option_count(probability_config: Any, metadata_fallback: int, default_value: int = 5) -> int:
    if isinstance(probability_config, list) and probability_config:
        return max(2, len(probability_config))
    if metadata_fallback > 0:
        return max(2, int(metadata_fallback))
    return max(2, int(default_value))


def _infer_bias_from_probabilities(probability_config: Any, option_count: int) -> str:
    if not isinstance(probability_config, list) or not probability_config:
        return "center"

    weights: List[float] = []
    for raw in probability_config:
        try:
            weights.append(max(0.0, float(raw)))
        except Exception:
            weights.append(0.0)

    total = sum(weights)
    if total <= 0:
        return "center"

    denom = max(1, option_count - 1)
    weighted_mean = sum(idx * weight for idx, weight in enumerate(weights)) / total
    ratio = weighted_mean / denom
    if ratio <= 0.4:
        return "left"
    if ratio >= 0.6:
        return "right"
    return "center"


def _resolve_bias(raw_bias: Any, probability_config: Any, option_count: int) -> str:
    if isinstance(raw_bias, str):
        normalized = raw_bias.strip().lower()
        if normalized in _PSYCHO_BIAS_CHOICES:
            return normalized
    return _infer_bias_from_probabilities(probability_config, option_count)


def _resolve_target_probabilities(
    probability_config: Any,
    option_count: int,
    bias: str,
) -> List[float]:
    if probability_config == -1 or probability_config is None:
        if bias in _PSYCHO_BIAS_CHOICES:
            return build_bias_target_probabilities(option_count, bias)
        return [1.0 / max(1, option_count)] * max(1, option_count)
    return normalize_droplist_probs(probability_config, option_count)


@dataclass(frozen=True)
class PsychometricBlueprintItem:
    question_index: int
    question_type: str
    option_count: int
    bias: str
    target_probabilities: List[float]
    row_index: Optional[int] = None
    score_by_choice_index: Optional[List[int]] = None

    @property
    def choice_key(self) -> str:
        return build_psychometric_choice_key(self.question_index, self.row_index)

    def choice_index_for_score(self, score_index: int) -> int:
        return _choice_index_for_score(score_index, self.option_count, self.score_by_choice_index)

    def to_runtime_item(self) -> PsychometricItem:
        matrix_row = self.question_type == "matrix" and self.row_index is not None
        return PsychometricItem(
            kind="matrix_row" if matrix_row else self.question_type,
            question_index=self.question_index,
            row_index=self.row_index if matrix_row else None,
            option_count=self.option_count,
            bias=self.bias,
            target_probabilities=list(self.target_probabilities),
            score_by_choice_index=list(self.score_by_choice_index or []) or None,
        )


@dataclass(frozen=True)
class JointPsychometricDimensionDiagnostic:
    dimension: str
    item_count: int
    sample_count: int
    target_alpha: float
    actual_alpha: float
    degraded_for_ratio: bool
    anchor_direction: str = "center"
    anchor_strength: float = 0.0
    reverse_item_count: int = 0
    ambiguous_anchor: bool = False
    skipped: bool = False
    reason: str = ""


@dataclass
class JointPsychometricSamplePlan:
    sample_index: int
    choices: Dict[str, int]
    diagnostics_by_dimension: Dict[str, JointPsychometricDimensionDiagnostic]
    items: List[PsychometricItem] = field(default_factory=list)

    def get_choice(self, question_index: int, row_index: Optional[int] = None) -> Optional[int]:
        return self.choices.get(build_psychometric_choice_key(question_index, row_index))

    def is_distribution_locked(self, question_index: int, row_index: Optional[int] = None) -> bool:
        return build_psychometric_choice_key(question_index, row_index) in self.choices


@dataclass
class JointPsychometricAnswerPlan:
    answers_by_sample: Dict[int, Dict[str, int]]
    diagnostics_by_dimension: Dict[str, JointPsychometricDimensionDiagnostic]
    item_dimension_map: Dict[str, str]
    items: List[PsychometricItem]
    sample_count: int

    def get_choice(
        self,
        sample_index: int,
        question_index: int,
        row_index: Optional[int] = None,
    ) -> Optional[int]:
        bucket = self.answers_by_sample.get(int(sample_index))
        if not isinstance(bucket, dict):
            return None
        return bucket.get(build_psychometric_choice_key(question_index, row_index))

    def build_sample_plan(self, sample_index: int) -> Optional[JointPsychometricSamplePlan]:
        key = int(sample_index)
        if key < 0 or key >= self.sample_count:
            return None
        choices = dict(self.answers_by_sample.get(key) or {})
        return JointPsychometricSamplePlan(
            sample_index=key,
            choices=choices,
            diagnostics_by_dimension=dict(self.diagnostics_by_dimension),
            items=list(self.items),
        )


@dataclass
class CombinedPsychometricPlan:
    primary: Optional[Any] = None
    fallback: Optional[Any] = None

    def get_choice(self, question_index: int, row_index: Optional[int] = None) -> Optional[int]:
        if self.primary is not None and hasattr(self.primary, "get_choice"):
            try:
                choice = self.primary.get_choice(question_index, row_index)
            except Exception:
                choice = None
            if choice is not None:
                return choice
        if self.fallback is not None and hasattr(self.fallback, "get_choice"):
            try:
                return self.fallback.get_choice(question_index, row_index)
            except Exception:
                return None
        return None

    def is_distribution_locked(self, question_index: int, row_index: Optional[int] = None) -> bool:
        if self.primary is not None and hasattr(self.primary, "is_distribution_locked"):
            try:
                return bool(self.primary.is_distribution_locked(question_index, row_index))
            except Exception:
                return False
        return False


def build_psychometric_blueprint(config: "ExecutionConfig") -> Dict[str, List[PsychometricBlueprintItem]]:
    grouped_items: Dict[str, List[PsychometricBlueprintItem]] = {}

    for question_num in sorted(config.question_config_index_map.keys()):
        config_entry = config.question_config_index_map.get(question_num)
        if not config_entry:
            continue

        question_type, start_index = config_entry
        if question_type not in JOINT_PSYCHOMETRIC_SUPPORTED_TYPES:
            continue

        dimension = str(config.question_dimension_map.get(question_num) or "").strip()
        if not dimension:
            continue

        raw_question_meta = config.questions_metadata.get(question_num) or {}
        question_meta = ensure_survey_question_meta(
            raw_question_meta,
            default_provider=getattr(config, "survey_provider", "wjx"),
            index=question_num,
        )
        meta_option_count = int(question_meta.options or 0)
        saved_bias = config.question_psycho_bias_map.get(question_num, "custom")

        score_map = []
        rows: range | tuple[None] = (None,)
        default_count = 5
        if question_type == "single":
            score_map = list((getattr(config, "question_ordinal_score_map", {}) or {}).get(question_num) or [])
            if not score_map:
                continue
            weights = config.single_prob
            default_count = len(score_map)
        elif question_type == "dropdown":
            weights = config.droplist_prob
            default_count = max(meta_option_count, 2)
        elif question_type == "matrix":
            weights = config.matrix_prob
            default_count = max(meta_option_count, 5)
            rows = range(max(1, int(question_meta.rows or 0)))
        else:
            weights = config.scale_prob

        for row in rows:
            index = start_index + (row or 0)
            probability_config = weights[index] if index < len(weights) else -1
            option_count = _resolve_option_count(probability_config, meta_option_count, default_count)
            if score_map and len(score_map) != option_count:
                continue
            row_bias = saved_bias
            if row is not None and isinstance(saved_bias, list) and row < len(saved_bias):
                row_bias = saved_bias[row]
            bias = _resolve_bias(row_bias, probability_config, option_count)
            grouped_items.setdefault(dimension, []).append(
                PsychometricBlueprintItem(
                    question_index=question_num,
                    question_type=question_type,
                    option_count=option_count,
                    bias=bias,
                    target_probabilities=_resolve_target_probabilities(probability_config, option_count, bias),
                    row_index=row,
                    score_by_choice_index=score_map or None,
                )
            )

    return grouped_items


def _build_integer_quotas(target_probabilities: List[float], sample_count: int) -> List[int]:
    if sample_count <= 0:
        return [0] * len(target_probabilities)

    normalized = normalize_probability_list(target_probabilities)
    raw_targets = [value * sample_count for value in normalized]
    quotas = [int(math.floor(value)) for value in raw_targets]
    remainders = [raw_targets[idx] - quotas[idx] for idx in range(len(raw_targets))]
    remaining = sample_count - sum(quotas)
    if remaining > 0 and normalized:
        candidates = [idx for idx, value in enumerate(normalized) if value > 0.0]
        if not candidates:
            candidates = list(range(len(normalized)))
        ranked = sorted(
            candidates,
            key=lambda idx: (remainders[idx], normalized[idx], -idx),
            reverse=True,
        )
        for step in range(remaining):
            quotas[ranked[step % len(ranked)]] += 1
    elif remaining < 0 and normalized:
        ranked = sorted(
            range(len(normalized)),
            key=lambda idx: (remainders[idx], normalized[idx], -idx),
        )
        to_remove = abs(remaining)
        for idx in ranked:
            if to_remove <= 0:
                break
            if quotas[idx] > 0:
                quotas[idx] -= 1
                to_remove -= 1
    return quotas


def _assign_choices_from_scores(scores: List[float], quotas: List[int]) -> List[int]:
    sample_count = len(scores)
    ordered_choices: List[int] = []
    for option_index, quota in enumerate(quotas):
        ordered_choices.extend([option_index] * max(0, int(quota or 0)))
    if len(ordered_choices) < sample_count:
        ordered_choices.extend([max(0, len(quotas) - 1)] * (sample_count - len(ordered_choices)))
    elif len(ordered_choices) > sample_count:
        ordered_choices = ordered_choices[:sample_count]

    ranked_samples = sorted(range(sample_count), key=lambda index: scores[index])
    assigned = [0] * sample_count
    for order_index, sample_index in enumerate(ranked_samples):
        assigned[sample_index] = ordered_choices[order_index]
    return assigned


def _build_sigma_candidates(target_alpha: float, item_count: int) -> List[float]:
    base_sigma = max(0.0, float(compute_sigma_e_from_alpha(target_alpha, item_count)))
    candidates = [
        base_sigma * 1.5,
        base_sigma * 1.2,
        base_sigma,
        base_sigma * 0.8,
        base_sigma * 0.6,
        base_sigma * 0.4,
        base_sigma * 0.2,
        0.1,
        0.05,
    ]
    normalized: List[float] = []
    seen: set[float] = set()
    for raw in candidates:
        sigma = round(max(0.0, float(raw)), 6)
        if sigma in seen:
            continue
        seen.add(sigma)
        normalized.append(sigma)
    return normalized


def _build_noise_matrix(item_count: int, sample_count: int) -> List[List[float]]:
    return [[randn() for _ in range(sample_count)] for _ in range(item_count)]


def _alpha_fit_key(alpha: float, target_alpha: float) -> tuple[float, int]:
    if alpha != alpha:
        return (float("inf"), 1)
    return (abs(float(alpha) - float(target_alpha)), 0 if alpha <= target_alpha + 1e-6 else 1)


def _build_refined_sigma_candidates(
    evaluated_candidates: List[tuple[float, float]],
    target_alpha: float,
) -> List[float]:
    if len(evaluated_candidates) < 2:
        return []

    ordered = sorted(evaluated_candidates, key=lambda item: item[0], reverse=True)
    seen = {round(float(sigma), 6) for sigma, _ in ordered}
    refined: List[float] = []
    for index in range(len(ordered) - 1):
        left_sigma, left_alpha = ordered[index]
        right_sigma, right_alpha = ordered[index + 1]
        if left_sigma <= right_sigma:
            continue
        if (left_alpha - target_alpha) * (right_alpha - target_alpha) > 0:
            continue

        step = (left_sigma - right_sigma) / 5.0
        for split_index in range(1, 5):
            sigma = round(left_sigma - (step * split_index), 6)
            if sigma <= right_sigma or sigma in seen:
                continue
            seen.add(sigma)
            refined.append(sigma)
        break
    return refined


def _evaluate_dimension_plan(
    items: List[PsychometricBlueprintItem],
    sample_count: int,
    sigma_e: float,
    theta: List[float],
    reversed_keys: set[str],
    standard_noise: List[List[float]],
    micro_jitter_noise: List[List[float]],
) -> tuple[float, Dict[str, List[int]]]:
    choices_by_item: Dict[str, List[int]] = {}
    response_rows = [[0.0] * len(items) for _ in range(sample_count)]

    for item_index, item in enumerate(items):
        is_reversed = item.choice_key in reversed_keys
        quotas = _build_integer_quotas(item.target_probabilities, sample_count)
        sign = -1.0 if is_reversed else 1.0
        scores = [
            sign * theta[sample_index]
            + (sigma_e * standard_noise[item_index][sample_index])
            + (_MICRO_JITTER_SIGMA * micro_jitter_noise[item_index][sample_index])
            for sample_index in range(sample_count)
        ]
        assigned_scores = _assign_choices_from_scores(scores, quotas)
        assigned_choices = [item.choice_index_for_score(score_index) for score_index in assigned_scores]
        choices_by_item[item.choice_key] = assigned_choices
        for sample_index, score_index in enumerate(assigned_scores):
            if is_reversed:
                response_rows[sample_index][item_index] = float(item.option_count - score_index)
            else:
                response_rows[sample_index][item_index] = float(score_index + 1)

    return cronbach_alpha(response_rows), choices_by_item


def build_joint_psychometric_answer_plan(config: "ExecutionConfig") -> Optional[JointPsychometricAnswerPlan]:
    sample_count = max(0, int(getattr(config, "target_num", 0) or 0))
    if sample_count <= 0:
        return None

    grouped_items = build_psychometric_blueprint(config)
    if not grouped_items:
        return None

    try:
        target_alpha = normalize_target_alpha(getattr(config, "psycho_target_alpha", 0.85))
    except Exception:
        target_alpha = normalize_target_alpha(None)

    answers_by_sample: Dict[int, Dict[str, int]] = {sample_index: {} for sample_index in range(sample_count)}
    diagnostics_by_dimension: Dict[str, JointPsychometricDimensionDiagnostic] = {}
    item_dimension_map: Dict[str, str] = {}
    runtime_items: List[PsychometricItem] = []
    has_locked_items = False

    for dimension, items in grouped_items.items():
        normalized_dimension = str(dimension or "").strip()
        if not normalized_dimension:
            continue
        item_count = len(items or [])
        if item_count < 2:
            diagnostics_by_dimension[normalized_dimension] = JointPsychometricDimensionDiagnostic(
                dimension=normalized_dimension,
                item_count=item_count,
                sample_count=sample_count,
                target_alpha=target_alpha,
                actual_alpha=0.0,
                degraded_for_ratio=False,
                skipped=True,
                reason="维度题数不足 2，已回退常规信效度逻辑",
            )
            logger.info("维度[%s]题数不足 2，联合优化已跳过", normalized_dimension)
            continue

        theta = [randn() for _ in range(sample_count)]
        standard_noise = _build_noise_matrix(item_count, sample_count)
        micro_jitter_noise = _build_noise_matrix(item_count, sample_count)
        dimension_orientation = infer_dimension_orientation(items)
        reversed_keys = set(dimension_orientation.reversed_keys)
        evaluated_candidates: List[tuple[float, float, Dict[str, List[int]]]] = []
        sigma_candidates = _build_sigma_candidates(target_alpha, item_count)
        for refinement in (False, True):
            if refinement:
                sigma_candidates = _build_refined_sigma_candidates(
                    [(sigma, alpha) for sigma, alpha, _ in evaluated_candidates], target_alpha
                )
            for sigma in sigma_candidates:
                alpha, choices = _evaluate_dimension_plan(
                    items, sample_count, sigma, theta, reversed_keys, standard_noise, micro_jitter_noise
                )
                evaluated_candidates.append((sigma, alpha, choices))

        _best_sigma, best_alpha, best_choices_by_item = min(
            evaluated_candidates,
            key=lambda item: _alpha_fit_key(item[1], target_alpha),
        )

        actual_alpha = max(0.0, float(best_alpha))
        degraded_for_ratio = actual_alpha + 1e-6 < target_alpha
        reason = ""
        if dimension_orientation.ambiguous_anchor:
            reason = "维度主方向不明确，未自动判反向题"
        diagnostics_by_dimension[normalized_dimension] = JointPsychometricDimensionDiagnostic(
            dimension=normalized_dimension,
            item_count=item_count,
            sample_count=sample_count,
            target_alpha=target_alpha,
            actual_alpha=actual_alpha,
            degraded_for_ratio=degraded_for_ratio,
            anchor_direction=dimension_orientation.anchor_direction,
            anchor_strength=dimension_orientation.anchor_strength,
            reverse_item_count=len(reversed_keys),
            ambiguous_anchor=dimension_orientation.ambiguous_anchor,
            reason=reason,
        )
        if degraded_for_ratio:
            logger.warning(
                "维度[%s]已保比例优先，实际α=%.3f 低于目标α=%.3f，主方向=%s，反向题=%d，锚点明确=%s",
                normalized_dimension,
                actual_alpha,
                target_alpha,
                dimension_orientation.anchor_direction,
                len(reversed_keys),
                "否" if dimension_orientation.ambiguous_anchor else "是",
            )
        else:
            logger.info(
                "维度[%s]联合优化完成，实际α=%.3f，目标α=%.3f，主方向=%s，反向题=%d",
                normalized_dimension,
                actual_alpha,
                target_alpha,
                dimension_orientation.anchor_direction,
                len(reversed_keys),
            )

        for item in items:
            runtime_item = item.to_runtime_item()
            runtime_items.append(runtime_item)
            item_dimension_map[item.choice_key] = normalized_dimension
            assigned = list(best_choices_by_item.get(item.choice_key) or [])
            if not assigned:
                continue
            has_locked_items = True
            for sample_index, choice in enumerate(assigned):
                answers_by_sample.setdefault(sample_index, {})[item.choice_key] = int(choice)

    if not has_locked_items:
        return None

    return JointPsychometricAnswerPlan(
        answers_by_sample=answers_by_sample,
        diagnostics_by_dimension=diagnostics_by_dimension,
        item_dimension_map=item_dimension_map,
        items=runtime_items,
        sample_count=sample_count,
    )


__all__ = [
    "CombinedPsychometricPlan",
    "JOINT_PSYCHOMETRIC_SUPPORTED_TYPES",
    "JointPsychometricAnswerPlan",
    "JointPsychometricDimensionDiagnostic",
    "JointPsychometricSamplePlan",
    "PsychometricBlueprintItem",
    "build_joint_psychometric_answer_plan",
    "build_psychometric_blueprint",
    "build_psychometric_choice_key",
]
