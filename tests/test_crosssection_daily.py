"""横截面日级候选组（R4 实验）的展示层守卫。

不进主链路信号/飞书；不能读 next_day_pct；默认值来自 config 单源。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.config import CS_DAILY_CUTOFF, CS_DAILY_MIN_APPEARANCES, CS_DAILY_TOP_N
from scanner.crosssection_daily import (
    active_session,
    hydrate_features,
    is_daily_r6,
    is_r4,
    select_daily,
    select_r4,
)
from scanner.db.migrations import run_migrations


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


def _insert(conn, day, seq, symbol, *, pct=0.999, percent=1.0, net=8e6):
    conn.execute(
        "INSERT OR REPLACE INTO crosssection_signal"
        "(date,round_seq,symbol,name,price,percent,speed_1,speed_3,speed_5,"
        "amount_surge,vol_ratio,pct_rank,main_net,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (day, seq, symbol, "票", 10.0, percent, 0.5, 0.5, 0.5, 2.0, 2.0, pct, net, "t"),
    )


def test_active_session_switches_at_pm_start():
    assert active_session(102959) == "morning"
    assert active_session(130000) == "afternoon"
    assert active_session(143500) == "afternoon"


def test_hydrate_features_stops_at_daily_cutoff(db):
    day = "2026-12-02"
    _insert(db, day, 103000, "SZ300001")
    _insert(db, day, 143000, "SZ300001")
    db.commit()

    feats = hydrate_features(db, day)
    assert feats["SZ300001"]["appearances"] == 1
    assert CS_DAILY_CUTOFF >= 103000


def test_hydrate_features_supports_pm_window(db):
    day = "2026-12-02"
    for seq in (103000, 133000, 143000, 150000):
        _insert(db, day, seq, "SZ300001")
    db.commit()

    feats = hydrate_features(db, day, start=130000, cutoff=143000)
    assert feats["SZ300001"]["appearances"] == 2


def test_daily_r6_filters_on_first_entry_snapshot(db):
    day = "2026-12-02"
    _insert(db, day, 95900, "SZ300001", pct=0.985, percent=4.0, net=5e6)
    _insert(db, day, 100200, "SZ300002", pct=0.999, percent=8.0, net=6e6)  # 追高淘汰
    _insert(db, day, 103000, "SZ300003", pct=0.999, percent=4.0, net=6e6)  # 非早盘首进
    db.commit()

    feats = hydrate_features(db, day)
    assert is_daily_r6(feats["SZ300001"])
    assert not is_daily_r6(feats["SZ300002"])
    assert not is_daily_r6(feats["SZ300003"])
    picked = select_daily(feats)
    assert [r["symbol"] for r in picked] == ["SZ300001"]
    assert picked[0]["percent"] == pytest.approx(4.0)  # 行内为首进快照


def test_select_r4_uses_top_n_and_stable_order(db):
    day = "2026-12-02"
    # 六只都过 R4；同轮次下按最高分位排序，且最多 CS_DAILY_TOP_N 只。
    pcts = {
        "SZ300001": 0.995,
        "SZ300002": 0.999,
        "SZ300003": 0.999,
        "SZ300004": 0.998,
        "SZ300005": 0.998,
        "SZ300006": 0.997,
    }
    for i in range(1, CS_DAILY_MIN_APPEARANCES + 1):
        seq = 100000 + i * 100
        for sym, pct in pcts.items():
            _insert(db, day, seq, sym, pct=pct)
    _insert(db, day, 101000, "SZ300007", pct=0.5, percent=12.0, net=-1.0)  # 全不达标
    db.commit()

    feats = hydrate_features(db, day)
    assert all(is_r4(feats[s]) for s in pcts)
    assert not is_r4(feats["SZ300007"])
    picked = select_r4(feats)
    assert len(picked) == CS_DAILY_TOP_N
    assert [r["symbol"] for r in picked] == [
        "SZ300002", "SZ300003", "SZ300004", "SZ300005", "SZ300006"
    ][:CS_DAILY_TOP_N]
