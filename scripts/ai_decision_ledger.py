#!/usr/bin/env python
"""AI 调研决策的**逐日对账**（只读档案 + 只读库；**刻意不给结论**）。

目的：AI 报告里的「现在能买 / 再等等 / 不要碰」到底有没有区分度 —— 用真实次日
收益把它们摆在一起，人自己看。**不评价好坏、不给建议**：统计脚本一旦给结论，
它就成了第二结论源（与 `scripts/offboard_nextday.py` 同纪律）。

口径（改前必读）
----------------
- 一份 `research` 档案 = 当日一次判断；日期取**档案目录名**（发起日）。
- 每票收益 = 次一交易日收盘 / 信号日收盘 − 1；命中 = 次日 ≥ 7%（系统唯一口径）。
- 信号日当天在 `daily_kline` 里没有 bar（盘前/停牌/未回填）⇒ 该票跳过并计数，
  **不猜价**；缺次日 bar ⇒ 保留行但收益留空。
- `analyze` / `transcribe` 档案没有行动分组，不参与。

用法
----
    python scripts/ai_decision_ledger.py                 # 汇总 + 逐票（不落盘）
    python scripts/ai_decision_ledger.py --csv           # 另存 logs/ai_decision_ledger.csv
    python scripts/ai_decision_ledger.py --days 30       # 只看最近 30 天
    python scripts/ai_decision_ledger.py --dir D:/复盘    # 换档案根
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.ai_digest.decisions import GROUPS, UNGROUPED, parse_decisions  # noqa: E402
from scanner.config import resolve_db_path  # noqa: E402
from scanner.db.schema import get_conn  # noqa: E402

DEFAULT_DIR = ROOT / "logs" / "ai_digest"
CSV_PATH = ROOT / "logs" / "ai_decision_ledger.csv"

#: 档案「数据源」行 → 短标签（只做归类，不改写原文）。
_SOURCE_TAGS = (("横截面", "cs"), ("自选", "symbols"), ("面板", "panel"), ("榜外", "offboard"))


def _source_kind(text: str) -> str:
    """档案「数据源」→ 短标签（`模式：… · 数据源：…` 在同一行，按子串取）。"""
    for line in text.splitlines():
        if "数据源：" in line:
            body = line.split("数据源：", 1)[1]
            for prefix, tag in _SOURCE_TAGS:
                if prefix in body:
                    return tag
            return "other"
    return "other"


def iter_archives(root: str | Path) -> list[tuple[str, str, str]]:
    """`(信号日, 数据源标签, 正文)` —— 只收 `research` 档案，按日期升序。"""
    base = Path(root)
    out: list[tuple[str, str, str]] = []
    for p in sorted(base.rglob("*.md")):
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if "模式：research" not in text:
            continue
        day = p.parent.name
        if len(day) != 10 or day.count("-") != 2:
            continue
        out.append((day, _source_kind(text), text))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def _bar_pair(conn: sqlite3.Connection, symbol: str, day: str) -> tuple[float | None, str, float | None]:
    """(信号日收盘, 次日日期, 次日收盘)；信号日无 bar ⇒ (None, "", None)。"""
    rows = conn.execute(
        "SELECT date, close FROM daily_kline WHERE symbol = ? AND date >= ? ORDER BY date LIMIT 2",
        (symbol, day),
    ).fetchall()
    if not rows or str(rows[0][0]) != day:
        return None, "", None
    sig = float(rows[0][1]) if rows[0][1] is not None else None
    if len(rows) < 2 or rows[1][1] is None:
        return sig, "", None
    return sig, str(rows[1][0]), float(rows[1][1])


def build_ledger(
    conn: sqlite3.Connection, archives: list[tuple[str, str, str]]
) -> tuple[list[dict[str, object]], dict[str, int]]:
    """逐票账本 + 跳过原因计数（不静默丢样本）。"""
    rows: list[dict[str, object]] = []
    skipped = {"无解析结果": 0, "信号日无K线": 0, "无次日K线": 0}
    for day, source, text in archives:
        decisions = parse_decisions(text)
        if not decisions:
            skipped["无解析结果"] += 1
            continue
        for d in decisions:
            sig, next_day, next_close = _bar_pair(conn, d.symbol, day)
            if sig is None:
                skipped["信号日无K线"] += 1
                continue
            pct = round((next_close / sig - 1) * 100, 2) if next_close is not None else None
            if next_close is None:
                skipped["无次日K线"] += 1
            rows.append(
                {
                    "date": day,
                    "source": source,
                    "group": d.group,
                    "symbol": d.symbol,
                    "name": d.name,
                    "signal_close": round(sig, 2),
                    "next_date": next_day,
                    "next_close": round(next_close, 2) if next_close is not None else None,
                    "next_day_pct": pct,
                    "hit7": int(pct is not None and pct >= 7),
                }
            )
    return rows, skipped


def summarize(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """按（数据源, 分组）聚合：n / 命中率 / 次日均值。只统计。"""
    order = {g: i for i, g in enumerate((*GROUPS, UNGROUPED))}
    buckets: dict[tuple[str, str], list[float]] = {}
    for r in rows:
        if r["next_day_pct"] is None:
            continue
        buckets.setdefault((str(r["source"]), str(r["group"])), []).append(float(r["next_day_pct"]))  # type: ignore[arg-type]
    out = []
    for (source, group), vals in sorted(
        buckets.items(), key=lambda kv: (kv[0][0], order.get(kv[0][1], 99))
    ):
        hits = sum(1 for v in vals if v >= 7)
        out.append(
            {
                "source": source,
                "group": group,
                "n": len(vals),
                "hit7": hits,
                "hit_rate": round(hits / len(vals) * 100, 1),
                "mean_pct": round(sum(vals) / len(vals), 2),
            }
        )
    return out


def render_report(
    summary: list[dict[str, object]],
    rows: list[dict[str, object]],
    skipped: dict[str, int],
    *,
    days: int | None = None,
) -> str:
    lines = [
        "AI 决策对账（只统计；口径：次日收盘/信号日收盘−1，命中=次日≥7%）",
        f"档案：{len(rows)} 票·{len({r['date'] for r in rows})} 天" + (f"（最近 {days} 天）" if days else ""),
        "",
        f"{'源':<8}{'分组':<10}{'n':>4}{'命中≥7%':>9}{'次日均值':>10}",
    ]
    for s in summary:
        lines.append(
            f"{str(s['source']):<8}{str(s['group']):<10}{int(s['n']):>4}"
            f"{float(s['hit_rate']):>8.1f}%{float(s['mean_pct']):>+9.2f}%"
        )
    if skipped:
        detail = "、".join(f"{k} {v}" for k, v in skipped.items() if v)
        if detail:
            lines += ["", f"未对账：{detail}（缺 bar 的票不猜价）"]
    lines += ["", "样本量 n<30 的组只列 n，不据此定论。"]
    return "\n".join(lines)


def write_csv(path: str | Path, rows: list[dict[str, object]]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "date", "source", "group", "symbol", "name",
        "signal_close", "next_date", "next_close", "next_day_pct", "hit7",
    ]  # fmt: skip
    with p.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return p


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AI 调研决策逐日对账（只统计，不给结论）")
    p.add_argument("--dir", default=str(DEFAULT_DIR), help=f"档案根目录（默认 {DEFAULT_DIR}）")
    p.add_argument("--days", type=int, default=None, help="只看最近 N 天（按信号日）")
    p.add_argument("--csv", nargs="?", const=str(CSV_PATH), default=None, help=f"落 CSV（默认 {CSV_PATH}）")
    p.add_argument("--json", action="store_true", help="机器可读输出")
    args = p.parse_args(argv)

    archives = iter_archives(args.dir)
    if args.days:
        keep = set(sorted({d for d, _, _ in archives})[-args.days :])
        archives = [a for a in archives if a[0] in keep]
    if not archives:
        print(f"[!] {args.dir} 下没有 research 档案（先跑一次 python -m scanner.ai_digest）。")
        return 1

    conn = get_conn(resolve_db_path())
    try:
        rows, skipped = build_ledger(conn, archives)
    finally:
        conn.close()
    summary = summarize(rows)

    if args.json:
        print(json.dumps(
            {"summary": summary, "rows": rows, "skipped": skipped, "archives": len(archives)},
            ensure_ascii=False,
            indent=2,
        ))
    else:
        print(render_report(summary, rows, skipped, days=args.days))
    if args.csv:
        print(f"[i] 逐票账本 → {write_csv(args.csv, rows)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
