"""
策略分析工具
=============
读取 trades.csv,生成业绩报告 + 优化建议。

用法:
    python3 analyze_trades.py
    python3 analyze_trades.py --csv ./logs/trades.csv
    python3 analyze_trades.py --report report.md
"""

import argparse
import pandas as pd
import numpy as np
from pathlib import Path
from datetime import datetime


def load_trades(csv_path):
    df = pd.read_csv(csv_path)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df["pnl_usd"] = pd.to_numeric(df["pnl_usd"], errors="coerce")
    return df


def overall_stats(df):
    closes = df[df["action"] == "CLOSE"].copy()
    if closes.empty:
        return {"n_trades": 0, "msg": "尚无平仓交易"}

    closes["pnl_usd"] = closes["pnl_usd"].fillna(0)
    n = len(closes)
    wins = closes[closes["pnl_usd"] > 0]
    losses = closes[closes["pnl_usd"] < 0]
    total_pnl = closes["pnl_usd"].sum()
    win_rate = len(wins) / n if n > 0 else 0
    avg_win = wins["pnl_usd"].mean() if len(wins) > 0 else 0
    avg_loss = losses["pnl_usd"].mean() if len(losses) > 0 else 0
    expectancy = total_pnl / n if n > 0 else 0
    profit_factor = (wins["pnl_usd"].sum() / abs(losses["pnl_usd"].sum())
                     if len(losses) > 0 and abs(losses["pnl_usd"].sum()) > 0 else float("inf"))

    avg_fee = closes["fee_estimate"].mean()
    total_fees = df["fee_estimate"].sum()  # 开仓+平仓
    avg_slip = closes[["slippage_bps_a", "slippage_bps_b"]].mean().mean()

    return {
        "n_trades": n,
        "total_pnl": total_pnl,
        "win_rate": win_rate * 100,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy": expectancy,
        "profit_factor": profit_factor,
        "total_fees": total_fees,
        "avg_slippage_bps": avg_slip,
    }


def by_pair(df):
    closes = df[df["action"] == "CLOSE"].copy()
    if closes.empty:
        return pd.DataFrame()
    closes["pnl_usd"] = closes["pnl_usd"].fillna(0)
    return closes.groupby("pair").agg(
        n_trades=("pnl_usd", "count"),
        total_pnl=("pnl_usd", "sum"),
        avg_pnl=("pnl_usd", "mean"),
        win_rate=("pnl_usd", lambda x: (x > 0).mean() * 100),
    ).sort_values("total_pnl", ascending=False)


def by_reason(df):
    closes = df[df["action"] == "CLOSE"].copy()
    if closes.empty:
        return pd.DataFrame()
    closes["pnl_usd"] = closes["pnl_usd"].fillna(0)
    return closes.groupby("trigger_reason").agg(
        n=("pnl_usd", "count"),
        total_pnl=("pnl_usd", "sum"),
        avg_pnl=("pnl_usd", "mean"),
        win_rate=("pnl_usd", lambda x: (x > 0).mean() * 100),
    )


def hold_time_analysis(df):
    """分析持仓时间和 PnL 关系"""
    opens = df[df["action"] == "OPEN"].set_index("pair")
    closes = df[df["action"] == "CLOSE"].set_index("pair")
    rows = []
    for pair in closes.index.unique():
        pair_opens = opens.loc[pair] if pair in opens.index else None
        pair_closes = closes.loc[pair] if pair in closes.index else None
        if pair_opens is None or pair_closes is None:
            continue
        # 简化版: 配对每对 OPEN 后下一笔 CLOSE 配对
        if isinstance(pair_opens, pd.Series):
            pair_opens = pair_opens.to_frame().T
        if isinstance(pair_closes, pd.Series):
            pair_closes = pair_closes.to_frame().T
        for i in range(min(len(pair_opens), len(pair_closes))):
            o = pair_opens.iloc[i]
            c = pair_closes.iloc[i]
            duration = (pd.to_datetime(c["timestamp"]) - pd.to_datetime(o["timestamp"])).total_seconds() / 60
            rows.append({"pair": pair, "duration_min": duration, "pnl": c["pnl_usd"]})
    if not rows:
        return None
    return pd.DataFrame(rows)


def z_distribution(df):
    """分析入场 z-score 分布"""
    opens = df[df["action"] == "OPEN"].copy()
    if opens.empty:
        return None
    return {
        "z_mean": opens["z_score"].abs().mean(),
        "z_max": opens["z_score"].abs().max(),
        "z_min": opens["z_score"].abs().min(),
        "n_opens": len(opens),
    }


