"""
Live Trader v2 - 修复版
=========================

本版相对 v1 的改动:
1. ✅ 修复 ccxt sandbox 弃用 (手动 testnet URL)
2. ✅ 修复 ticker bid/ask 为 None 的崩溃
3. ✅ 修复 postOnly 立即成交被拒 (改 IOC)
4. ✅ 添加数量精度处理 + 量级 sanity check
5. ✅ 添加 z-score 异常检测 (>10 跳过)
6. ✅ Telegram 详细推送: 开仓/平仓/信号/手续费/滑点
7. ✅ 策略优化日志 (CSV 文件,记录每笔交易完整数据)
8. ✅ 估算手续费和滑点
9. ✅ 改进的错误恢复 (单个 pair 出错不影响其他)
"""

from __future__ import annotations
import os
import time
import csv
import pickle
import logging
import signal as sys_signal
from pathlib import Path
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

try:
    import ccxt
except ImportError:
    ccxt = None

from kalman_beta import KalmanHedge
from coint_utils import engle_granger_coint, half_life
from risk_manager import RiskConfig, RiskManager, PortfolioState
from monitoring import TelegramAlerts
from itertools import combinations


@dataclass
class BotConfig:
    universe: List[str] = field(default_factory=lambda: [
        "BTC/USDT:USDT", "ETH/USDT:USDT", "BNB/USDT:USDT",
        "SOL/USDT:USDT", "AVAX/USDT:USDT", "LINK/USDT:USDT",
        "DOT/USDT:USDT", "ATOM/USDT:USDT", "NEAR/USDT:USDT",
        "LTC/USDT:USDT",
    ])
    timeframe: str = "1h"
    train_lookback_days: int = 30
    refresh_interval_hours: int = 24
    top_n_pairs: int = 5
    z_entry: float = 2.0
    z_exit: float = 0.5
    z_stop: float = 4.0
    z_anomaly_threshold: float = 10.0
    kalman_delta: float = 5e-5

    tick_interval_seconds: int = 60
    use_market_orders: bool = False
    limit_offset_bps: float = 5.0

    pair_size_usd: float = 500.0

    paper: bool = True
    state_file: str = "./bot_state.pkl"
    log_file: str = "./bot.log"
    trade_csv: str = "./trades.csv"
    telegram_enabled: bool = True


@dataclass
class BotState:
    portfolio: PortfolioState
    active_pairs: List[Dict] = field(default_factory=list)
    open_positions: Dict[str, Dict] = field(default_factory=dict)
    last_refresh: Optional[datetime] = None
    last_heartbeat: Optional[datetime] = None
    trade_log: List[Dict] = field(default_factory=list)


class StateStore:
    def __init__(self, path):
        self.path = Path(path)

    def save(self, state: BotState):
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            pickle.dump(state, f)
        tmp.replace(self.path)

    def load(self) -> Optional[BotState]:
        if not self.path.exists():
            return None
        try:
            with open(self.path, "rb") as f:
                return pickle.load(f)
        except Exception:
            return None


