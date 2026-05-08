"""
风控模块
=========

实盘绝对不能没有的几道安全阀:

1. 头寸限额: 单对/总账户/单方向
2. 波动率分配: 波动大的对分配少, vol-targeting
3. 最大回撤熔断: 触发就清仓 + 暂停 N 小时
4. 紧急 kill switch: 单一参数禁用全部新开仓
"""

import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass
class RiskConfig:
    # 资金配置
    max_account_leverage: float = 1.0          # 净杠杆 (永续两腿对冲后)
    max_pair_weight: float = 0.15              # 单对最大占总账户比例
    max_pairs_concurrent: int = 8              # 同时持仓的最大对数

    # 波动率目标
    target_vol_annual: float = 0.20            # 单对目标年化波动 20%
    vol_lookback_hours: int = 168              # 算波动率用 7 天

    # 熔断
    daily_loss_limit: float = 0.03             # 单日亏 3% 暂停
    max_drawdown_limit: float = 0.10           # 累计回撤 10% 全清仓
    cooldown_hours: int = 12                   # 熔断后冷却时长

    # 紧急
    kill_switch: bool = False                  # 全局停止开新仓


@dataclass
class PortfolioState:
    """跑实盘时需要持久化的所有状态"""
    starting_equity: float
    current_equity: float = 0.0
    high_water_mark: float = 0.0
    daily_pnl: Dict[str, float] = field(default_factory=dict)  # 'YYYY-MM-DD' -> pnl
    cooldown_until: Optional[datetime] = None
    halted: bool = False

    def update_equity(self, new_equity, now=None):
        now = now or datetime.now(timezone.utc)
        self.current_equity = new_equity
        self.high_water_mark = max(self.high_water_mark, new_equity)
        # 累积当日 pnl
        date_key = now.strftime("%Y-%m-%d")
        prev = self.daily_pnl.get(date_key, 0.0)
        # 这里简化: 假设每次调用 update_equity 时已经知道增量
        # 实际应在 trade fill 时累加,而不是这里推导
        return self

    def drawdown(self):
        if self.high_water_mark <= 0:
            return 0.0
        return (self.current_equity - self.high_water_mark) / self.high_water_mark


class RiskManager:
    """
    实盘前传入候选交易,返回是否允许 + 调整后的头寸大小。
    """

    def __init__(self, config: RiskConfig, state: PortfolioState):
        self.config = config
        self.state = state

    # --------- 检查 ---------
    def check_halted(self, now=None):
        now = now or datetime.now(timezone.utc)
        if self.config.kill_switch:
            return True, "kill switch enabled"
        if self.state.halted:
            return True, "halted by drawdown circuit breaker"
        if self.state.cooldown_until and now < self.state.cooldown_until:
            mins = (self.state.cooldown_until - now).total_seconds() / 60
            return True, f"in cooldown for another {mins:.0f} min"

        # 累计回撤检查
        dd = self.state.drawdown()
        if dd <= -self.config.max_drawdown_limit:
            self.state.halted = True
            return True, f"max drawdown {dd*100:.1f}% triggered"

        # 单日亏损检查
        date_key = now.strftime("%Y-%m-%d")
        today_pnl = self.state.daily_pnl.get(date_key, 0.0)
        if (today_pnl / self.state.starting_equity) <= -self.config.daily_loss_limit:
            self.state.cooldown_until = now + timedelta(hours=self.config.cooldown_hours)
            return True, f"daily loss limit hit ({today_pnl:.0f})"

        return False, "ok"

    # --------- 仓位 sizing ---------
    def size_position(self, pair_returns_history: pd.Series, account_equity: float,
                      current_open_pairs: int):
        """
        用波动率目标决定单对名义敞口。
        pair_returns_history: 该对配对的历史 strategy_ret 序列
        返回: 单腿名义美元金额 (两腿应对称, 即 long A 多少美元 = short B 多少美元)
        """
        if current_open_pairs >= self.config.max_pairs_concurrent:
            return 0.0
        if len(pair_returns_history) < 24:
            # 不够样本,保守给最低
            return account_equity * self.config.max_pair_weight * 0.3

        # 估计该对的小时波动 -> 年化
        hourly_vol = pair_returns_history.iloc[-self.config.vol_lookback_hours:].std()
        ann_vol = hourly_vol * np.sqrt(24 * 365)
        if ann_vol <= 0:
            return 0.0

        # 缩放到目标波动率
        scale = self.config.target_vol_annual / ann_vol
        # 单对预算的上限
        max_alloc = account_equity * self.config.max_pair_weight
        # 单腿名义 (两腿对冲, 资金占用约等于单腿)
        size = min(account_equity * scale, max_alloc)
        return max(0.0, size)

    def check_account_exposure(self, current_total_notional, planned_add):
        """检查加上这笔新仓后会不会超出总杠杆"""
        max_total = self.state.current_equity * self.config.max_account_leverage * \
                    self.config.max_pairs_concurrent * self.config.max_pair_weight
        return (current_total_notional + planned_add) <= max_total

    # --------- 事件处理 ---------
    def record_trade_pnl(self, pnl, now=None):
        """成交后记账"""
        now = now or datetime.now(timezone.utc)
        date_key = now.strftime("%Y-%m-%d")
        self.state.daily_pnl[date_key] = self.state.daily_pnl.get(date_key, 0.0) + pnl
        self.state.current_equity += pnl
        self.state.high_water_mark = max(self.state.high_water_mark,
                                         self.state.current_equity)

    def reset_cooldown(self):
        self.state.cooldown_until = None
        self.state.halted = False


if __name__ == "__main__":
    # 自检
    cfg = RiskConfig()
    state = PortfolioState(starting_equity=10000, current_equity=10000,
                           high_water_mark=10000)
    rm = RiskManager(cfg, state)

    # 模拟一个假回报序列
    np.random.seed(0)
    rets = pd.Series(np.random.randn(200) * 0.005)
    size = rm.size_position(rets, 10000, current_open_pairs=2)
    print(f"建议单腿名义: ${size:.0f}")

    halted, reason = rm.check_halted()
    print(f"是否停止: {halted}, 原因: {reason}")

    # 模拟亏损触发熔断
    rm.record_trade_pnl(-400)  # 亏 4%
    halted, reason = rm.check_halted()
    print(f"亏 4% 后: halted={halted}, {reason}")