def generate_report(csv_path, report_path=None):
    df = load_trades(csv_path)
    if df.empty:
        msg = f"CSV 文件 {csv_path} 为空"
        print(msg)
        return msg

    stats = overall_stats(df)
    pair_stats = by_pair(df)
    reason_stats = by_reason(df)
    hold_stats = hold_time_analysis(df)
    z_stats = z_distribution(df)

    # 拼报告
    report = []
    report.append(f"# 策略业绩报告")
    report.append(f"\n*生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}*\n")
    report.append(f"## 总体业绩\n")

    if stats.get("n_trades", 0) == 0:
        report.append(stats.get("msg", "无数据"))
    else:
        report.append(f"- 总交易次数: **{stats['n_trades']}**")
        report.append(f"- 累计 PnL: **${stats['total_pnl']:+.2f}**")
        report.append(f"- 胜率: **{stats['win_rate']:.1f}%**")
        report.append(f"- 平均盈利: ${stats['avg_win']:.2f}")
        report.append(f"- 平均亏损: ${stats['avg_loss']:.2f}")
        report.append(f"- 单笔期望值: ${stats['expectancy']:.2f}")
        report.append(f"- Profit Factor: {stats['profit_factor']:.2f}")
        report.append(f"- 累计手续费: ${stats['total_fees']:.2f}")
        report.append(f"- 平均滑点: {stats['avg_slippage_bps']:.1f} bps")
        report.append("")

    if not pair_stats.empty:
        report.append("## 按配对统计\n")
        report.append("```")
        report.append(pair_stats.to_string())
        report.append("```\n")

    if not reason_stats.empty:
        report.append("## 按平仓原因统计\n")
        report.append("```")
        report.append(reason_stats.to_string())
        report.append("```\n")

    if hold_stats is not None and not hold_stats.empty:
        report.append("## 持仓时长分析\n")
        report.append(f"- 平均持仓: {hold_stats['duration_min'].mean():.1f} 分钟")
        report.append(f"- 最长持仓: {hold_stats['duration_min'].max():.1f} 分钟")
        report.append(f"- 最短持仓: {hold_stats['duration_min'].min():.1f} 分钟")
        # 持仓时间桶 PnL
        hold_stats["bucket"] = pd.cut(
            hold_stats["duration_min"],
            bins=[0, 5, 30, 120, 480, 99999],
            labels=["0-5m", "5-30m", "30m-2h", "2h-8h", ">8h"]
        )
        bucket_pnl = hold_stats.groupby("bucket", observed=True)["pnl"].agg(["count", "mean", "sum"])
        report.append("\n按持仓时长分桶:\n")
        report.append("```")
        report.append(bucket_pnl.to_string())
        report.append("```\n")

    if z_stats:
        report.append("## 信号 z-score 分布\n")
        report.append(f"- 平均 |z|: {z_stats['z_mean']:.2f}")
        report.append(f"- 最大 |z|: {z_stats['z_max']:.2f}")
        report.append(f"- 最小 |z|: {z_stats['z_min']:.2f}")
        report.append("")

    # 优化建议
    report.append("## 🎯 优化建议\n")
    suggestions = []

    if stats.get("n_trades", 0) > 0:
        if stats["win_rate"] < 40:
            suggestions.append("- **胜率偏低 (<40%)**:考虑提高 z_entry 阈值(更严格的入场),或缩短持仓时间")
        if stats["profit_factor"] != float("inf") and stats["profit_factor"] < 1.0:
            suggestions.append("- **Profit Factor < 1**:策略整体亏损,需要调整。检查是否手续费过高,或者 z_exit 设置不合理")
        if stats["avg_slippage_bps"] > 10:
            suggestions.append("- **滑点偏大 (>10 bps)**:考虑减少 universe 中的低流动性币种,或减小 pair_size_usd")
        if stats["total_fees"] > abs(stats["total_pnl"]) and stats["total_pnl"] > 0:
            suggestions.append("- **手续费占比过高**:策略 alpha 大部分被吃掉了,考虑改用 maker 单(postOnly)或者降低交易频率")

    if not pair_stats.empty:
        worst = pair_stats.tail(2)
        if (worst["total_pnl"] < 0).any():
            suggestions.append(f"- **以下配对持续亏损**,考虑从 universe 中移除其中的币种:")
            for idx in worst.index:
                if pair_stats.loc[idx, "total_pnl"] < 0:
                    suggestions.append(f"   - `{idx}` (PnL ${pair_stats.loc[idx, 'total_pnl']:+.2f}, "
                                       f"胜率 {pair_stats.loc[idx, 'win_rate']:.0f}%)")

    if hold_stats is not None and not hold_stats.empty:
        avg_dur = hold_stats["duration_min"].mean()
        if avg_dur < 5:
            suggestions.append("- **持仓时间过短 (<5分钟)**:可能是 z_exit 阈值太宽松,把 z_exit 从 0.5 调到 0.3 试试")
        elif avg_dur > 480:
            suggestions.append("- **持仓时间过长 (>8小时)**:考虑加最大持仓时长限制,或降低 z_stop")

    if not suggestions:
        suggestions.append("- 数据还少,继续累积。建议至少 20-30 笔交易后再分析")

    for s in suggestions:
        report.append(s)
    report.append("")

    text = "\n".join(report)
    print(text)
    if report_path:
        Path(report_path).write_text(text, encoding="utf-8")
        print(f"\n报告已保存: {report_path}")
    return text


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", default="./logs/trades.csv")
    parser.add_argument("--report", default=None, help="保存到 markdown 文件")
    args = parser.parse_args()
    generate_report(args.csv, args.report)
