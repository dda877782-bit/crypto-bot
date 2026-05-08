"""
监控与告警
============

[T5.17] PrometheusExporter
   把 bot 的关键指标暴露给 Prometheus, 用 Grafana 看板可视化。
   开 8000 端口 HTTP, /metrics 路径返回标准格式。

[T5.18] TelegramAlerts
   关键事件推送到 Telegram (熔断、API 错误、大额 PnL)。
   只用 requests, 不依赖 telegram-bot 库。

监控的关键指标:
  - equity, drawdown, daily_pnl
  - open_positions, signal_count
  - api_latency, ws_disconnects
  - last_refresh_ago, last_tick_ago
  - per_pair: z_score, position, beta
"""

from __future__ import annotations
import time
import threading
import logging
from dataclasses import dataclass, field
from typing import Dict, Optional
from http.server import HTTPServer, BaseHTTPRequestHandler

# requests 是 stdlib 不带的, 但极常用
try:
    import requests
except ImportError:
    requests = None


# ============================================================
# [T5.17] Prometheus Metrics
# ============================================================
@dataclass
class MetricsState:
    """所有指标的中心存储, 线程安全"""
    equity: float = 0.0
    starting_equity: float = 0.0
    drawdown: float = 0.0
    daily_pnl: float = 0.0

    open_positions: int = 0
    signals_total: int = 0          # 累计信号数
    fills_total: int = 0
    fills_failed: int = 0

    api_latency_ms: float = 0.0     # 最近一次 API 延迟
    ws_reconnects: int = 0
    last_tick_ago_seconds: float = 0.0
    last_refresh_ago_seconds: float = 0.0

    per_pair_z: Dict[str, float] = field(default_factory=dict)
    per_pair_position: Dict[str, int] = field(default_factory=dict)
    per_pair_beta: Dict[str, float] = field(default_factory=dict)

    halted: int = 0  # 0/1
    cooldown: int = 0


class _MetricsRequestHandler(BaseHTTPRequestHandler):
    """HTTP /metrics endpoint"""

    state_ref: Optional[MetricsState] = None  # 类属性, 由 exporter 设置

    def do_GET(self):
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return

        s = self.state_ref
        if s is None:
            self.send_response(503)
            self.end_headers()
            return

        lines = []
        # Counter / Gauge metrics in Prometheus format
        def gauge(name, value, help_=""):
            if help_:
                lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} gauge")
            lines.append(f"{name} {value}")

        gauge("bot_equity_usd", s.equity, "Current account equity in USD")
        gauge("bot_starting_equity_usd", s.starting_equity)
        gauge("bot_drawdown_pct", s.drawdown * 100)
        gauge("bot_daily_pnl_usd", s.daily_pnl)
        gauge("bot_open_positions", s.open_positions)
        gauge("bot_signals_total", s.signals_total)
        gauge("bot_fills_total", s.fills_total)
        gauge("bot_fills_failed", s.fills_failed)
        gauge("bot_api_latency_ms", s.api_latency_ms)
        gauge("bot_ws_reconnects", s.ws_reconnects)
        gauge("bot_last_tick_ago_seconds", s.last_tick_ago_seconds)
        gauge("bot_last_refresh_ago_seconds", s.last_refresh_ago_seconds)
        gauge("bot_halted", s.halted)
        gauge("bot_cooldown", s.cooldown)

        # 标签化的 per-pair 指标
        lines.append("# TYPE bot_pair_zscore gauge")
        for pair, z in s.per_pair_z.items():
            lines.append(f'bot_pair_zscore{{pair="{pair}"}} {z}')

        lines.append("# TYPE bot_pair_position gauge")
        for pair, pos in s.per_pair_position.items():
            lines.append(f'bot_pair_position{{pair="{pair}"}} {pos}')

        lines.append("# TYPE bot_pair_beta gauge")
        for pair, beta in s.per_pair_beta.items():
            lines.append(f'bot_pair_beta{{pair="{pair}"}} {beta}')

        body = "\n".join(lines).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # 静默


class PrometheusExporter:
    """
    后台 HTTP 服务器, 暴露 /metrics 端点。

    用法:
        exporter = PrometheusExporter(port=8000)
        exporter.start()
        # 在 bot 主循环里:
        exporter.state.equity = 10000
        exporter.state.open_positions = 3
        ...
    """

    def __init__(self, port=8000):
        self.port = port
        self.state = MetricsState()
        _MetricsRequestHandler.state_ref = self.state
        self.server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self):
        self.server = HTTPServer(("0.0.0.0", self.port), _MetricsRequestHandler)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        print(f"[Prometheus] 监听 :{self.port}/metrics")

    def stop(self):
        if self.server:
            self.server.shutdown()
        if self._thread:
            self._thread.join(timeout=5)


