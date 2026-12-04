"""diag_health 只读体检的单测（重点是「近 N 日」窗口不再只打最新一天）。"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "diag_health.py"
_spec = importlib.util.spec_from_file_location("diag_health", _SCRIPT)
assert _spec is not None and _spec.loader is not None
diag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(diag)

DATES = ["2026-11-28", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]


def _conn(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE recommendations (date TEXT, symbol TEXT, category TEXT, "
        "excluded INTEGER DEFAULT 0, next_day_pct REAL)"
    )
    for i, day in enumerate(DATES):
        conn.execute(
            "INSERT INTO recommendations VALUES (?,?,?,?,?)",
            (day, f"SZ30000{i}", "rebound", 0, 8.0 if i else None),
        )
    conn.commit()
    return conn


def test_recent_cutoff_is_nth_distinct_date():
    conn = _conn()
    try:
        assert diag.recent_cutoff(conn, 5) == DATES[1]
        assert diag.recent_cutoff(conn, 99) == DATES[0]
    finally:
        conn.close()


def test_category_counts_and_daily_totals_cover_five_days_not_one(capsys):
    conn = _conn()
    try:
        diag.print_category_counts(conn, 5)
        diag.print_daily_totals(conn, 5)
    finally:
        conn.close()
    out = capsys.readouterr().out
    for day in DATES[1:]:
        assert day in out, f"近5日窗口漏掉 {day}"
    assert DATES[0] not in out, "第 6 个交易日不应出现在近5日报告里"
    assert "自 2026-12-01" in out


def test_db_size_is_read_only(tmp_path, capsys):
    db = tmp_path / "x.db"
    conn = _conn(str(db))
    try:
        diag.print_db_size(conn, db)
    finally:
        conn.close()
    assert "MB" in capsys.readouterr().out
