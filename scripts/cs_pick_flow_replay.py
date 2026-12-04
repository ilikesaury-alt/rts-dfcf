"""横截面「今日优选」资金流分档回放（只读临时分析，不进主链路）。

复用 `cs_pick_replay.build_rounds()` 的日内口径（此刻买入 → 当日收盘）：
  ① 稳档候选（在榜≥30 ∧ 涨幅<8%）按当日累计主力净额 main_net 分档，看收益/回落；
  ② 对比不同资金闸阈值（含生产口径 CS_PICK_MIN_MAIN_NET，缺值 fail-open）。

⚠ main_net 是**当日累计**值，天然随轮次增长 ⇒ 分档统计带轮次混杂，
   加闸对比才是决策依据（同一轮内换人）。只读库，不写任何表。
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import (  # noqa: E402
    CS_PICK_MAX_N,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
)
from scanner.db.schema import get_conn  # noqa: E402
from scripts.cs_pick_replay import build_rounds, pick  # noqa: E402

BANDS: tuple[tuple[str, float | None, float | None], ...] = (
    ("< -3000万", None, -3e7),
    ("-3000~-1000万", -3e7, -1e7),
    ("-1000~0", -1e7, 0.0),
    ("0~300万", 0.0, 3e6),
    ("300~1000万", 3e6, 1e7),
    ("> 1000万", 1e7, None),
)

GATES: tuple[tuple[str, float | None], ...] = (
    ("生产口径(>= -1000万)", CS_PICK_MIN_MAIN_NET),
    ("无资金闸(对照)", None),
    ("净流出剔(>= 0)", 0.0),
    ("展示层同阈(> 300万)", 3e6),
)


def band_of(v: float | None) -> str:
    if v is None:
        return "缺值"
    for name, lo, hi in BANDS:
        if (lo is None or v >= lo) and (hi is None or v < hi):
            return name
    return "缺值"


def mean_down(v: list[float]) -> tuple[float, float]:
    return (statistics.mean(v), sum(1 for x in v if x < 0) / len(v)) if v else (float("nan"), float("nan"))


def stat(v: list[float]) -> str:
    if not v:
        return "—"
    m, d = mean_down(v)
    p10 = statistics.quantiles(v, n=10)[0] if len(v) >= 10 else min(v)
    return f"n={len(v):<6} 剩余均 {m:+7.2f}% 中位 {statistics.median(v):+7.2f}% 回落 {d:6.1%} 10分位 {p10:+7.2f}%"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="今日优选·资金流分档回放（只读）")
    p.add_argument("--date", default=None, help="只看某天 YYYY-MM-DD")
    p.add_argument("--min-seen", type=int, default=CS_PICK_MIN_SEEN)
    p.add_argument("--max-pct", type=float, default=CS_PICK_MAX_PCT)
    p.add_argument("--top-n", type=int, default=CS_PICK_MAX_N)
    p.add_argument("--by-day", action="store_true", help="按日打印加闸效果（看是否单日主导）")
    args = p.parse_args(argv)

    conn = get_conn()
    try:
        rounds = build_rounds(conn, date=args.date)
    finally:
        conn.close()
    if not rounds:
        print("无可评估轮次")
        return 1
    days = sorted({d for d, _, _ in rounds})
    print(f"资金流分档回放：{len(rounds)} 轮 / {len(days)} 天 · "
          f"稳档在榜≥{args.min_seen} ∧ 涨幅<{args.max_pct:g}% · 日内买入口径\n")

    # ① 稳档候选按 main_net 分档（每轮每个候选都算，与 evaluate 同口径）
    by_band: dict[str, list[float]] = defaultdict(list)
    for _day, _seq, cand in rounds:
        for c in cand:
            if c["persist"] >= args.min_seen and c["percent"] < args.max_pct:
                by_band[band_of(c["main_net"])].append(c["ret"])
    print("【稳档候选按当日累计主力净额分档】")
    for name, _lo, _hi in (*BANDS, ("缺值", None, None)):
        print(f"  {name:16s} {stat(by_band.get(name, []))}")

    # ② 加资金闸后的优选效果（缺值 fail-open；同轮内换人）
    print("\n【给优选池加资金闸：同一轮内换人后的效果】")
    daily: dict[str, dict[str, list[float]]] = {day: defaultdict(list) for day in days}
    for label, threshold in GATES:
        vals: list[float] = []
        outflows = 0
        per_round: list[int] = []
        for day, _seq, cand in rounds:
            got = pick(cand, args.min_seen, args.max_pct, args.top_n, min_net=threshold)
            per_round.append(len(got))
            for c in got:
                vals.append(c["ret"])
                daily[day][label].append(c["ret"])
                outflows += c["main_net"] is not None and c["main_net"] < 0
        print(f"  {label:26s} {stat(vals)}  选中净流出 {outflows}/{len(vals)}  "
              f"每轮均 {statistics.mean(per_round):.2f} 只")

    if args.by_day:
        print("\n【逐日：生产口径 vs 净流出剔（剩余均 / 回落率）】")
        for day in days:
            base = daily[day][GATES[0][0]]
            gated = daily[day][GATES[2][0]]
            if not base or not gated:
                continue
            bm, bd = mean_down(base)
            gm, gd = mean_down(gated)
            print(f"  {day}  现状 {bm:+6.2f}% / {bd:5.1%} → 加闸 {gm:+6.2f}% / {gd:5.1%}  "
                  f"(n={len(base)}→{len(gated)})")

    print("\n注：分档统计含轮次混杂（main_net 当日累计），加闸对比才是决策依据。")
    print("    收盘价缺失时退回当日最后价 ⇒ 结果偏乐观。本脚本只给历史统计，不构成操作建议。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