# ============================================================
# [T5.18] Telegram Alerts
# ============================================================
class TelegramAlerts:
    """
    极简 Telegram 推送, 不依赖 telegram-bot 库。

    设置:
      1. 用 @BotFather 创建 bot, 拿 token
      2. 拉群, 把 bot 加进去
      3. 给 bot 发任意消息, 然后访问
         https://api.telegram.org/bot<TOKEN>/getUpdates 拿 chat_id
    """

    def __init__(self, bot_token: str, chat_id: str, rate_limit_seconds=5):
        if requests is None:
            raise RuntimeError("需要 pip install requests")
        self.token = bot_token
        self.chat_id = chat_id
        self.rate_limit = rate_limit_seconds
        self._last_sent: Dict[str, float] = {}  # 按 dedup_key 去重

    def send(self, text: str, dedup_key: Optional[str] = None,
             severity: str = "info"):
        """
        severity: 'info' | 'warning' | 'critical'
        dedup_key: 短时间内重复的同 key 只发第一条
        """
        if dedup_key:
            now = time.time()
            last = self._last_sent.get(dedup_key, 0)
            if now - last < self.rate_limit:
                return
            self._last_sent[dedup_key] = now

        emoji = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}[severity]
        full = f"{emoji} [{severity.upper()}] {text}"

        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            r = requests.post(url, json={
                "chat_id": self.chat_id, "text": full,
                "parse_mode": "Markdown",
            }, timeout=5)
            return r.status_code == 200
        except Exception as e:
            print(f"[Telegram] 推送失败: {e}")
            return False

    def alert_drawdown(self, current_dd: float, limit: float):
        self.send(
            f"账户回撤 {current_dd*100:.1f}%, 接近熔断线 {limit*100:.0f}%",
            dedup_key="drawdown", severity="warning",
        )

    def alert_halted(self, reason: str):
        self.send(
            f"Bot 已熔断停止: {reason}",
            dedup_key="halted", severity="critical",
        )

    def alert_api_error(self, error: str, count_in_window: int):
        if count_in_window >= 5:
            self.send(
                f"API 错误连续 {count_in_window} 次: `{error}`",
                dedup_key="api_error", severity="critical",
            )

    def alert_large_pnl(self, pair: str, pnl_usd: float):
        sign = "🟢" if pnl_usd > 0 else "🔴"
        self.send(
            f"{sign} 大额 PnL: `{pair}` ${pnl_usd:+.2f}",
            severity="info",
        )

    def daily_summary(self, equity: float, daily_pnl: float, n_trades: int,
                      win_rate: float):
        self.send(
            f"📊 日报\n"
            f"  净值: ${equity:,.2f}\n"
            f"  当日 PnL: ${daily_pnl:+,.2f}\n"
            f"  交易笔数: {n_trades}\n"
            f"  胜率: {win_rate*100:.0f}%",
            severity="info",
        )


# ============================================================
# 集成示例: 把监控接到 PairsTradingBot
# ============================================================
class MonitoredBot:
    """演示如何把监控注入主 bot"""

    def __init__(self, bot, telegram_token=None, telegram_chat=None,
                 prom_port=8000):
        self.bot = bot
        self.exporter = PrometheusExporter(port=prom_port)
        self.exporter.start()

        self.telegram = None
        if telegram_token and telegram_chat:
            self.telegram = TelegramAlerts(telegram_token, telegram_chat)

        # 注入监控钩子: 每次 heartbeat 把状态推到 metrics
        self._wrap_heartbeat()

    def _wrap_heartbeat(self):
        original = self.bot._original_heartbeat = getattr(self.bot, "heartbeat",
                                                          lambda: None)

        def wrapped():
            original()
            self._sync_metrics()

        self.bot.heartbeat = wrapped

    def _sync_metrics(self):
        s = self.exporter.state
        b = self.bot
        s.equity = b.state.portfolio.current_equity
        s.starting_equity = b.state.portfolio.starting_equity
        s.drawdown = b.state.portfolio.drawdown()
        s.open_positions = len(b.state.open_positions)
        s.halted = int(b.state.portfolio.halted)

        for entry in b.state.active_pairs:
            t = entry["tracker"]
            key = t.key()
            if t.last_z is not None:
                s.per_pair_z[key] = t.last_z
            if t.last_beta is not None:
                s.per_pair_beta[key] = t.last_beta
            s.per_pair_position[key] = t.position

        # 触发 telegram 告警
        if self.telegram:
            if s.drawdown < -0.05:
                self.telegram.alert_drawdown(s.drawdown, 0.10)
            if s.halted:
                self.telegram.alert_halted("熔断已触发")


# ============================================================
# 测试
# ============================================================
if __name__ == "__main__":
    import urllib.request

    print("启动 Prometheus exporter on :8765")
    exporter = PrometheusExporter(port=8765)
    exporter.start()

    # 推一些假数据
    exporter.state.equity = 12345.67
    exporter.state.drawdown = -0.045
    exporter.state.open_positions = 3
    exporter.state.per_pair_z = {"BTC|ETH": 2.31, "SOL|AVAX": -1.85}
    exporter.state.per_pair_position = {"BTC|ETH": 1, "SOL|AVAX": 0}

    time.sleep(0.5)

    # 拉一次自检
    try:
        with urllib.request.urlopen("http://localhost:8765/metrics", timeout=2) as r:
            body = r.read().decode("utf-8")
        print("\n--- /metrics 返回 (前 20 行) ---")
        for line in body.split("\n")[:20]:
            print(line)
    except Exception as e:
        print(f"  请求失败: {e}")

    exporter.stop()

    print("\n--- Telegram alerts 测试 (无 token, 跳过实发) ---")
    print("  alert_drawdown(-0.07, 0.10): 会发 '⚠️ 账户回撤 7.0%...'")
    print("  alert_halted('每日亏损超限'): 会发 '🚨 Bot 已熔断...'")
    print("  daily_summary(...): 会发 '📊 日报...'")
