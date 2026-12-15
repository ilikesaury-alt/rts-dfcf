"""洗盘池候选源（`scanner/mbl_wash_pool.py`）与接入 observe 的行为。

背景：判据①命中日的实测涨幅中位 -1%、0% 涨停 ⇒ 目标票在涨停前从未涨停，
进不了涨停池，导致「待启动」档长期为 0。洗盘池从本地 daily_kline 直接筛
T-2/T-1 满足判据的主板票，让判据①能在涨停前命中。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

import scanner.mainboard_launch_watch as mb
import scanner.mbl_wash_pool as mw
from scanner.config import BEIJING_TZ


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    mw.reset_for_tests()
    yield
    mw.reset_for_tests()


def _db(bars: dict[str, list[tuple[str, float]]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    for sym, rows in bars.items():
        for d, pct in rows:
            conn.execute(
                "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sym, None, d, 10.0, 10.0, 10.2, 9.8, 1e6, pct, 1),
            )
    conn.commit()
    return conn


def test_build_wash_pool_picks_wash_settle(monkeypatch):
    """T-2 大跌 ≤-7% 且 T-1 企稳 >-8% 的主板票入选；创业板/不满足的排除。"""
    monkeypatch.setattr(mw, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    # 2026-12-15 周二 → 最近交易日 [15,14,11]；T-1=14, T-2=11；earliest_settle=11
    db = _db(
        {
            "SH600001": [("2026-12-10", 1.0), ("2026-12-11", -8.5), ("2026-12-14", -1.0)],  # 命中
            "SZ000001": [("2026-12-10", 1.0), ("2026-12-11", -9.0), ("2026-12-14", -9.0)],  # T-1 连续杀跌
            "SZ300001": [("2026-12-10", 1.0), ("2026-12-11", -8.5), ("2026-12-14", -1.0)],  # 创业板
        }
    )
    monkeypatch.setattr(mw, "_default_mainboard_filter", lambda: mb._is_mainboard)
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert set(pool or {}) == {"SH600001"}
    assert pool["SH600001"]["wash_pct"] == -8.5
    assert pool["SH600001"]["settle_pct"] == -1.0


def test_build_wash_pool_rejects_stale_signal(monkeypatch):
    """补数滞后：T-1 距今超过 max_age 个交易日 ⇒ 陈旧信号，返回 None（退回涨停池）。"""
    monkeypatch.setattr(mw, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    db = _db({"SH600001": [("2026-12-01", -8.5), ("2026-12-02", -1.0)]})
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert pool is None


def test_build_wash_pool_empty_db_is_none(monkeypatch):
    """本地库没有主板票 ⇒ None（不是合法空池 {}），调用方退回涨停池。"""
    monkeypatch.setattr(mw, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    db = _db({})
    try:
        assert mw.build_wash_pool(db, end="2026-12-15") is None
    finally:
        db.close()


def test_wash_pool_caches_per_day(monkeypatch):
    """同一天内 `wash_pool()` 只算一次（盘中零重复读库）。"""
    monkeypatch.setattr(mw, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    calls: list[int] = []

    def _fake(conn):
        calls.append(1)
        return {"SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5}}

    monkeypatch.setattr(mw, "build_wash_pool", _fake)
    db = _db({})
    try:
        assert mw.wash_pool(db) is not None
        assert mw.wash_pool(db) is not None
    finally:
        db.close()
    assert len(calls) == 1


def test_observe_uses_wash_pool_when_ready(monkeypatch):
    """洗盘池就绪后 observe 样本来自洗盘池，块头标出来源域。"""
    monkeypatch.setattr(mb, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(mb.mbl_wash_pool, "wash_pool", lambda conn: {
        "SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5, "settle_date": "2026-12-14", "settle_pct": -1.0}
    })

    bars = [
        {"date": "2026-12-08", "open": 11.0, "high": 11.2, "low": 10.8, "close": 11.0, "percent": 1.0, "volume": 1e6},
        {"date": "2026-12-09", "open": 11.0, "high": 11.2, "low": 10.8, "close": 11.0, "percent": 1.0, "volume": 1e6},
        {"date": "2026-12-10", "open": 11.0, "high": 11.2, "low": 10.8, "close": 11.0, "percent": 1.0, "volume": 1e6},
        {"date": "2026-12-11", "open": 10.2, "high": 10.3, "low": 10.0, "close": 10.1, "percent": -8.2, "volume": 1e6},
        {"date": "2026-12-14", "open": 10.1, "high": 10.3, "low": 10.0, "close": 10.2, "percent": 1.0, "volume": 1e6},
    ]

    class _Adapter:
        def fetch_kline(self, symbol, days=15):
            return bars

    db = _db({})
    db.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    db.execute(
        "INSERT INTO market_extra_cache VALUES (?,?,?,?)",
        ("SH600001", "fund_flow", "2026-12-15", '{"name": "测试票", "price": 10.2, "percent": 1.0, "main_net": 5e6}'),
    )
    db.commit()

    monkeypatch.setattr(mb, "_state", {
        "date": "", "time": "", "rows": [], "forms": [], "candidates": 0,
        "checked": 0, "missing": 0, "flow_missing": 0, "source": "",
    })
    mb._kline_cache.clear()
    try:
        mb.observe(db, _Adapter(), board_items=None)
    finally:
        db.close()

    assert mb._state["source"].startswith("洗盘池")
    assert mb._state["candidates"] == 1
    block = mb.format_terminal_block()
    assert "洗盘池" in block


def test_observe_registers_wash_codes_for_fund_flow(monkeypatch):
    """洗盘票多不在榜上 ⇒ observe 必须把它们注册进资金流取数域，否则无实时价。"""
    monkeypatch.setattr(mb, "now_beijing", lambda: datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ))
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(mb.mbl_wash_pool, "wash_pool", lambda conn: {
        "SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5, "settle_date": "2026-12-14", "settle_pct": -1.0},
        "SH600002": {"wash_date": "2026-12-11", "wash_pct": -9.0, "settle_date": "2026-12-14", "settle_pct": -2.0},
    })
    registered: list[str] = []
    monkeypatch.setattr(mb, "register_fund_flow_codes", lambda codes: registered.extend(codes))

    class _Adapter:
        def fetch_kline(self, symbol, days=15):
            return []  # 全部 K 线缺失，observe 早退前仍已注册

    db = _db({})
    db.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    db.commit()
    monkeypatch.setattr(mb, "_state", {
        "date": "", "time": "", "rows": [], "forms": [], "candidates": 0,
        "checked": 0, "missing": 0, "flow_missing": 0, "source": "",
    })
    mb._kline_cache.clear()
    try:
        mb.observe(db, _Adapter(), board_items=None)
    finally:
        db.close()

    assert set(registered) == {"SH600001", "SH600002"}
