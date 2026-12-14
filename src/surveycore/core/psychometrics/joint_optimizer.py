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
from surveycore.core.psychometrics.utils import randn
from surveycore.core.questions.utils import normalize_droplist_probs
from surveycore.providers.contracts import ensure_survey_question_meta

if TYPE_CHECKING:
    from surveycore.core.task import ExecutionConfig

logger = logging.getLogger(__name__)

JOINT_PSYCHOMETRIC_SUPPORTED_TYPES = frozenset({"single", "scale", "score", "dropdown", "matrix"})
_PSYCHO_BIAS_CHOICES = {"left", "center", "right"}
_ALPHA_TOLERANCE = 0.0005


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
    bias: Any,
) -> List[float]:
    if probability_config == -1 or probability_config is None:
        if isinstance(bias, str) and bias.strip().lower() in _PSYCHO_BIAS_CHOICES:
            return build_bias_target_probabilities(option_count, bias.strip().lower())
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
    max_alpha: Optional[float] = None
    alpha_defined: bool = False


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
            targets = _resolve_target_probabilities(probability_config, option_count, row_bias)
            if score_map:
                targets = [targets[i] for i in sorted(range(option_count), key=score_map.__getitem__)]
            grouped_items.setdefault(dimension, []).append(
                PsychometricBlueprintItem(
                    question_index=question_num,
                    question_type=question_type,
                    option_count=option_count,
                    bias=bias,
                    target_probabilities=targets,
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


def _fit_dimension(
    items: List[PsychometricBlueprintItem],
    sample_count: int,
    target: float,
    reversed_keys: set[str],
) -> tuple[float, Optional[float], Dict[str, List[int]]]:
    k = len(items)
    columns = []
    for item in items:
        quotas = _build_integer_quotas(item.target_probabilities, sample_count)
        if item.choice_key in reversed_keys:
            quotas.reverse()
        columns.append([score for score, count in enumerate(quotas) for _ in range(count)])

    def dispersion(values: list[int]) -> int:
        return sample_count * sum(x * x for x in values) - sum(values) ** 2

    item_sum = sum(map(dispersion, columns))

    def alpha(totals: list[int]) -> float:
        total = dispersion(totals)
        return k / (k - 1) * (1 - item_sum / total) if total else -math.inf

    maximum = alpha([sum(row) for row in zip(*columns, strict=True)]) if item_sum else None
    theta = [randn() for _ in range(sample_count)]
    order = sorted(range(sample_count), key=theta.__getitem__)
    best = [[0] * sample_count for _ in items]
    for column, assigned in zip(columns, best, strict=True):
        for index, score in zip(order, column, strict=True):
            assigned[index] = score
    actual = maximum if maximum is not None else 0.0
    if actual > target + _ALPHA_TOLERANCE:
        noise = [[randn() for _ in theta] for _ in items]
        sigma = compute_sigma_e_from_alpha(target, k)
        low, high = 0.0, 1.0
        mix = sigma / (1 + sigma)
        for _ in range(14):
            totals = [0] * sample_count
            trial = []
            for column, errors in zip(columns, noise, strict=True):
                scores = [(1 - mix) * t + mix * e for t, e in zip(theta, errors, strict=True)]
                assigned = [0] * sample_count
                for index, score in zip(sorted(range(sample_count), key=scores.__getitem__), column, strict=True):
                    assigned[index] = score
                    totals[index] += score
                trial.append(assigned)
            observed = alpha(totals)
            if abs(observed - target) < abs(actual - target):
                best, actual = trial, observed
            if abs(actual - target) <= _ALPHA_TOLERANCE:
                break
            if observed > target:
                low = mix
            else:
                high = mix
            mix = (low + high) / 2

    choices = {}
    for item, column in zip(items, best, strict=True):
        lookup = [item.choice_index_for_score(i) for i in range(item.option_count)]
        if item.choice_key in reversed_keys:
            lookup.reverse()
        choices[item.choice_key] = [lookup[x] for x in column]
    return actual, maximum, choices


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

        dimension_orientation = infer_dimension_orientation(items)
        reversed_keys = set(dimension_orientation.reversed_keys)
        actual_alpha, maximum, best_choices_by_item = _fit_dimension(
            items, sample_count, target_alpha, reversed_keys
        )
        degraded_for_ratio = maximum is None or maximum + 1e-12 < target_alpha
        reason = ""
        if maximum is None:
            reason = "题目得分均无变异，无法计算 α"
        elif degraded_for_ratio:
            reason = f"固定配额下 α 上限为 {maximum:.4f}"
        elif abs(actual_alpha - target_alpha) > _ALPHA_TOLERANCE:
            reason = "本次拟合未达到目标精度"
        elif dimension_orientation.ambiguous_anchor:
            reason = "维度主方向不明确，未自动判反向题"
        diagnostics_by_dimension[normalized_dimension] = JointPsychometricDimensionDiagnostic(
            dimension=normalized_dimension,
            item_count=item_count,
            sample_count=sample_count,
            target_alpha=target_alpha,
            actual_alpha=actual_alpha,
            max_alpha=maximum,
            alpha_defined=maximum is not None,
            degraded_for_ratio=degraded_for_ratio,
            anchor_direction=dimension_orientation.anchor_direction,
            anchor_strength=dimension_orientation.anchor_strength,
            reverse_item_count=len(reversed_keys),
            ambiguous_anchor=dimension_orientation.ambiguous_anchor,
            reason=reason,
        )
        if degraded_for_ratio:
            logger.warning("维度[%s]保留选项比例，目标α=%.3f，%s", normalized_dimension, target_alpha, reason)
        else:
            logger.info("维度[%s]实际α=%.4f，目标α=%.3f，%s", normalized_dimension, actual_alpha, target_alpha, reason)

        for item in items:
            runtime_item = item.to_runtime_item()
            runtime_items.append(runtime_item)
            item_dimension_map[item.choice_key] = normalized_dimension
            assigned = best_choices_by_item[item.choice_key]
            has_locked_items = True
            for sample_index, choice in enumerate(assigned):
                answers_by_sample[sample_index][item.choice_key] = choice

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
