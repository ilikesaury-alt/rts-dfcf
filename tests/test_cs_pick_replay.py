"""横截面「今日优选」回放脚本的语义隔离测试。

核心守卫：特征永远来自 `v_cs_intraday`（物理上没有 next_day_pct），
标签即使存在也不得进特征/排序 —— 否则就成了前视。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.db.migrations import run_migrations
from scripts.cs_pick_replay import build_rounds, evaluate, pick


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


def _insert(conn, day, seq, symbol, *, percent=1.0, price=10.0, label=None, persist=None):
    cols = (
        "date,round_seq,symbol,name,price,percent,speed_1,speed_3,speed_5,"
        "amount_surge,vol_ratio,pct_rank,main_net,updated_at,next_day_pct"
    )
    values = (day, seq, symbol, "票", price, percent, 0.5, 0.5, 0.5, 2.0, 1.0, 0.999, 8e6, "t", label)
    if persist is not None:  # m032：模拟落库的进程内过滤前计数
        cols += ",persist"
        values += (persist,)
    conn.execute(
        f"INSERT OR REPLACE INTO crosssection_signal({cols}) "
        f"VALUES({','.join(['?'] * len(values))})",
        values,
    )


def _fill(conn, day, rounds=40, symbols=("SZ300001", "SZ300002"), pct=1.0, close=None):
    """铺满足够轮次（build_rounds 前 8 轮是预热，不会进候选）。"""
    for i in range(rounds):
        seq = 100000 + i * 100
        for s in symbols:
            _insert(conn, day, seq, s, percent=pct, price=10.0)
    if close is not None:
        for s in symbols:
            conn.execute("INSERT INTO daily_kline(symbol,date,close) VALUES(?,?,?)", (s, day, close))
    conn.commit()


def test_intraday_view_has_no_next_day_label(db):
    cols = {r[1] for r in db.execute("PRAGMA table_info(v_cs_intraday)")}
    assert "next_day_pct" not in cols


def test_candidates_never_carry_label(db):
    day = "2026-12-02"
    _fill(db, day, rounds=40, symbols=("SZ300001",), pct=2.0, close=11.0)
    db.execute(
        "UPDATE crosssection_signal SET next_day_pct=20.0 WHERE date=? AND symbol='SZ300001'",
        (day,),
    )
    db.commit()

    rounds = build_rounds(db, date=day)
    assert rounds, "应有可评估轮次"
    for _, _, cand in rounds:
        for c in cand:
            assert "next_day_pct" not in c, "特征不得带次日标签"


def test_persist_accumulates_across_rounds(db):
    """NULL 老行回退逐轮数落库行数（历史回放口径不变）。"""
    day = "2026-12-02"
    _fill(db, day, rounds=40, symbols=("SZ300001",), pct=2.0, close=11.0)
    rounds = build_rounds(db, date=day)
    last = rounds[-1][2][0]
    assert last["persist"] == 40, f"40 轮全在榜应累计 40，实得 {last['persist']}"


def test_persist_prefers_stored_process_count(db):
    """m032：落库进程内计数 40..49（仅 10 行）⇒ 回拨打 49，不按行数回退成 10。"""
    day = "2026-12-02"
    for i in range(10):
        _insert(db, day, 100000 + i * 100, "SZ300001", percent=2.0, persist=40 + i)
    db.commit()
    rounds = build_rounds(db, date=day)
    assert rounds[-1][2][0]["persist"] == 49


def test_intraday_return_uses_close(db):
    """剩余收益 = 收盘 / 买入价 − 1（买入价 10 → 收盘 11 应得 +10%）。"""
    day = "2026-12-02"
    _fill(db, day, rounds=40, symbols=("SZ300001",), pct=2.0, close=11.0)
    rounds = build_rounds(db, date=day)
    c = rounds[-1][2][0]
    assert c["ret"] == pytest.approx(10.0, abs=1e-6)


def test_pick_requires_seen_and_pct_cap(db):
    """准入：在榜≥30 轮 ∧ 涨幅<8%。"""
    old = [{"symbol": "OLD", "name": "老", "percent": 3.0, "persist": 40, "ret": 0.0}]
    new = [{"symbol": "NEW", "name": "新", "percent": 3.0, "persist": 3, "ret": 0.0}]
    hot = [{"symbol": "HOT", "name": "高", "percent": 12.0, "persist": 40, "ret": 0.0}]
    assert [c["symbol"] for c in pick(old + new + hot, 30, 8.0, 3)] == ["OLD"]


def test_pick_sorted_by_persist_desc(db):
    cand = [
        {"symbol": "A", "name": "a", "percent": 3.0, "persist": 40, "ret": 0.0},
        {"symbol": "B", "name": "b", "percent": 3.0, "persist": 120, "ret": 0.0},
    ]
    assert [c["symbol"] for c in pick(cand, 30, 8.0, 3)] == ["B", "A"]


def test_pick_does_not_pad(db):
    """不足 3 只时如实少给（不硬凑）。"""
    cand = [{"symbol": "A", "name": "a", "percent": 3.0, "persist": 40, "ret": 0.0}]
    assert len(pick(cand, 30, 8.0, 3)) == 1
    assert pick([{"symbol": "N", "name": "n", "percent": 3.0, "persist": 2, "ret": 0.0}], 30, 8.0, 3) == []


def test_evaluate_reports_intraday_stats(db):
    day = "2026-12-02"
    _fill(db, day, rounds=40, symbols=("SZ300001",), pct=2.0, close=11.0)
    stats = evaluate(db, 30, 8.0, 3, verbose=False)
    assert stats["rounds"] > 0
    assert stats["n"] > 0
    assert stats["mean"] is not None
    assert 0.0 <= stats["down"] <= 1.0
    assert stats["excess"] == pytest.approx(stats["mean"] - stats["rand_mean"], abs=1e-9)


def test_no_candidates_when_all_new(db):
    """全是很新的票 ⇒ 0 只（早盘正当结果）。"""
    day = "2026-12-02"
    _fill(db, day, rounds=12, symbols=("SZ300001",), pct=2.0, close=11.0)
    stats = evaluate(db, 30, 8.0, 3, verbose=False)
    assert stats["n"] == 0
    assert stats["mean"] is None
