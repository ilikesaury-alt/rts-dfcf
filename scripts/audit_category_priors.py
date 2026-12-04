#!/usr/bin/env python3
"""类别先验保鲜审计（只读）：把 config 手抄表与库内滚动窗口实测并列。

⚠ 本脚本**不自动改先验、不写库、不给交易建议**。它只回答一个问题：
「`CATEGORY_HIT_RATE` 这张 2026-09 快照，放到当前滚动窗口还站得住吗？」

口径与生产一致：`next_day_pct >= NEXTDAY_HIT_THRESHOLD`、按
(date, symbol, category) 去重、`excluded=0`、排除已退池类别。
样本不足 30 的类别打 `n<30` 而不是给区间，避免把 1 只票读成结论。

用法：
    python scripts/audit_category_priors.py                 # 文本报告
    python scripts/audit_category_priors.py --windows 10,30,60
    python scripts/audit_category_priors.py --json          # 结构化，供其他工具消费
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scanner.categories import ATTRIBUTION_EXCLUDED_CATEGORIES  # noqa: E402
from scanner.config import (  # noqa: E402
    CATEGORY_HIT_RATE,
    CATEGORY_HIT_RATE_AS_OF,
    CATEGORY_HIT_RATE_DEFAULT,
    DB_PATH,
    NEXTDAY_HIT_THRESHOLD,
    now_beijing,
)

MIN_N = 30  # 低于此样本量不判漂移，只标 n<30
DRIFT_ABS = 0.05  # |实测 − 先验| 超过此值才标 drift（不是建议改数，只是提示复核）

_EXCLUDED_SQL = ",".join(f"'{c}'" for c in sorted(ATTRIBUTION_EXCLUDED_CATEGORIES)) or "''"


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson 区间；n=0 返回 None（不编造区间）。"""
    if n <= 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (center - half, center + half)


def _cutoff(conn: sqlite3.Connection, days: int) -> str | None:
    """第 days 个交易日的日期；不足则返回 None（调用方如实标注样本不足）。"""
    row = conn.execute("SELECT DISTINCT date FROM recommendations ORDER BY date DESC LIMIT 1 OFFSET ?", (days - 1,)).fetchone()
    return str(row[0]) if row else None


def window_stats(
    conn: sqlite3.Connection,
    days: int,
    threshold: float = NEXTDAY_HIT_THRESHOLD,
) -> dict[str, dict[str, Any]]:
    """近 days 个交易日的类别 hit 统计（只读）。"""
    cutoff = _cutoff(conn, days)
    if cutoff is None:
        return {}
    rows = conn.execute(
        "WITH u AS ("
        "  SELECT date, symbol, category, MAX(next_day_pct) AS p"
        "  FROM recommendations"
        "  WHERE date >= ? AND COALESCE(excluded, 0) = 0 AND next_day_pct IS NOT NULL"
        f"  AND category NOT IN ({_EXCLUDED_SQL})"
        "  GROUP BY date, symbol, category"
        ") SELECT category, COUNT(*), SUM(CASE WHEN p >= ? THEN 1 ELSE 0 END), AVG(p) "
        "FROM u GROUP BY category",
        (cutoff, threshold),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for cat, n, k, avg in rows:
        n_i, k_i = int(n), int(k)
        ci = wilson(k_i, n_i)
        out[str(cat)] = {
            "n": n_i,
            "hit": round(k_i / n_i, 4),
            "avg_next_day_pct": round(float(avg), 3) if avg is not None else None,
            "ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
        }
    return out


def build_report(
    stats: Mapping[int, Mapping[str, Mapping[str, Any]]],
    priors: Mapping[str, float] = CATEGORY_HIT_RATE,
    as_of: str = CATEGORY_HIT_RATE_AS_OF,
    baseline: float = CATEGORY_HIT_RATE_DEFAULT,
    days_since: int | None = None,
) -> list[str]:
    """纯函数：把统计拼成人读报告；不打印、不写文件。"""
    windows = sorted(stats)
    header = f"类别先验保鲜审计 | 手抄表校准日 {as_of}"
    if days_since is not None:
        header += f"（距今约 {days_since} 天）"
    lines = [
        header,
        f"口径：next_day_pct ≥ {NEXTDAY_HIT_THRESHOLD:g}%，按 (date,symbol,category) 去重，"
        f"excluded=0，排除已退池类别；手抄基准 {baseline:.3f}。",
        "本脚本只读、不自动改先验；下表仅供人工复核。",
        "",
        f"{'类别':<16}{'先验':>7}" + "".join(f"{f'近{w}日':>36}" for w in windows),
    ]
    for cat in sorted(priors):
        cells = []
        for w in windows:
            s = stats[w].get(cat)
            if not s or s["n"] == 0:
                cells.append(f"{'—':>22}")
                continue
            ci = s.get("ci95")
            ci_txt = f"[{ci[0]:.3f},{ci[1]:.3f}]" if ci else "—"
            flag = ""
            if s["n"] < MIN_N:
                flag = " n<30"
            elif abs(s["hit"] - priors[cat]) > DRIFT_ABS:
                flag = " drift"
            cells.append(f"{s['hit']:.3f} n={s['n']:<4} {ci_txt}{flag}")
        lines.append(f"{cat:<16}{priors[cat]:>7.3f}" + "".join(f"{c:>36}" for c in cells))
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DB_PATH), help="SQLite 路径（默认 config.DB_PATH）")
    ap.add_argument("--windows", default="10,30,60", help="滚动交易日窗口，逗号分隔")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = ap.parse_args(argv)
    try:
        windows = sorted({int(x) for x in args.windows.split(",") if int(x) > 0})
    except ValueError:
        ap.error("--windows 必须是正整数列表")
    if not windows:
        ap.error("--windows 至少给一个正整数")

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=15)
    try:
        stats = {w: window_stats(conn, w) for w in windows}
    finally:
        conn.close()

    try:
        days_since = (now_beijing().date() - date.fromisoformat(CATEGORY_HIT_RATE_AS_OF)).days
    except ValueError:
        days_since = None

    if args.json:
        print(json.dumps({
            "as_of": CATEGORY_HIT_RATE_AS_OF,
            "days_since": days_since,
            "baseline": CATEGORY_HIT_RATE_DEFAULT,
            "priors": dict(CATEGORY_HIT_RATE),
            "windows": {str(w): stats[w] for w in windows},
        }, ensure_ascii=False, indent=2))
    else:
        print("\n".join(build_report(stats, days_since=days_since)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
