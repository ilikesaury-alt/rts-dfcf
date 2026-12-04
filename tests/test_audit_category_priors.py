"""类别先验保鲜审计脚本的单测（只读，不碰生产库）。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_category_priors.py"
_spec = importlib.util.spec_from_file_location("audit_category_priors", _SCRIPT)
assert _spec is not None and _spec.loader is not None
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)


def test_wilson_interval_and_empty_sample():
    lo, hi = audit.wilson(10, 100)
    assert 0.05 < lo < 0.11
    assert 0.15 < hi < 0.20
    assert lo < 0.10 < hi
    assert audit.wilson(0, 0) is None


def test_build_report_flags_drift_only_with_enough_samples():
    stats = {
        30: {
            "rebound": {"n": 100, "hit": 0.12, "ci95": [0.07, 0.19]},
            "short_term": {"n": 10, "hit": 0.40, "ci95": [0.17, 0.69]},
        }
    }
    lines = audit.build_report(stats)
    text = "\n".join(lines)
    assert "本脚本只读、不自动改先验" in text
    # rebound: |0.12 − 0.179| > 0.05 且 n≥30 ⇒ drift
    assert "drift" in next(ln for ln in lines if ln.startswith("rebound"))
    # short_term: 偏差更大但 n=10 < 30 ⇒ 只标 n<30，不判漂移
    st_line = next(ln for ln in lines if ln.startswith("short_term"))
    assert "n<30" in st_line and "drift" not in st_line


def test_window_stats_dedups_and_filters(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE recommendations (date TEXT, symbol TEXT, category TEXT, "
        "next_day_pct REAL, excluded INTEGER DEFAULT 0)"
    )
    conn.executemany(
        "INSERT INTO recommendations VALUES (?,?,?,?,?)",
        [
            ("2026-12-01", "SZ300001", "rebound", 8.0, 0),
            ("2026-12-01", "SZ300001", "rebound", 9.0, 0),  # 同日同类别去重，取 MAX
            ("2026-12-02", "SZ300002", "rebound", 6.0, 0),
            ("2026-12-03", "SZ300003", "rebound", 7.0, 0),
            ("2026-12-03", "SZ300004", "short_term", 20.0, 1),  # excluded 过滤
            ("2026-12-03", "SZ300005", "pool_pick", 20.0, 0),  # 退池类别过滤
            ("2026-12-03", "SZ300006", "momentum", None, 0),  # 无标签过滤
        ],
    )
    conn.commit()
    stats = audit.window_stats(conn, 3, threshold=7.0)
    conn.close()
    assert stats["rebound"]["n"] == 3
    assert stats["rebound"]["hit"] == round(2 / 3, 4)  # 8/9/7 中 2 个 ≥7
    assert "short_term" not in stats and "pool_pick" not in stats and "momentum" not in stats


def test_main_json_is_read_only_and_parseable(tmp_path, capsys):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE recommendations (date TEXT, symbol TEXT, category TEXT, "
        "next_day_pct REAL, excluded INTEGER DEFAULT 0)"
    )
    conn.executemany(
        "INSERT INTO recommendations VALUES (?,?,?,?,?)",
        [
            ("2026-12-01", "SZ300000", "rebound", None, 0),
            ("2026-12-02", "SZ300000", "rebound", None, 0),
            ("2026-12-03", "SZ300001", "rebound", 9.0, 0),
        ],
    )
    conn.commit()
    conn.close()
    before = db.read_bytes()
    assert audit.main(["--db", str(db), "--windows", "3", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["priors"]["rebound"] == 0.179
    assert payload["windows"]["3"]["rebound"]["n"] == 1
    assert db.read_bytes() == before, "审计脚本不得写库"
