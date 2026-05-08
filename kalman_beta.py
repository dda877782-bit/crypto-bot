"""
Kalman 滤波动态对冲比率
========================

固定 OLS β 的问题: 协整关系不是静态的,Luna 崩盘前 stETH/ETH 的关系
和崩盘中完全不同。Kalman 滤波让 β 跟着市场状态平滑演化。

状态空间模型:
    状态:    x_t = [alpha_t, beta_t]^T
    转移:    x_t = x_{t-1} + w_t,   w_t ~ N(0, Q)   (随机游走)
    观测:    y_t = [1, x_obs_t] x_t + v_t,  v_t ~ N(0, R)

调参直觉:
    Q 大 → β 适应快,但噪音大,容易过度反应短期波动
    Q 小 → β 平滑,但反应慢,可能错过 regime change
    R 是观测噪音,通常用价差的样本方差初始化
"""

import numpy as np
import pandas as pd


class KalmanHedge:
    """
    递推估计 hedge ratio (alpha, beta) 的 Kalman 滤波器。

    用法:
        kf = KalmanHedge(delta=1e-4, R=1e-3)
        for y_t, x_t in zip(asset_a, asset_b):
            alpha, beta = kf.update(y_t, x_t)
    """

    def __init__(self, delta=1e-4, R=1e-3):
        # 状态: [alpha, beta]
        self.x = np.zeros(2)
        # 状态协方差,初始大表示"我们对初值不确定"
        self.P = np.eye(2) * 1e3
        # 状态噪声协方差 Q,delta 控制 β 演化速度
        self.Q = np.eye(2) * delta
        # 观测噪声方差
        self.R = R
        self.history = []

    def update(self, y, x):
        """单步更新,输入观测 (y, x) 返回当前 (alpha, beta)"""
        # 观测矩阵 H = [1, x]
        H = np.array([1.0, x])

        # ---- Predict ----
        # 状态转移是单位矩阵,所以 x 不变,只增加 P
        self.P = self.P + self.Q

        # ---- Update ----
        # 创新 (innovation)
        y_hat = H @ self.x
        innovation = y - y_hat
        # 创新方差
        S = H @ self.P @ H.T + self.R
        # 卡尔曼增益
        K = self.P @ H.T / S
        # 更新状态
        self.x = self.x + K * innovation
        # 更新协方差: P = (I - K H) P
        self.P = self.P - np.outer(K, H) @ self.P

        alpha, beta = self.x[0], self.x[1]
        self.history.append({
            "alpha": alpha,
            "beta": beta,
            "innovation": innovation,
            "S": S,
        })
        return alpha, beta

    def run_series(self, y_series, x_series):
        """
        批量运行,返回每步的 (alpha, beta, spread, z) DataFrame。

        spread_t = y_t - beta_t * x_t - alpha_t  (即创新, 应该 ~ N(0, S_t))
        z_t = innovation_t / sqrt(S_t)             (标准化创新, 即时 z-score)
        """
        rows = []
        for y, x in zip(y_series, x_series):
            self.update(y, x)
            h = self.history[-1]
            spread = h["innovation"]                    # 已经是 y - alpha - beta*x
            z = spread / np.sqrt(h["S"])
            rows.append({
                "alpha": h["alpha"],
                "beta": h["beta"],
                "spread": spread,
                "z": z,
            })
        df = pd.DataFrame(rows, index=y_series.index)
        return df


if __name__ == "__main__":
    # 自检: 让真实 β 在中间从 2.0 突然跳到 3.0
    np.random.seed(0)
    n = 1000
    x = np.cumsum(np.random.randn(n)) + 100
    true_beta = np.where(np.arange(n) < 500, 2.0, 3.0)
    y = true_beta * x + np.random.randn(n) * 0.5

    kf = KalmanHedge(delta=1e-3, R=0.5)
    res = kf.run_series(pd.Series(y), pd.Series(x))

    print("Kalman β 自检 (真实 β: 0-500 步=2.0, 500-1000 步=3.0)")
    print(f"  step 100  estimated β = {res['beta'].iloc[100]:.3f}")
    print(f"  step 400  estimated β = {res['beta'].iloc[400]:.3f}")
    print(f"  step 600  estimated β = {res['beta'].iloc[600]:.3f}")
    print(f"  step 900  estimated β = {res['beta'].iloc[900]:.3f}")
