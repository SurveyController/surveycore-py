from random import Random
from statistics import variance

import pytest

from surveycore.core.psychometrics import joint_optimizer as joint
from surveycore.core.task import ExecutionConfig


def make_plan(monkeypatch, weights, bias="custom", *, ordinal=False):
    rng = Random(42)
    monkeypatch.setattr(joint, "randn", lambda: rng.gauss(0, 1))
    ids = range(1, len(weights) + 1)
    kind = "single" if ordinal else "scale"
    config = ExecutionConfig(
        target_num=1000,
        psycho_target_alpha=0.85,
        question_config_index_map={i: (kind, i - 1) for i in ids},
        question_dimension_map=dict.fromkeys(ids, "A"),
        question_psycho_bias_map=dict.fromkeys(ids, bias),
        question_ordinal_score_map={i: [4, 3, 2, 1, 0] for i in ids} if ordinal else {},
        scale_prob=weights,
        single_prob=weights,
    )
    plan = joint.build_joint_psychometric_answer_plan(config)
    assert plan is not None
    columns = [[plan.get_choice(s, i) for s in range(1000)] for i in ids]
    return columns, plan.diagnostics_by_dimension["A"]


@pytest.mark.parametrize(("bias", "expected"), [
    ("custom", [200] * 5),
    ("center", [111, 222, 334, 222, 111]),
    ("right", [67, 133, 200, 267, 333]),
    ("left", [333, 267, 200, 133, 67]),
])
def test_fixed_margins_and_raw_alpha(monkeypatch, bias, expected):
    columns, diag = make_plan(monkeypatch, [-1] * 6, bias)
    for col in columns:
        assert [col.count(i) for i in range(5)] == expected
    actual = 6 / 5 * (1 - sum(map(variance, columns)) / variance(map(sum, zip(*columns, strict=True))))
    assert diag.actual_alpha == pytest.approx(actual)
    assert abs(actual - 0.85) < 0.002
    assert diag.alpha_defined and not diag.degraded_for_ratio


def test_infeasible_target_uses_fixed_margin_ceiling(monkeypatch):
    _, diag = make_plan(monkeypatch, [[1] * 5, [0, 1, 8, 1, 0]])
    assert diag.degraded_for_ratio
    assert diag.max_alpha == pytest.approx(8 / 15)
    assert diag.actual_alpha == diag.max_alpha


def test_constant_items_are_undefined(monkeypatch):
    _, diag = make_plan(monkeypatch, [[0, 0, 1, 0, 0]] * 3)
    assert not diag.alpha_defined
    assert diag.max_alpha is None
    assert "无法计算" in diag.reason


def test_ordinal_weights_follow_display_order(monkeypatch):
    columns, _ = make_plan(monkeypatch, [[1, 2, 3, 4, 0]] * 3, ordinal=True)
    for col in columns:
        assert [col.count(i) for i in range(5)] == [100, 200, 300, 400, 0]
