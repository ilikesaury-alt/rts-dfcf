"""主板连扳启动点观察区：只展示、不写库、不读次日标签。"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime

import pytest

import scanner.mainboard_launch_watch as mb
from scanner.config import BEIJING_TZ
from scanner.db.migrations import run_migrations

_INITIAL = copy.deepcopy(mb._state)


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


class _Adapter:
    def __init__(self, bars):
        self.bars = bars

    def fetch_kline(self, symbol, days=15):
        return self.bars


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    mb._state.clear()
    mb._state.update(copy.deepcopy(_INITIAL))
    mb._kline_cache.clear()
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(
        mb,
        "now_beijing",
        lambda: datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ),
    )
    yield
    mb._kline_cache.clear()


def _bars():
    # 强启动 11/18 12.43 → 11/25 假破位 12.62 守住 → 11/26 当日反包 13.88
    return [
        {"date": "2026-11-18", "open": 11.31, "high": 12.43, "low": 11.13, "close": 12.43, "percent": 10.0, "volume": 7.6e7},
        {"date": "2026-11-19", "open": 12.98, "high": 13.5, "low": 12.59, "close": 13.03, "percent": 4.83, "volume": 1.7e8},
        {"date": "2026-11-24", "open": 13.35, "high": 14.41, "low": 13.16, "close": 13.86, "percent": 3.82, "volume": 2.0e8},
        {"date": "2026-11-25", "open": 13.38, "high": 13.38, "low": 12.57, "close": 12.62, "percent": -8.95, "volume": 1.36e8},
    ]


def test_observe_emits_start_point_from_board_mainboard(db):
    db.execute(
        "INSERT INTO market_extra_cache(symbol,data_type,date,payload_json) VALUES(?,?,?,?)",
        (
            "SZ000158",
            "fund_flow",
            "2026-11-26",
            json.dumps({"price": 13.88, "percent": 9.98, "main_net": 537140580.0, "name": "常山北明"}),
        ),
    )
    db.commit()
    adapter = _Adapter(_bars())
    board = [{"symbol": "SZ000158", "name": "常山北明", "percent": 9.98, "current": 13.88, "rank_change": 35728}]

    mb.observe(db, adapter, board)

    assert mb._state["checked"] == 1
    assert len(mb._state["rows"]) == 1
    row = mb._state["rows"][0]
    assert row["symbol"] == "SZ000158"
    assert "反包启动" in row["profile"]
    assert "主力+5.37亿" in row["profile"]

    block = mb.format_terminal_block()
    assert "◆ 主板连扳启动点" in block
    assert "— 启动点（反包形态·未连扳）" in block
    assert "SZ000158" in block

    payload = mb.snapshot_payload()
    assert payload["enabled"] is True
    assert payload["rows"][0]["symbol"] == "SZ000158"


def test_non_mainboard_and_st_are_excluded(db):
    board = [
        {"symbol": "SZ300001", "name": "创业板", "percent": 10.0},
        {"symbol": "SZ000001", "name": "ST平安", "percent": 10.0},
    ]
    mb.observe(db, _Adapter(_bars()), board)
    assert mb._state["rows"] == []


def test_zero_hit_still_leaves_a_trace(db):
    """命中 0 时必须留一行痕迹：否则「没跑」与「跑了没命中」在终端无法区分。"""
    # 有主板榜票、K 线拿得到，但形态不成立（无强启动日）⇒ checked=1、rows=0。
    flat = [
        {"date": f"2026-11-{d:02d}", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "percent": 0.5, "volume": 1e6}
        for d in (18, 19, 20, 21)
    ]
    board = [{"symbol": "SZ000158", "name": "常山北明", "percent": 1.0, "current": 10.1}]
    mb.observe(db, _Adapter(flat), board)

    assert mb._state["checked"] == 1
    assert mb._state["rows"] == []
    block = mb.format_terminal_block()
    assert block.startswith("◆ 主板连扳启动点")
    assert "检查 1 只主板榜票" in block
    assert "命中 0 只" in block
    # 不得出现段标题（空段会污染 `—` 段解析，且段标题后必须有行）。
    assert "— 启动点" not in block


def test_no_mainboard_candidates_prints_nothing(db):
    """飙升榜没有主板票 ⇒ 检查数归零、整块不打印（避免空噪音）。"""
    board = [{"symbol": "SZ300001", "name": "创业板", "percent": 10.0}]
    mb.observe(db, _Adapter(_bars()), board)
    assert mb._state["checked"] == 0
    assert mb.format_terminal_block() == ""
