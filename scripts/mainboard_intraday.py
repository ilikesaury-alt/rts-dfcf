#!/usr/bin/env python3
"""主线 v1 池选 · **日内口径**实测（盘中买 → 当日收盘），只读，不写库。

为什么要有这个脚本
------------------
系统的「官方」目标函数是**次日 hit**（收盘→次日收盘，≥7%），但用户的真实操作是
「**盘中买 → 当日收盘**」。两套尺子会给出**相反**结论（见 `docs/EVIDENCE.md` §2）。
主线的日内口径此前**没有可复现脚本**（只有一次性临时测量），本脚本把它固化。

⚠ 为什么信号时刻买入价要反推
---------------------------
`recommendations` 表**没有 price 字段**（只有 `percent` = 信号时刻涨幅）。
信号时刻价格可反推：`信号价 = 前一日收盘 × (1 + percent/100)`。
前一日收盘取 `daily_kline` 的 `lag(close)`（`finalized=1` 行，97.5% 与库内
`percent` 字段自洽，见 §口径自检）。⇒ 买入价与收盘价**都是真实市场数据**，
不是模拟价。

口径
----
  · 样本 = `recommendations` 中 `excluded=0` 的行，按 (date, symbol, category)
    去重，**取当日首次出现**（最早一次被推 = 用户第一次看到它）；
  · 收益 = 当日收盘 / 信号时刻价 − 1；
  · 分母保护：前收盘 ≤ 0 或 percent 缺值的行**不参与**（不猜、不补）；
  · 类别分组 n < 30 不出结论。

⚠ 本脚本**不产出结论**，只报数（与 `scripts/offboard_nextday.py` 同一纪律）。
------------------------------------------------------------------------
它是**证据收集器**：给"策略是否值得存在"的判断提供数字，判断由人做。
报告里没有「好/坏」「该收紧/该放宽」「建议阈值」任何字样 —— 阈值归属
`scanner/config_scoring.py` / `scanner/config_hot_watch.py`，改动依据走那些文件
的 docstring，不该由一个统计脚本顺口给出。

用法
----
    python scripts/mainboard_intraday.py
    python scripts/mainboard_intraday.py --json
    python scripts/mainboard_intraday.py --min-n 30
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

from scanner.config import DB_PATH  # noqa: E402

DEFAULT_MIN_N = 30

_SQL = """
WITH bars AS (
    SELECT symbol, date, close,
           LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS pc
    FROM daily_kline WHERE finalized = 1
),
first_push AS (
    -- 同日同票同类别取**首次**被推（最早一次出现 = 用户第一次看到）
    SELECT date, symbol, category, time, percent,
           ROW_NUMBER() OVER (PARTITION BY date, symbol, category ORDER BY time) AS rn
    FROM recommendations WHERE excluded = 0
)
SELECT f.date, f.symbol, f.category, f.time, f.percent,
       b.close AS day_close, b.pc AS prev_close
FROM first_push f
JOIN bars b ON b.symbol = f.symbol AND b.date = f.date
WHERE f.rn = 1 AND b.pc IS NOT NULL AND b.pc > 0 AND f.percent IS NOT NULL
"""

#: 大盘基准（同区间，全创业板 open→close）—— 用 daily_kline 自算，不用外部指数。
_SQL_BENCH = """
WITH bars AS (
    SELECT symbol, date, open, close,
           LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS pc
    FROM daily_kline WHERE finalized = 1
)
SELECT b.date, AVG((b.close / b.open - 1) * 100) AS bench
FROM bars b
WHERE b.pc IS NOT NULL AND b.pc > 0 AND b.open > 0 AND b.close > 0
GROUP BY b.date
"""


def load_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(_SQL).fetchall()
    out: list[dict[str, Any]] = []
    for date, symbol, category, time, percent, day_close, pc in rows:
        sig = pc * (1 + percent / 100.0)
        if sig <= 0 or not day_close:
            continue
        out.append(
            {
                "date": date,
                "symbol": symbol,
                "category": category,
                "time": time,
                "percent": percent,
                "signal_price": sig,
                "day_close": day_close,
                "ret": (day_close / sig - 1) * 100,
            }
        )
    return out


def _stat(vals: list[float]) -> dict[str, Any]:
    return {
        "n": len(vals),
        "mean": statistics.fmean(vals),
        "median": statistics.median(vals),
        "win_rate": sum(1 for v in vals if v > 0) / len(vals),
        "down_rate": sum(1 for v in vals if v < 0) / len(vals),
    }


def aggregate(rows: list[dict[str, Any]], min_n: int) -> dict[str, Any]:
    overall = _stat([r["ret"] for r in rows])
    by_cat: dict[str, list[float]] = defaultdict(list)
    by_day: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_cat[r["category"]].append(r["ret"])
        by_day[r["date"]].append(r["ret"])
    cats = [{"category": c, **_stat(v)} for c, v in by_cat.items() if len(v) >= min_n]
    cats.sort(key=lambda d: d["n"], reverse=True)
    days = [{"date": d, **_stat(v)} for d, v in sorted(by_day.items())]
    return {"overall": overall, "categories": cats, "days": days}


def _bench(conn: sqlite3.Connection, days: set[str]) -> dict[str, float]:
    rows = conn.execute(_SQL_BENCH).fetchall()
    vals = [float(b) for d, b in rows if d in days]
    return {"mean": statistics.fmean(vals) if vals else 0.0, "n_days": len(vals)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--min-n", type=int, default=DEFAULT_MIN_N)
    ap.add_argument("--json", action="store_true", help="结构化输出")
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = load_rows(conn)
        agg = aggregate(rows, args.min_n)
        bench = _bench(conn, {r["date"] for r in rows})
    finally:
        conn.close()

    if args.json:
        print(json.dumps({"total_rows": len(rows), "bench": bench, **agg}, ensure_ascii=False, indent=2))
        return 0

    def w(s: str) -> int:
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)

    def pad(s: str, width: int) -> str:
        return s + " " * max(0, width - w(s))

    ov = agg["overall"]
    print("=" * 84)
    print("主线 v1 池选 · 日内口径实测（信号时刻买入 → 当日收盘）")
    print("=" * 84)
    print("⚠ 买入价由「前收盘 × (1+信号涨幅)」反推（recommendations 无 price 字段）；")
    print("  买入价与收盘价均为真实市场数据。历史 = 回放。")
    print(
        f"{'区间':<12}{ov['n']:>8} 行   收益：均 {ov['mean']:+.3f}%  "
        f"中位 {ov['median']:+.3f}%  胜率 {ov['win_rate']:.1%}"
    )
    print(f"{'大盘基准':<12}(同区间全创业板 open→close 均 {bench['mean']:+.3f}%，{bench['n_days']} 天)")
    print("-" * 84)
    print(pad("类别", 20) + f"{'n':>7}{'均':>10}{'中位':>10}{'胜率':>9}{'回落率':>9}")
    for c in agg["categories"]:
        print(
            pad(c["category"], 20) + f"{c['n']:>7}{c['mean']:>+9.3f}%{c['median']:>+9.3f}%"
            f"{c['win_rate']:>8.1%}{c['down_rate']:>8.1%}"
        )
    print("-" * 84)
    print("逐日：")
    for d in agg["days"]:
        print(f"  {d['date']}  n={d['n']:>4}  均 {d['mean']:+.3f}%  胜率 {d['win_rate']:.1%}")
    print("-" * 84)
    print("⚠ 本脚本只报数。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
