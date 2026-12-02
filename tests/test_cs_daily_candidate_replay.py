"""横截面「今日候选」回放脚本的语义隔离测试。

核心守卫：特征永远来自 `v_cs_intraday`（无 next_day_pct），标签只用于评估，
不能混进特征；否则就成了前视。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.db.migrations import run_migrations
from scripts.cs_daily_candidate_replay import evaluate, load_candidates, load_labels


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


def _insert(conn, day, seq, symbol, *, pct=0.999, percent=1.0, main_net=8e6, label=None):
    conn.execute(
        "INSERT OR REPLACE INTO crosssection_signal"
        "(date,round_seq,symbol,name,price,percent,speed_1,speed_3,speed_5,"
        "amount_surge,vol_ratio,pct_rank,main_net,updated_at,next_day_pct) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (day, seq, symbol, "票", 10.0, percent, 0.5, 0.5, 0.5, 2.0, 2.0, pct, main_net, "t", label),
    )


def test_intraday_features_have_no_next_day_label(db):
    intraday_cols = {r[1] for r in db.execute("PRAGMA table_info(v_cs_intraday)")}
    assert "next_day_pct" not in intraday_cols

    day = "2026-12-02"
    _insert(db, day, 100000, "SZ300001", label=20.0)
    db.commit()
    feats = load_candidates(db, date=day)
    assert len(feats) == 1
    assert "next_day_pct" not in feats[0]
    assert load_labels(db)[(day, "SZ300001")] == 20.0


def test_features_keep_first_entry_fields_for_early_sweet_spot(db):
    day = "2026-12-02"
    _insert(db, day, 100100, "SZ300001", pct=0.98, percent=4.0, main_net=5e6)
    _insert(db, day, 100200, "SZ300001", pct=0.999, percent=8.0, main_net=6e6)
    db.commit()

    f = load_candidates(db, date=day)[0]
    assert f["first_seq"] == 100100
    assert f["first_percent"] == pytest.approx(4.0)
    assert f["first_pct_rank"] == pytest.approx(0.98)
    assert f["first_main_net"] == pytest.approx(5e6)
    assert f["last_percent"] == pytest.approx(8.0)


def test_candidate_features_count_reentry_after_gap(db):
    day = "2026-12-02"
    # 60s 一轮：100000..100700；第 6 轮缺位 ⇒ 第 7 轮是重进。
    for i in list(range(1, 6)) + [7, 8]:
        _insert(db, day, 100000 + i * 100, "SZ300999")
    db.commit()

    feats = load_candidates(db, date=day)
    assert len(feats) == 1
    f = feats[0]
    assert f["appearances"] == 7
    assert f["reentries"] == 1
    assert f["max_pct"] == pytest.approx(0.999)
    assert f["consistency"] == "全正"
    assert f["volume_price"] == "配合"


def test_evaluate_uses_label_only_for_stats(db):
    day = "2026-12-02"
    # 13 轮满足 R1 强档；标签只用于命中统计，不进特征。
    for i in range(1, 14):
        _insert(db, day, 100000 + i * 100, "SZ300001", label=9.0)
    db.commit()

    stats = evaluate(db, cutoff=150000, top=5)
    r1 = stats["R1_强档"]
    assert len(r1) == 1
    assert r1[0]["n"] == 1
    assert r1[0]["hit"] == 1.0
    assert r1[0]["mean_pct"] == pytest.approx(9.0)
