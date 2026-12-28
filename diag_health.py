# -*- coding: utf-8 -*-
"""扫描器健康检查：数据新鲜度 / 今日捕获量 / 数据质量 / 库体积。

用法: python diag_health.py [--db path/to/scanner.db]

只读：全部 SELECT / PRAGMA，不建表、不迁移、不联网。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

reconfigure = getattr(sys.stdout, "reconfigure", None)
if reconfigure is not None:
    reconfigure(encoding="utf-8")

DB = Path(__file__).resolve().parent / "scanner.db"

# 表名/列名全部为字面量（选择器直接映射，无字符串拼 SQL，规避注入向量告警）
_FRESHNESS_SQL = {
    "recommendations": "SELECT MAX(date) d, MAX(time) t, COUNT(*) n FROM recommendations",
    "appearances": "SELECT MAX(date) d, COUNT(*) n FROM appearances",
    "leaderboard_log": "SELECT MAX(date) d, COUNT(*) n FROM leaderboard_log",
    "daily_kline": "SELECT MAX(date) d, COUNT(DISTINCT symbol) syms, COUNT(*) n FROM daily_kline",
    "scan_quality_log": "SELECT MAX(updated) d, COUNT(*) n FROM scan_quality_log",
    "market_extra_cache": "SELECT MAX(date) d, COUNT(*) n FROM market_extra_cache",
}


def recent_cutoff(conn: sqlite3.Connection, days: int = 5) -> str:
    """第 N 个交易日的日期；不足 N 天时取最早一天（避免「近5日」只打最新一天）。"""
    row = conn.execute(
        "SELECT DISTINCT date FROM recommendations ORDER BY date DESC LIMIT 1 OFFSET ?",
        (days - 1,),
    ).fetchone()
    if row:
        return str(row[0])
    # 不足 N 个交易日：退回库内最早一天，保证「近 N 日」至少覆盖全部已有历史。
    first = conn.execute("SELECT MIN(date) FROM recommendations").fetchone()
    return str(first[0]) if first and first[0] else "0000-00-00"


def print_freshness(conn: sqlite3.Connection) -> None:
    print("=== 数据新鲜度 ===")
    for table, sql in _FRESHNESS_SQL.items():
        try:
            row = dict(conn.execute(sql).fetchone())  # noqa: S608  sql 为上方字典字面量，无外部输入
            syms = row.get("syms")
            print(f"  {table:<20} 最新={row.get('d')} 行数={row.get('n')}" + (f" 票数={syms}" if syms else ""))
        except sqlite3.OperationalError as e:
            print(f"  {table:<20} 表缺失/错误: {e}")


def print_quality(conn: sqlite3.Connection) -> None:
    print("\n=== scan_quality_log 最近 8 条（gem_count/fetch_failed/today_bar_missing/minute_fallback/stale_recs）===")
    try:
        for r in conn.execute("SELECT * FROM scan_quality_log ORDER BY updated DESC LIMIT 8"):
            d = dict(r)
            print(
                f"  {d.get('updated', '?'):<20} gem={d.get('gem_count')} fetch_fail={d.get('fetch_failed')} "
                f"bar_miss={d.get('today_bar_missing')} min_fb={d.get('minute_fallback')} stale={d.get('stale_recs')}"
            )
    except sqlite3.OperationalError as e:
        print(f"  查询失败: {e}")


def print_category_counts(conn: sqlite3.Connection, days: int = 5) -> None:
    """最近 N 个交易日的推荐量（按类别/排除）—— cutoff 由 distinct date 决定。"""
    cutoff = recent_cutoff(conn, days)
    print(f"\n=== 最近 {days} 个交易日推荐量（按类别/排除，自 {cutoff}）===")
    for r in conn.execute(
        "SELECT date, category, COUNT(*) n_all, SUM(excluded) n_excluded, "
        "SUM(next_day_pct IS NOT NULL AND next_day_pct>=7) n_hit "
        "FROM recommendations WHERE date >= ? GROUP BY date, category ORDER BY date DESC, n_all DESC LIMIT 40",
        (cutoff,),
    ):
        print(f"  {r['date']} {r['category']:<14} 全部={r['n_all']:<4} 排除={r['n_excluded']:<4} 次日hit={r['n_hit']}")


def print_daily_totals(conn: sqlite3.Connection, days: int = 5) -> None:
    cutoff = recent_cutoff(conn, days)
    print(f"\n=== 近 {days} 日每日推荐总量与 hit（自 {cutoff}）===")
    for r in conn.execute(
        "SELECT date, COUNT(DISTINCT symbol) syms, SUM(excluded) excl, "
        "SUM(CASE WHEN next_day_pct>=7 THEN 1 ELSE 0 END) hits "
        "FROM recommendations WHERE date >= ? GROUP BY date ORDER BY date DESC",
        (cutoff,),
    ):
        print(f"  {r['date']} 推荐票数={r['syms']} 排除行={r['excl']} hit行={r['hits']}")


def print_db_size(conn: sqlite3.Connection, db_path: Path) -> None:
    """库体积只读快照：增长异常时先跑 `python scripts/db_retention.py`（默认 dry-run）。"""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    wal = db_path.with_name(db_path.name + "-wal")
    wal_mb = wal.stat().st_size / 1e6 if wal.exists() else 0.0
    print("\n=== 库体积 ===")
    print(
        f"  {db_path} | {pages * page_size / 1e6:.1f} MB | freelist={free} 页 | "
        f"WAL={wal_mb:.1f} MB（备份/留存见 scripts/db_retention.py，默认 dry-run）"
    )


def print_label_gaps(conn: sqlite3.Connection) -> None:
    """推荐次日标签空洞率（防 K 线断供复发）。

    标签应由 backfill_kline.py 每日收盘后补齐；若某段时间的「已到期」标签大量
    为空，说明回填链路断了（2026-12-08 曾因脚本从未自动跑 + 45 天窗口 bug
    累积 564 行空洞）。只统计信号日 +5 自然日 < 今天的行（近期标签尚未到期不算）。
    """
    from datetime import datetime, timedelta

    from scanner.config import BEIJING_TZ

    matured = (datetime.now(BEIJING_TZ).date() - timedelta(days=5)).isoformat()
    print("\n=== 次日标签空洞率（防回填断供）===")
    rows = conn.execute(
        "SELECT substr(date,1,7) m, COUNT(*) n, "
        "SUM(CASE WHEN next_day_pct IS NULL THEN 1 ELSE 0 END) empty "
        "FROM recommendations WHERE date <= ? GROUP BY m ORDER BY m",
        (matured,),
    ).fetchall()
    flagged = False
    for r in rows:
        pct = (r["empty"] or 0) / r["n"] * 100 if r["n"] else 0.0
        mark = "  <== 回填可能断了" if pct > 2.0 else ""
        if pct > 2.0:
            flagged = True
        print(f"  {r['m']}: 空 {r['empty']}/{r['n']} = {pct:.1f}%{mark}")
    if flagged:
        print("  [!] 空洞率>2%：跑 python backfill_kline.py --days 400 补齐后重算")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DB), help="SQLite 路径（默认仓库根 scanner.db）")
    args = ap.parse_args(argv)
    db_path = Path(args.db)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        print_freshness(conn)
        print_quality(conn)
        print_category_counts(conn)
        print_daily_totals(conn)
        print_label_gaps(conn)
        print_db_size(conn, db_path)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
