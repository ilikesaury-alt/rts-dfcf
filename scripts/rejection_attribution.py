#!/usr/bin/env python3
"""榜外异动「拒绝原因 × 次日表现」归因表（只读，不写库、不改任何规则）。

为什么要有这个脚本
------------------
B 段的**拒绝原因**（`offboard_rejections.reason_code`）一直只被当作展示层的过滤标签，
从没有人系统看过「被哪条规则挡掉的票，后来到底涨了没有」。这导致两种坏结果：
① 门槛可能挡掉了好票（漏）；② 门槛可能放掉了坏票（错）。
本脚本把这条回路补上：按 `reason_code` 聚合，给出每条规则的**次日表现分布**。

⚠ 本脚本**不产出结论**，只报数（与 `scripts/offboard_nextday.py` 同一纪律）
----------------------------------------------------------------------
报告里没有「该收紧/该放宽/建议阈值」任何字样。理由同 `offboard_nextday.py`：
B 段的阈值归属 `scanner/config_hot_watch.py`，B 段不在任何自动化验证门的可见范围内
（旧 `rule_validate` 已归档 `legacy/`，其可见性硬校验会把 `offboard_watch` 拦在退出码 3），
一旦这里给出建议，它就成为项目的第二个结论源。

口径（务必与回填写入侧一致）
--------------------------
  · 只用 `first_*` 冻结列（`first_percent` 等）—— `offboard_rejections` 的其余列是
    最新一轮覆盖、与 `offboard_launch_log` 冻结列**不同锚**，跨表 join 会拼出两个时刻；
  · 收益 = **信号日收盘 → 次一交易日收盘**（与 `offboard_watch.backfill_next_day`
    的 `next_day_pct` 同口径），K 线取 `daily_kline` 的 `finalized=1` 行；
  · 样本 <30 的原因码不列（1 只票读不成结论）；
  · `reason_code is null` 的行（尚未结构化）不参与。

用法
----
    python scripts/rejection_attribution.py
    python scripts/rejection_attribution.py --json
    python scripts/rejection_attribution.py --min-n 50
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import DB_PATH, NEXTDAY_HIT_THRESHOLD  # noqa: E402

DEFAULT_MIN_N = 30

#: `reason_code` → 人话标签（展示用；未知码原样透出，不猜语义）。
REASON_LABELS: dict[str, str] = {
    "not_rising": "未上涨",
    "vol_ratio_low": "量比不足",
    "fund_outflow": "资金流出",
    "pct_too_high": "涨幅过高",
    "market_cap_too_big": "市值过大",
    "flow_sum_negative": "N日累计净流出",
    "st": "ST股",
    "price_too_high": "价格过高",
    "accum_5d_out": "5日累计过热",
    "ma_bearish": "均线空头",
    "main_pct_low": "主力占比低",
    "amount_low": "成交额不足",
    "float_cap_low": "流通市值过小",
    "bear_divergence": "顶背离",
    "no_quote": "无行情",
}

_SQL = """
WITH nxt AS (
    SELECT symbol, date,
           LEAD(date) OVER (PARTITION BY symbol ORDER BY date) AS nd
    FROM (SELECT DISTINCT symbol, date FROM daily_kline WHERE finalized = 1)
),
bars AS (
    SELECT symbol, date, close FROM daily_kline WHERE finalized = 1
)
SELECT r.reason_code,
       (nc.close / b.close - 1) * 100 AS nd_pct
FROM offboard_rejections r
JOIN nxt   ON nxt.symbol = r.symbol AND nxt.date = r.date
JOIN bars b ON b.symbol  = r.symbol AND b.date  = r.date
JOIN bars nc ON nc.symbol = r.symbol AND nc.date = nxt.nd
WHERE r.reason_code IS NOT NULL
"""


def load_rows(conn: sqlite3.Connection) -> list[tuple[str, float]]:
    rows = conn.execute(_SQL).fetchall()
    return [(str(rc), float(p)) for rc, p in rows if p is not None]


def aggregate(rows: list[tuple[str, float]], min_n: int) -> list[dict[str, Any]]:
    by: dict[str, list[float]] = defaultdict(list)
    for code, pct in rows:
        by[code].append(pct)
    out: list[dict[str, Any]] = []
    for code, vals in by.items():
        if len(vals) < min_n:
            continue
        out.append(
            {
                "reason_code": code,
                "label": REASON_LABELS.get(code, code),
                "n": len(vals),
                "nd_mean": statistics.fmean(vals),
                "nd_median": statistics.median(vals),
                "hit_rate": sum(1 for v in vals if v >= NEXTDAY_HIT_THRESHOLD) / len(vals),
                "win_rate": sum(1 for v in vals if v > 0) / len(vals),
                "down_rate": sum(1 for v in vals if v < 0) / len(vals),
            }
        )
    out.sort(key=lambda r: r["n"], reverse=True)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--min-n", type=int, default=DEFAULT_MIN_N)
    ap.add_argument("--json", action="store_true", help="结构化输出")
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        rows = load_rows(conn)
    finally:
        conn.close()
    agg = aggregate(rows, args.min_n)

    if args.json:
        print(json.dumps({"total_rows": len(rows), "buckets": agg}, ensure_ascii=False, indent=2))
        return 0

    print("=" * 78)
    print("榜外异动 · 拒绝原因归因（被哪条规则挡掉的票，次日真实表现）")
    print("=" * 78)
    print(f"口径：信号日收盘 → 次一交易日收盘；样本 <{args.min_n} 的原因码不列。")
    print(f"命中口径：次日 ≥ {NEXTDAY_HIT_THRESHOLD:g}%。")
    print("-" * 78)

    # 中文字符占 2 个终端列 ⇒ 按显示宽度补齐，不按字符数。
    def w(s: str) -> int:
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)

    def pad(s: str, width: int) -> str:
        return s + " " * max(0, width - w(s))

    print(pad("原因码", 22) + pad("含义", 16) + f"{'n':>6}{'次日均':>10}{'中位':>9}{'命中':>9}{'胜率':>9}")
    for r in agg:
        print(
            pad(r["reason_code"], 22)
            + pad(r["label"], 16)
            + f"{r['n']:>6}{r['nd_mean']:>+9.2f}%{r['nd_median']:>+8.2f}%"
            f"{r['hit_rate']:>8.1%}{r['win_rate']:>8.1%}"
        )
    print("-" * 78)
    print(f"可算行数 {len(rows)}；列出 {len(agg)} 个原因码。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
