import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
analyze_validity = pytest.importorskip("surveycore.core.psychometrics.validity").analyze_validity


def test_factor_analyzer_051_reference():
    rng = np.random.default_rng(0)
    factors = rng.normal(size=(300, 2)).repeat(4, axis=1)
    data = np.round(3 + factors + rng.normal(size=(300, 8)) * 0.7).clip(1, 5)
    original = data.copy()
    result = analyze_validity(data, n_factors=2)
    np.testing.assert_array_equal(data, original)
    assert result.bartlett_df == 28
    assert result.bartlett_chi2 == pytest.approx(1115.2159852)
    assert result.bartlett_p == pytest.approx(5.65129945e-217, abs=0, rel=1e-6)
    assert result.kmo == pytest.approx(0.814500237)
    assert result.item_kmo[0] == pytest.approx(0.80561949)
    expected = [
        [0.800677, 0.016193],
        [0.781122, -0.052180],
        [0.799769, -0.049682],
        [0.793563, 0.023363],
        [-0.048418, 0.767446],
        [-0.006159, 0.750493],
        [-0.042417, 0.806931],
        [0.027367, 0.786374],
    ]
    np.testing.assert_allclose(result.loadings, expected, atol=1e-4)
    assert sum(result.variance_ratios) == pytest.approx(np.mean(result.communalities))


@pytest.mark.parametrize(
    ("issue", "message"),
    [
        ("empty", "二维"),
        ("constant", "常量题"),
        ("duplicate", "奇异"),
        ("missing", "缺失值"),
        ("small", "样本数"),
        ("many", "自由度"),
    ],
)
def test_invalid_responses(issue, message):
    data = np.random.default_rng(42).normal(size=(100, 4))
    if issue == "empty":
        data = []
    elif issue == "constant":
        data[:, 1] = 2
    elif issue == "duplicate":
        data[:, 2] = data[:, 0]
    elif issue == "missing":
        data[0, 2] = np.nan
    elif issue == "small":
        data = data[:4]
    with pytest.raises(ValueError, match=message):
        analyze_validity(data, n_factors=2 if issue == "many" else 1)
