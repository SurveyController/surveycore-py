from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.optimize import minimize
from scipy.stats import chi2


@dataclass(frozen=True)
class ValidityResult:
    sample_count: int
    kmo: float
    item_kmo: list[float]
    bartlett_chi2: float
    bartlett_df: int
    bartlett_p: float
    eigenvalues: list[float]
    loadings: list[list[float]]
    communalities: list[float]
    variance_ratios: list[float]


def _varimax(loadings: NDArray) -> NDArray:
    scale = np.linalg.norm(loadings, axis=1, keepdims=True)
    normalized = loadings / np.where(scale > 0, scale, 1)
    rotation = np.eye(loadings.shape[1])
    previous = 0.0
    for _ in range(500):
        rotated = normalized @ rotation
        gradient = rotated * (rotated**2 - (rotated**2).mean(axis=0))
        left, singular, right = np.linalg.svd(normalized.T @ gradient)
        rotation = left @ right
        objective = singular.sum()
        if objective <= previous * (1 + 1e-7):
            return loadings @ rotation
        previous = objective
    raise RuntimeError("Varimax 旋转未收敛")


def _minres(corr: NDArray, initial: NDArray, count: int) -> NDArray:
    def residual(uniqueness: NDArray) -> tuple[float, NDArray]:
        reduced = corr - np.diag(uniqueness)
        values, vectors = np.linalg.eigh(reduced)
        basis = vectors[:, -count:]
        error = reduced - (basis * values[-count:].clip(min=0)) @ basis.T
        return float(np.sum(error**2)), -2 * np.diag(error)

    fit = minimize(
        residual,
        initial,
        jac=True,
        method="L-BFGS-B",
        bounds=[(0.005, 1.0)] * len(corr),
        options={"maxiter": 1000},
    )
    if not fit.success:
        raise RuntimeError(f"MINRES 拟合未收敛，{fit.message}")
    values, vectors = np.linalg.eigh(corr - np.diag(fit.x))
    if values[-count] <= 0:
        raise ValueError("可提取的正特征值不足，请减少因子数")
    loadings = vectors[:, -count:] * np.sqrt(values[-count:])
    if count > 1:
        loadings = _varimax(loadings)
    order = np.argsort(-np.sum(loadings**2, axis=0))
    loadings = loadings[:, order]
    peaks = np.abs(loadings).argmax(axis=0)
    return loadings * np.sign(loadings[peaks, np.arange(count)])


def analyze_validity(responses: ArrayLike, *, n_factors: int) -> ValidityResult:
    """按行输入完整样本，按列输入已统一计分方向的题目。采用 Pearson 相关、MINRES 和 Varimax。"""
    data = np.asarray(responses)
    if data.ndim != 2 or data.dtype.kind not in "iuf":
        raise ValueError("需要二维数值作答矩阵")
    n, p = data.shape
    if p < 3 or n <= p:
        raise ValueError("至少需要 3 道题，样本数须大于题数")
    if type(n_factors) is not int or not 1 <= n_factors < p:
        raise ValueError("因子数必须是小于题数的正整数")
    if (p - n_factors) ** 2 < p + n_factors:
        raise ValueError("因子数过多，模型自由度为负")
    if not np.isfinite(data).all():
        raise ValueError("作答矩阵包含缺失值或无穷值")
    constant = np.flatnonzero((data == data[0]).all(axis=0))
    if constant.size:
        raise ValueError(f"存在常量题，列号 {(constant + 1).tolist()}")
    corr = np.corrcoef(data, rowvar=False)
    eigenvalues = np.linalg.eigvalsh(corr)
    if eigenvalues[0] <= np.finfo(float).eps * p * eigenvalues[-1]:
        raise ValueError("相关矩阵奇异，请检查重复题或线性相关题")
    precision = np.linalg.inv(corr)
    initial = 1 / np.diag(precision)
    partial_sq = precision**2 * np.outer(initial, initial)
    corr_sq = corr**2
    np.fill_diagonal(partial_sq, 0)
    np.fill_diagonal(corr_sq, 0)
    r = corr_sq.sum(axis=0)
    denominator = r + partial_sq.sum(axis=0)
    if np.any(denominator <= np.finfo(float).eps):
        raise ValueError("存在与其余题目均不相关的题目，无法计算逐题 KMO")
    statistic = float(-(n - 1 - (2 * p + 5) / 6) * np.log(eigenvalues).sum())
    df = p * (p - 1) // 2
    loadings = _minres(corr, initial, n_factors)
    return ValidityResult(
        sample_count=n,
        kmo=float(r.sum() / denominator.sum()),
        item_kmo=(r / denominator).tolist(),
        bartlett_chi2=statistic,
        bartlett_df=df,
        bartlett_p=float(chi2.sf(statistic, df)),
        eigenvalues=eigenvalues[::-1].tolist(),
        loadings=loadings.tolist(),
        communalities=(loadings**2).sum(axis=1).tolist(),
        variance_ratios=(loadings**2).mean(axis=0).tolist(),
    )
