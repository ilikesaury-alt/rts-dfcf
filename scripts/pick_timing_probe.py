"""今日优选「买入时点」探针：到底哪个时点买才有用（只读）。

用户 2026-12-08：先查清「哪个时点买才有用」，再决定留哪些代码。
对每天在多个目标时点（10:00~14:57）取该时点最近一轮的今日优选候选，
按生产同款规则 pick，算：
  · 当日收益 = 当日收盘 / 买入价 − 1（买入→收盘）
  · 次日收益 = 次日收盘 / 当日收盘 − 1（收盘→次日，对应"次日卖"）
  · 总收益   = 次日收盘 / 买入价 − 1

⚠ 买入价 = 该轮候选 price（粘性票是最后一次在榜快照价，与终端展示一致）。
⚠ 历史是回放（今天规则套历史信号），"选哪几只"非当时真实建议，但价格为真实数据。

用法：python scripts/pick_timing_probe.py
"""
from __future__ import annotations

import statistics
import sys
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
from scripts.cs_pick_replay import build_rounds, load_close, pick  # noqa: E402

# 目标买入时点（HHMMSS）
TIMES = [
    ("10:00", 100000), ("10:30", 103000), ("11:00", 110000), ("11:30", 113000),
    ("13:00", 130000), ("13:30", 133000), ("14:00", 140000), ("14:30", 143000),
    ("14:57", 145700),
]


def next_day(day: str, all_days: list[str]) -> str | None:
    if day in all_days:
        i = all_days.index(day)
        return all_days[i + 1] if i + 1 < len(all_days) else None
    return None


def main() -> int:
    conn = get_conn()
    try:
        rounds = build_rounds(conn)
        close = load_close(conn)
    finally:
        conn.close()
    all_days = sorted({d for d, _ in close})

    # 按天分组各轮
    by_day: dict[str, list[tuple[int, list[dict]]]] = {}
    for day, seq, cand in rounds:
        by_day.setdefault(day, []).append((seq, cand))
    days = sorted(by_day)

    print("=" * 92)
    print("今日优选 · 买入时点探针（同一批规则，在不同时点买入 → 当日/次日真实收益）")
    print("=" * 92)
    print("⚠ 历史=回放（今天规则套历史信号），价格真实；买入价=该轮候选快照价（与终端展示一致）")
    print(f"{'时点':<8}{'样本':>6}{'当日均':>10}{'当回落':>9}{'次日均':>10}{'总均':>10}{'逐日正':>9}")
    print("-" * 92)

    for label, t in TIMES:
        intraday: list[float] = []
        nextday: list[float] = []
        total: list[float] = []
        day_mean: dict[str, list[float]] = {}
        for day in days:
            eligible = [(s, c) for s, c in by_day[day] if s <= t]
            if not eligible:
                continue
            seq, cand = max(eligible, key=lambda x: x[0])
            picks = pick(cand, CS_PICK_MIN_SEEN, CS_PICK_MAX_PCT, CS_PICK_MAX_N,
                         min_net=CS_PICK_MIN_MAIN_NET)
            nd = next_day(day, all_days)
            for p in picks:
                buy = p["price"]
                cp = close.get((day, p["symbol"]))
                if not cp:
                    continue
                intr = (cp / buy - 1) * 100
                intraday.append(intr)
                day_mean.setdefault(day, []).append(intr)
                if nd:
                    ndc = close.get((nd, p["symbol"]))
                    if ndc:
                        nextday.append((ndc / cp - 1) * 100)
                        total.append((ndc / buy - 1) * 100)
        if not intraday:
            print(f"{label:<8}{'—':>6}")
            continue
        pos = sum(1 for d, v in day_mean.items() if statistics.mean(v) > 0)
        nd_s = f"{statistics.mean(nextday):>+9.2f}%" if nextday else "      —"
        tot_s = f"{statistics.mean(total):>+9.2f}%" if total else "      —"
        print(f"{label:<8}{len(intraday):>6}{statistics.mean(intraday):>+9.2f}%"
              f"{sum(1 for x in intraday if x < 0) / len(intraday):>8.1%}"
              f"{nd_s}{tot_s}{pos:>4}/{len(day_mean)}")
    print("-" * 92)
    print("结论口径：当日均越正越好；次日均 = 收盘→次日（用户次日卖）；逐日正 = 正收益天数占比。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
