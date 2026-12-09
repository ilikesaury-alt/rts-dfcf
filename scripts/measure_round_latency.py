"""主循环单轮墙钟基准：只读聚合 view_snapshot.durationMs。

优化前后必须同口径对比——本脚本是唯一测量入口。durationMs 由主循环
`_round_started` → 面板 report 落盘时的 monotonic 差值写入（view_snapshot.payload），
覆盖「取数+评分+渲染+落库+推送」的完整一轮，正是要压的目标。

⚠ 只读库（mode=ro），不干扰正在运行的实时扫描实例。
⚠ durationMs 是 `panel_on` 时才落库；本地看板路径另写 extra.durationMs，
   两者同源但本脚本只读 view_snapshot 这一处权威口径。

用法：
    python scripts/measure_round_latency.py              # 全部历史
    python scripts/measure_round_latency.py --days 2     # 最近 2 个自然日
    python scripts/measure_round_latency.py --day 2026-12-09
    python scripts/measure_round_latency.py --json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import DB_PATH  # noqa: E402

try:
    from scanner import db as _db
    _get_conn = getattr(_db, "get_conn", None)
except ImportError:
    _get_conn = None


def _load_rows():
    """只读打开 DB，返回 [(date, time, durationMs), ...]。"""
    import sqlite3

    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute("SELECT date, time, payload FROM view_snapshot ORDER BY date, time").fetchall()
    finally:
        conn.close()

    out = []
    for d, t, payload in rows:
        try:
            ms = json.loads(payload).get("durationMs")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(ms, (int, float)) and ms >= 0:
            out.append((d, t, ms))
    return out


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * q))
    return sorted_vals[idx]


def _report(rows, *, as_json: bool) -> None:
    by_day: dict[str, list[float]] = defaultdict(list)
    for d, _t, ms in rows:
        by_day[d].append(ms)

    if as_json:
        payload = {}
        for day, vals in sorted(by_day.items()):
            s = sorted(vals)
            payload[day] = {
                "n": len(s),
                "median_ms": round(statistics.median(s), 1),
                "mean_ms": round(statistics.mean(s), 1),
                "p95_ms": round(_pct(s, 0.95), 1),
                "min_ms": round(s[0], 1),
                "max_ms": round(s[-1], 1),
            }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not rows:
        print("  view_snapshot 无 durationMs 样本（确认 panel_on / 有扫描轮次）")
        return

    print(f"  主循环单轮墙钟基线  |  样本 {len(rows)} 轮  |  来源 view_snapshot.durationMs")
    print(f"  {'─' * 78}")
    print(f"  {'日期':<12} {'轮数':>5} {'中位':>9} {'均值':>9} {'p95':>9} {'最小':>8} {'最大':>9}")
    print(f"  {'─' * 78}")
    for day, vals in sorted(by_day.items()):
        s = sorted(vals)
        print(
            f"  {day:<12} {len(s):>5} "
            f"{statistics.median(s) / 1000:>8.2f}s "
            f"{statistics.mean(s) / 1000:>8.2f}s "
            f"{_pct(s, 0.95) / 1000:>8.2f}s "
            f"{s[0] / 1000:>7.2f}s "
            f"{s[-1] / 1000:>8.2f}s"
        )
    print(f"  {'─' * 78}")
    all_s = sorted(ms for _d, _t, ms in rows)
    print(f"  全样本中位 {statistics.median(all_s) / 1000:.2f}s  "
          f"p95 {_pct(all_s, 0.95) / 1000:.2f}s  "
          f"max {all_s[-1] / 1000:.2f}s")


def main() -> int:
    ap = argparse.ArgumentParser(description="主循环单轮墙钟基准（只读）")
    ap.add_argument("--days", type=int, help="只统计最近 N 个自然日（含今日）")
    ap.add_argument("--day", help="只统计指定日期 YYYY-MM-DD")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args()

    rows = _load_rows()
    if args.day:
        rows = [r for r in rows if r[0] == args.day]
    elif args.days is not None:
        today = date.today()
        lo = (today - timedelta(days=args.days - 1)).isoformat()
        rows = [r for r in rows if r[0] >= lo]

    _report(rows, as_json=args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
