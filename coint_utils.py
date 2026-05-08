"""
最小化协整检验工具
==================

不依赖 statsmodels,只用 numpy + scipy 实现:
- ADF (Augmented Dickey-Fuller) 单位根检验
- Engle-Granger 两步法协整检验
- 半衰期 (mean-reversion half-life) 估算

ADF 临界值用 MacKinnon (2010) 的标准近似值。
对于教学/研究够用,生产环境建议用 statsmodels.tsa.stattools.coint。
"""

import numpy as np
from scipy import stats


# MacKinnon 1% / 5% / 10% 临界值 (大样本,Case 2: 含截距,不含趋势)
ADF_CRIT = {"1%": -3.43, "5%": -2.86, "10%": -2.57}


def _ols(y, X):
    """最小二乘,返回 (beta, residuals, stderr_of_beta)"""
    X = np.atleast_2d(X)
    if X.shape[0] != len(y):
        X = X.T
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    n, k = X.shape
    sigma2 = (resid @ resid) / (n - k)
    cov = sigma2 * np.linalg.inv(X.T @ X)
    se = np.sqrt(np.diag(cov))
    return beta, resid, se


def adf_test(y, max_lag=4):
    """
    Augmented Dickey-Fuller 单位根检验。

    回归: Δy_t = α + ρ * y_{t-1} + Σ γ_i * Δy_{t-i} + ε_t
    H0: ρ = 0 (存在单位根, 非平稳)
    H1: ρ < 0 (平稳)

    返回 (t_stat, p_value_approx)
    """
    y = np.asarray(y, dtype=float)
    dy = np.diff(y)                       # Δy_t
    y_lag = y[:-1]                        # y_{t-1}

    # 构造解释变量矩阵: [常数, y_lag, Δy_{t-1}, ..., Δy_{t-p}]
    n = len(dy)
    cols = [np.ones(n - max_lag), y_lag[max_lag:]]
    for i in range(1, max_lag + 1):
        cols.append(dy[max_lag - i: -i] if i < max_lag else dy[max_lag - i:n - i])
    X = np.column_stack(cols)
    target = dy[max_lag:]

    beta, resid, se = _ols(target, X)
    t_stat = beta[1] / se[1]              # t 统计量,关注 y_lag 项

    # 用 MacKinnon 近似把 t-stat 转成 p-value
    # 这里用一个简化的查表插值(粗略但够用)
    if t_stat <= ADF_CRIT["1%"]:
        p = 0.005
    elif t_stat <= ADF_CRIT["5%"]:
        # 在 1% 和 5% 之间线性插值
        p = 0.01 + (t_stat - ADF_CRIT["1%"]) / (ADF_CRIT["5%"] - ADF_CRIT["1%"]) * 0.04
    elif t_stat <= ADF_CRIT["10%"]:
        p = 0.05 + (t_stat - ADF_CRIT["5%"]) / (ADF_CRIT["10%"] - ADF_CRIT["5%"]) * 0.05
    else:
        # 超过 10% 临界值,粗略给一个大于 0.1 的值
        p = min(0.5, 0.1 + (t_stat - ADF_CRIT["10%"]) * 0.1)
    return t_stat, p


def engle_granger_coint(y, x):
    """
    Engle-Granger 两步法协整检验。

    步骤:
        1. OLS 回归 y = α + β*x
        2. 对残差做 ADF 检验
        3. 残差平稳 → y 和 x 协整

    返回 (t_stat, p_value, beta)
    """
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    X = np.column_stack([np.ones(len(x)), x])
    beta, resid, _ = _ols(y, X)
    t_stat, p = adf_test(resid, max_lag=4)
    return t_stat, p, beta[1]


def half_life(spread):
    """
    估算价差的均值回归半衰期 (单位: 周期数)。

    回归: Δs_t = λ * s_{t-1} + α + ε_t
    half_life = -ln(2) / λ

    半衰期越短越好交易,>200 周期基本没法用。
    """
    s = np.asarray(spread, dtype=float)
    s = s[~np.isnan(s)]
    ds = np.diff(s)
    s_lag = s[:-1]
    X = np.column_stack([np.ones(len(s_lag)), s_lag])
    beta, _, _ = _ols(ds, X)
    lam = beta[1]
    if lam >= 0:
        return np.inf  # 没有均值回归
    return -np.log(2) / lam


if __name__ == "__main__":
    # 自检: 协整序列 vs 独立序列
    np.random.seed(0)
    n = 1000

    # case 1: 协整 (y = 2*x + 平稳噪声)
    x = np.cumsum(np.random.randn(n))
    y_coint = 2 * x + np.random.randn(n) * 0.5
    t1, p1, b1 = engle_granger_coint(y_coint, x)
    print(f"协整对:  t={t1:.2f}  p={p1:.4f}  β={b1:.3f}")

    # case 2: 独立的两个随机游走
    y_indep = np.cumsum(np.random.randn(n))
    t2, p2, b2 = engle_granger_coint(y_indep, x)
    print(f"独立对:  t={t2:.2f}  p={p2:.4f}  β={b2:.3f}")

    # 半衰期检验
    spread = y_coint - b1 * x
    print(f"协整对半衰期: {half_life(spread):.1f} 周期")