class TradeLogger:
    """记录每笔交易完整数据,后续 pandas 读取分析"""
    HEADERS = [
        "timestamp", "action", "pair", "direction",
        "z_score", "beta", "sym_a", "sym_b",
        "price_a", "price_b", "qty_a", "qty_b",
        "notional_usd", "fee_estimate", "slippage_bps_a", "slippage_bps_b",
        "pnl_usd", "equity_after", "drawdown",
        "open_positions_count", "trigger_reason"
    ]

    def __init__(self, csv_path):
        self.path = Path(csv_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            with open(self.path, "w", newline="") as f:
                csv.writer(f).writerow(self.HEADERS)

    def log(self, **kwargs):
        row = [kwargs.get(h, "") for h in self.HEADERS]
        with open(self.path, "a", newline="") as f:
            csv.writer(f).writerow(row)


class PairTracker:
    def __init__(self, sym_a: str, sym_b: str, kf: KalmanHedge):
        self.sym_a = sym_a
        self.sym_b = sym_b
        self.kf = kf
        self.last_z = None
        self.last_beta = None
        self.position: int = 0
        self.entry_z: Optional[float] = None
        self.entry_time: Optional[datetime] = None

    def key(self):
        return f"{self.sym_a}|{self.sym_b}"

    def update(self, price_a: float, price_b: float):
        alpha, beta = self.kf.update(price_a, price_b)
        h = self.kf.history[-1]
        z = h["innovation"] / np.sqrt(max(h["S"], 1e-9))
        self.last_z = z
        self.last_beta = beta
        return z, beta

    def signal(self, cfg: BotConfig) -> Optional[int]:
        z = self.last_z
        if z is None or np.isnan(z):
            return None
        if abs(z) > cfg.z_anomaly_threshold:
            return None
        if self.position != 0:
            if abs(z) > cfg.z_stop:
                return 0
            if abs(z) < cfg.z_exit:
                return 0
            return None
        if z > cfg.z_entry:
            return -1
        if z < -cfg.z_entry:
            return +1
        return None


def safe_ticker_prices(ticker: dict) -> Optional[tuple]:
    """从 ticker 安全提取 (bid, ask, mid)"""
    if not ticker:
        return None
    bid = ticker.get("bid") or ticker.get("last") or ticker.get("close")
    ask = ticker.get("ask") or ticker.get("last") or ticker.get("close")
    if not bid or not ask:
        return None
    try:
        bid, ask = float(bid), float(ask)
        if bid <= 0 or ask <= 0:
            return None
        return bid, ask, (bid + ask) / 2
    except (TypeError, ValueError):
        return None


class PairsTradingBot:
    def __init__(self, config: BotConfig, risk_config: RiskConfig = None):
        if ccxt is None:
            raise RuntimeError("需要 pip install ccxt")
        self.cfg = config
        self.risk_cfg = risk_config or RiskConfig()

        Path(config.log_file).parent.mkdir(parents=True, exist_ok=True)
        Path(config.state_file).parent.mkdir(parents=True, exist_ok=True)

        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[
                logging.FileHandler(config.log_file),
                logging.StreamHandler(),
            ],
        )
        self.log = logging.getLogger("bot")

        self.telegram = None
        if config.telegram_enabled:
            tg_token = os.getenv("TELEGRAM_TOKEN")
            tg_chat = os.getenv("TELEGRAM_CHAT")
            if tg_token and tg_chat:
                try:
                    self.telegram = TelegramAlerts(tg_token, tg_chat)
                    self.log.info("Telegram 已启用")
                except Exception as e:
                    self.log.warning(f"Telegram 初始化失败: {e}")

        self.exchange = self._init_exchange()

        try:
            self.exchange.load_markets()
            self.log.info(f"加载 {len(self.exchange.markets)} 个市场")
        except Exception as e:
            self.log.warning(f"load_markets 失败: {e}")

        self.store = StateStore(config.state_file)
        loaded = self.store.load()
        if loaded:
            self.log.info(f"恢复状态: {len(loaded.open_positions)} 个持仓")
            self.state = loaded
        else:
            self.log.info("初始化新状态")
            balance = self._fetch_balance()
            portfolio = PortfolioState(
                starting_equity=balance, current_equity=balance,
                high_water_mark=balance,
            )
            self.state = BotState(portfolio=portfolio)

        self.risk = RiskManager(self.risk_cfg, self.state.portfolio)
        self.trade_csv = TradeLogger(config.trade_csv)

        self._stop = False
        sys_signal.signal(sys_signal.SIGINT, self._handle_stop)
        sys_signal.signal(sys_signal.SIGTERM, self._handle_stop)

    def _handle_stop(self, signum, frame):
        self.log.info("收到停止信号, 优雅退出中...")
        self._stop = True

    def _init_exchange(self):
        api_key = os.getenv("BINANCE_TESTNET_KEY" if self.cfg.paper else "BINANCE_KEY")
        api_secret = os.getenv("BINANCE_TESTNET_SECRET" if self.cfg.paper else "BINANCE_SECRET")
        if not api_key or not api_secret:
            raise RuntimeError("API key/secret 未设置")

        exchange = ccxt.binanceusdm({
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "options": {
                "defaultType": "future",
                "fetchCurrencies": False,
            },
        })
        if self.cfg.paper:
            exchange.urls['api'] = {
                'fapiPublic':    'https://testnet.binancefuture.com/fapi/v1',
                'fapiPublicV2':  'https://testnet.binancefuture.com/fapi/v2',
                'fapiPublicV3':  'https://testnet.binancefuture.com/fapi/v3',
                'fapiPrivate':   'https://testnet.binancefuture.com/fapi/v1',
                'fapiPrivateV2': 'https://testnet.binancefuture.com/fapi/v2',
                'fapiPrivateV3': 'https://testnet.binancefuture.com/fapi/v3',
            }
        return exchange

    def _fetch_balance(self) -> float:
        try:
            bal = self.exchange.fetch_balance()
            return float(bal["USDT"]["total"])
        except Exception as e:
            self.log.error(f"fetch_balance 失败: {e}")
            return 0.0

    def _fetch_recent_panel(self, lookback_days: int) -> pd.DataFrame:
        bars_per_day = 24 if self.cfg.timeframe == "1h" else 1440
        limit = lookback_days * bars_per_day + 50
        cols = []
        for sym in self.cfg.universe:
            try:
                bars = self.exchange.fetch_ohlcv(sym, self.cfg.timeframe, limit=limit)
                df = pd.DataFrame(bars, columns=["ts", "o", "h", "l", "c", "v"])
                df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
                df = df.set_index("ts")
                cols.append(df["c"].rename(sym))
            except Exception as e:
                self.log.warning(f"  fetch {sym} failed: {e}")
        if not cols:
            return pd.DataFrame()
        return pd.concat(cols, axis=1).dropna()

    def refresh_pairs(self):
        self.log.info("[refresh] 重选配对...")
        prices = self._fetch_recent_panel(self.cfg.train_lookback_days)
        if prices.empty:
            self.log.warning("  数据为空, 跳过")
            return

        candidates = []
        for a, b in combinations(prices.columns, 2):
            try:
                t, p, beta = engle_granger_coint(prices[a].values, prices[b].values)
                if p < 0.05 and beta > 0:
                    spread = prices[a].values - beta * prices[b].values
                    hl = half_life(spread)
                    if 1 < hl < 200:
                        candidates.append({"a": a, "b": b, "p": p, "beta": beta, "hl": hl})
            except Exception:
                continue

        candidates.sort(key=lambda x: x["p"])
        chosen = candidates[: self.cfg.top_n_pairs]
        self.log.info(f"  选出 {len(chosen)} 对: {[(c['a'], c['b']) for c in chosen]}")

        new_active = []
        for c in chosen:
            kf = KalmanHedge(delta=self.cfg.kalman_delta, R=0.001)
            for y, x in zip(prices[c["a"]].values, prices[c["b"]].values):
                kf.update(y, x)
            tracker = PairTracker(c["a"], c["b"], kf)
            tracker.last_beta = c["beta"]

            existing = next(
                (p for p in self.state.active_pairs if p["key"] == tracker.key()),
                None,
            )
            if existing:
                tracker.position = existing.get("position", 0)
                tracker.entry_z = existing.get("entry_z")

            new_active.append({
                "key": tracker.key(),
                "tracker": tracker,
                "position": tracker.position,
                "entry_z": tracker.entry_z,
            })

        old_keys = {p["key"] for p in self.state.active_pairs}
        new_keys = {p["key"] for p in new_active}
        dropped = old_keys - new_keys
        for key in dropped:
            if key in self.state.open_positions:
                self.log.info(f"  配对 {key} 已淘汰, 强制平仓")
                self._close_position(key, reason="pair_dropped")

        self.state.active_pairs = new_active
        self.state.last_refresh = datetime.now(timezone.utc)

        if self.telegram and chosen:
            try:
                pair_list = "\n".join([f"  • {c['a'].split('/')[0]} / {c['b'].split('/')[0]} (p={c['p']:.4f}, hl={c['hl']:.0f}h)"
                                       for c in chosen])
                self.telegram.send(
                    f"🔄 重选配对\n选出 {len(chosen)} 对:\n{pair_list}",
                    severity="info",
                )
            except Exception as e:
                self.log.warning(f"Telegram refresh 推送失败: {e}")

    def tick(self):
        halted, reason = self.risk.check_halted()
        if halted:
            self.log.info(f"[tick] 暂停: {reason}")
            return

        try:
            symbols_set = set()
            for entry in self.state.active_pairs:
                symbols_set.add(entry["tracker"].sym_a)
                symbols_set.add(entry["tracker"].sym_b)
            tickers = self.exchange.fetch_tickers(list(symbols_set))
        except Exception as e:
            self.log.error(f"  fetch_tickers 失败: {e}")
            return

        for entry in self.state.active_pairs:
            tracker: PairTracker = entry["tracker"]
            try:
                t_a = tickers.get(tracker.sym_a)
                t_b = tickers.get(tracker.sym_b)
                p_a = safe_ticker_prices(t_a)
                p_b = safe_ticker_prices(t_b)
                if not p_a or not p_b:
                    continue
                _, _, mid_a = p_a
                _, _, mid_b = p_b
                z, beta = tracker.update(mid_a, mid_b)

                sig = tracker.signal(self.cfg)
                if sig is None or sig == tracker.position:
                    continue

                self.log.info(f"  [{tracker.key()}] z={z:.2f} signal={sig} (was {tracker.position})")
                if sig == 0:
                    reason = "z_exit" if abs(z) < self.cfg.z_exit else "z_stop"
                    self._close_position(tracker.key(), reason=reason)
                else:
                    self._open_position(tracker, sig, mid_a, mid_b, p_a, p_b)

            except Exception as e:
                self.log.exception(f"  处理 {tracker.key()} 异常: {e}")
                continue

    def _open_position(self, tracker: PairTracker, direction: int,
                       price_a: float, price_b: float,
                       prices_a_tuple, prices_b_tuple):
        if abs(tracker.last_z) > self.cfg.z_anomaly_threshold:
            self.log.warning(f"  z={tracker.last_z:.2f} 异常, 跳过开仓")
            return

        equity = self.state.portfolio.current_equity
        size_usd = min(self.cfg.pair_size_usd, equity * self.risk_cfg.max_pair_weight)

        if not self.risk.check_account_exposure(
            current_total_notional=sum(
                p.get("notional", 0) for p in self.state.open_positions.values()
            ),
            planned_add=size_usd * 2,
        ):
            self.log.info(f"  超出总敞口, 拒绝开仓")
            return

        qty_a = size_usd / price_a
        qty_b = (size_usd * abs(tracker.last_beta)) / price_b

        if qty_a <= 0 or qty_b <= 0:
            self.log.warning(f"  非法数量, 跳过")
            return

        side_a = "buy" if direction == +1 else "sell"
        side_b = "sell" if direction == +1 else "buy"

        order_a = self._place_order(tracker.sym_a, side_a, qty_a, price_a)
        if not order_a:
            self.log.error(f"  腿 A 下单失败, 取消开仓")
            return
        order_b = self._place_order(tracker.sym_b, side_b, qty_b, price_b)
        if not order_b:
            self.log.error(f"  腿 B 下单失败, 紧急平掉腿 A")
            try:
                rev_a = "sell" if side_a == "buy" else "buy"
                self._place_order(tracker.sym_a, rev_a, qty_a, price_a, reduce_only=True)
            except Exception as e:
                self.log.error(f"  紧急平仓也失败: {e}")
            return

        fill_price_a = float(order_a.get("average") or order_a.get("price") or price_a)
        fill_price_b = float(order_b.get("average") or order_b.get("price") or price_b)
        bid_a, ask_a, mid_a = prices_a_tuple
        bid_b, ask_b, mid_b = prices_b_tuple
        slip_a_bps = abs(fill_price_a - mid_a) / mid_a * 10000
        slip_b_bps = abs(fill_price_b - mid_b) / mid_b * 10000
        fee_estimate = (size_usd + size_usd * abs(tracker.last_beta)) * 0.0005

        tracker.position = direction
        tracker.entry_z = tracker.last_z
        tracker.entry_time = datetime.now(timezone.utc)

        self.state.open_positions[tracker.key()] = {
            "direction": direction,
            "size_a": qty_a, "size_b": qty_b,
            "entry_price_a": fill_price_a, "entry_price_b": fill_price_b,
            "entry_beta": tracker.last_beta,
            "entry_z": tracker.last_z,
            "entry_time": tracker.entry_time,
            "notional": size_usd * 2,
            "fee_open": fee_estimate,
        }

        self.trade_csv.log(
            timestamp=tracker.entry_time.isoformat(),
            action="OPEN",
            pair=tracker.key(),
            direction=direction,
            z_score=round(tracker.last_z, 4),
            beta=round(tracker.last_beta, 6),
            sym_a=tracker.sym_a, sym_b=tracker.sym_b,
            price_a=round(fill_price_a, 6), price_b=round(fill_price_b, 6),
            qty_a=round(qty_a, 6), qty_b=round(qty_b, 6),
            notional_usd=round(size_usd * 2, 2),
            fee_estimate=round(fee_estimate, 4),
            slippage_bps_a=round(slip_a_bps, 2),
            slippage_bps_b=round(slip_b_bps, 2),
            pnl_usd="",
            equity_after=round(self.state.portfolio.current_equity, 2),
            drawdown=round(self.state.portfolio.drawdown(), 4),
            open_positions_count=len(self.state.open_positions),
            trigger_reason=f"z_entry({tracker.last_z:.2f})",
        )

        self.log.info(f"  开仓 {tracker.key()} dir={direction} size=${size_usd:.0f} "
                      f"fees~${fee_estimate:.2f} slip={slip_a_bps:.1f}/{slip_b_bps:.1f} bps")

        if self.telegram:
            try:
                arrow = "📈" if direction == +1 else "📉"
                direction_text = "做多 spread (买A卖B)" if direction == +1 else "做空 spread (卖A买B)"
                msg = (
                    f"{arrow} 开仓\n"
                    f"配对: {tracker.sym_a.split('/')[0]} / {tracker.sym_b.split('/')[0]}\n"
                    f"方向: {direction_text}\n"
                    f"信号: z = {tracker.last_z:+.2f} (阈值 {self.cfg.z_entry})\n"
                    f"β: {tracker.last_beta:.4f}\n"
                    f"成交 A: ${fill_price_a:.4f} qty={qty_a:.4f}\n"
                    f"成交 B: ${fill_price_b:.4f} qty={qty_b:.4f}\n"
                    f"名义: ${size_usd*2:.0f}\n"
                    f"手续费~${fee_estimate:.2f}\n"
                    f"滑点: {slip_a_bps:.1f}/{slip_b_bps:.1f} bps\n"
                    f"账户: ${self.state.portfolio.current_equity:.2f}"
                )
                self.telegram.send(msg, severity="info")
            except Exception as e:
                self.log.warning(f"  Telegram 开仓推送失败: {e}")

    def _close_position(self, pair_key: str, reason: str = "manual"):
        pos = self.state.open_positions.get(pair_key)
        if not pos:
            return
        sym_a, sym_b = pair_key.split("|")
        side_a = "sell" if pos["direction"] == +1 else "buy"
        side_b = "buy"  if pos["direction"] == +1 else "sell"

        try:
            tickers = self.exchange.fetch_tickers([sym_a, sym_b])
            p_a = safe_ticker_prices(tickers.get(sym_a))
            p_b = safe_ticker_prices(tickers.get(sym_b))
            if not p_a or not p_b:
                self.log.warning(f"  ticker 数据缺失, 暂不平仓 {pair_key}")
                return
            _, _, mid_a = p_a
            _, _, mid_b = p_b
        except Exception as e:
            self.log.error(f"  取价失败 {pair_key}: {e}")
            return

        order_a = self._place_order(sym_a, side_a, pos["size_a"], mid_a, reduce_only=True)
        order_b = self._place_order(sym_b, side_b, pos["size_b"], mid_b, reduce_only=True)
        if not order_a or not order_b:
            self.log.error(f"  平仓订单失败 {pair_key}, 手动检查 Binance")
            return

        fill_price_a = float(order_a.get("average") or order_a.get("price") or mid_a)
        fill_price_b = float(order_b.get("average") or order_b.get("price") or mid_b)

        if pos["direction"] == +1:
            pnl_a = (fill_price_a - pos["entry_price_a"]) * pos["size_a"]
            pnl_b = (pos["entry_price_b"] - fill_price_b) * pos["size_b"]
        else:
            pnl_a = (pos["entry_price_a"] - fill_price_a) * pos["size_a"]
            pnl_b = (fill_price_b - pos["entry_price_b"]) * pos["size_b"]
        gross_pnl = pnl_a + pnl_b
        size_a_usd = pos["size_a"] * fill_price_a
        size_b_usd = pos["size_b"] * fill_price_b
        fee_close = (size_a_usd + size_b_usd) * 0.0005
        total_fee = pos.get("fee_open", 0) + fee_close
        final_pnl = gross_pnl - total_fee

        slip_a_bps = abs(fill_price_a - mid_a) / mid_a * 10000
        slip_b_bps = abs(fill_price_b - mid_b) / mid_b * 10000

        self.risk.record_trade_pnl(final_pnl)

        hold_seconds = (datetime.now(timezone.utc) - pos["entry_time"]).total_seconds()

        self.trade_csv.log(
            timestamp=datetime.now(timezone.utc).isoformat(),
            action="CLOSE",
            pair=pair_key,
            direction=pos["direction"],
            z_score=round(self._get_current_z(pair_key), 4),
            beta=round(pos["entry_beta"], 6),
            sym_a=sym_a, sym_b=sym_b,
            price_a=round(fill_price_a, 6), price_b=round(fill_price_b, 6),
            qty_a=round(pos["size_a"], 6), qty_b=round(pos["size_b"], 6),
            notional_usd=round(pos["notional"], 2),
            fee_estimate=round(fee_close, 4),
            slippage_bps_a=round(slip_a_bps, 2),
            slippage_bps_b=round(slip_b_bps, 2),
            pnl_usd=round(final_pnl, 4),
            equity_after=round(self.state.portfolio.current_equity, 2),
            drawdown=round(self.state.portfolio.drawdown(), 4),
            open_positions_count=len(self.state.open_positions) - 1,
            trigger_reason=reason,
        )

        for entry in self.state.active_pairs:
            if entry["key"] == pair_key:
                entry["tracker"].position = 0
                entry["tracker"].entry_z = None
                entry["position"] = 0

        del self.state.open_positions[pair_key]
        self.log.info(f"  平仓 {pair_key} pnl=${final_pnl:.2f} fees=${total_fee:.2f} reason={reason}")

        if self.telegram:
            try:
                emoji = "🟢" if final_pnl > 0 else "🔴"
                direction_text = "做多 spread" if pos["direction"] == +1 else "做空 spread"
                msg = (
                    f"{emoji} 平仓\n"
                    f"配对: {sym_a.split('/')[0]} / {sym_b.split('/')[0]}\n"
                    f"原方向: {direction_text}\n"
                    f"原因: {reason}\n"
                    f"持仓: {hold_seconds/60:.0f} 分钟\n"
                    f"入场价: A=${pos['entry_price_a']:.4f} B=${pos['entry_price_b']:.4f}\n"
                    f"出场价: A=${fill_price_a:.4f} B=${fill_price_b:.4f}\n"
                    f"毛利: ${gross_pnl:+.2f}\n"
                    f"手续费: ${total_fee:.2f}\n"
                    f"净 PnL: ${final_pnl:+.2f}\n"
                    f"滑点: {slip_a_bps:.1f}/{slip_b_bps:.1f} bps\n"
                    f"账户: ${self.state.portfolio.current_equity:.2f} "
                    f"(DD {self.state.portfolio.drawdown()*100:.2f}%)"
                )
                self.telegram.send(msg, severity="info")
            except Exception as e:
                self.log.warning(f"  Telegram 平仓推送失败: {e}")

    def _get_current_z(self, pair_key: str) -> float:
        for entry in self.state.active_pairs:
            if entry["key"] == pair_key:
                z = entry["tracker"].last_z
                return z if z is not None else 0.0
        return 0.0

    def _place_order(self, symbol: str, side: str, qty: float, ref_price: float,
                     reduce_only=False):
        try:
            qty = float(self.exchange.amount_to_precision(symbol, qty))
        except Exception:
            pass
        if qty <= 0:
            self.log.warning(f"  qty={qty} <= 0, 跳过 {symbol} {side}")
            return None

        try:
            if self.cfg.use_market_orders:
                return self.exchange.create_order(
                    symbol, "market", side, qty,
                    params={"reduceOnly": reduce_only}
                )
            else:
                offset = self.cfg.limit_offset_bps / 10000
                limit_price = ref_price * (1 + offset) if side == "buy" else ref_price * (1 - offset)
                limit_price = float(self.exchange.price_to_precision(symbol, limit_price))
                return self.exchange.create_order(
                    symbol, "limit", side, qty, limit_price,
                    params={"reduceOnly": reduce_only, "timeInForce": "IOC"}
                )
        except Exception as e:
            self.log.error(f"  下单失败 {symbol} {side} qty={qty}: {e}")
            return None

    def run(self):
        self.log.info("Bot 启动")
        if self.telegram:
            try:
                self.telegram.send(
                    f"🚀 Bot 启动\n"
                    f"模式: {'paper' if self.cfg.paper else 'LIVE'}\n"
                    f"账户: ${self.state.portfolio.current_equity:.2f}\n"
                    f"持仓: {len(self.state.open_positions)} 对\n"
                    f"币种池: {len(self.cfg.universe)} 个",
                    severity="info"
                )
            except Exception:
                pass

        self.refresh_pairs()

        last_tick = 0
        while not self._stop:
            now = datetime.now(timezone.utc)
            now_ts = now.timestamp()

            if (self.state.last_refresh is None or
                (now - self.state.last_refresh) >= timedelta(hours=self.cfg.refresh_interval_hours)):
                self.refresh_pairs()

            if now_ts - last_tick >= self.cfg.tick_interval_seconds:
                try:
                    self.tick()
                except Exception as e:
                    self.log.exception(f"tick 异常: {e}")
                last_tick = now_ts

            if (self.state.last_heartbeat is None or
                (now - self.state.last_heartbeat) >= timedelta(minutes=15)):
                try:
                    bal = self._fetch_balance()
                    if bal > 0:
                        self.state.portfolio.update_equity(bal, now)
                    self.store.save(self.state)
                    self.state.last_heartbeat = now
                    self.log.info(f"  💓 equity=${self.state.portfolio.current_equity:.2f}, "
                                  f"DD={self.state.portfolio.drawdown()*100:.2f}%, "
                                  f"open={len(self.state.open_positions)}")
                except Exception as e:
                    self.log.error(f"心跳失败: {e}")

            time.sleep(5)

        self.store.save(self.state)
        self.log.info("Bot 已停止, 状态已保存")
        if self.telegram:
            try:
                self.telegram.send("⏸️ Bot 已停止", severity="info")
            except Exception:
                pass


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["paper", "live"], default="paper")
    parser.add_argument("--state", default="./state/bot_state.pkl")
    parser.add_argument("--log", default="./logs/bot.log")
    parser.add_argument("--csv", default="./logs/trades.csv")
    args = parser.parse_args()

    Path(args.state).parent.mkdir(parents=True, exist_ok=True)
    Path(args.log).parent.mkdir(parents=True, exist_ok=True)

    cfg = BotConfig(
        paper=(args.mode == "paper"),
        state_file=args.state, log_file=args.log, trade_csv=args.csv,
    )
    bot = PairsTradingBot(cfg)
    bot.run()
