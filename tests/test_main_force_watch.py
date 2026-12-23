"""异动追踪观察层（飙升榜前置 + f62 资金确认，同票一行）行为契约。

口径：前置取飙升榜当日首次入榜的沪深 A 股（涨幅 [1%,7%) ∧ 跃升 ≥2000），纯展示；
资金取 `market_extra_cache` 当日 `fund_flow` 快照逐轮差分（增量 ≥ `MF_SURGE_MIN`、
间隔 ≤ `MF_MAX_DELTA_GAP_SEC`、剔近涨停），落 `main_force_surge`（m036）；两阶段
同票合并为一行，近 10 分钟窗口滚动展示。
"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime

import pytest

import scanner.crosssection as cs
import scanner.main_force_watch as mf
from scanner.config import BEIJING_TZ
from scanner.db.migrations import run_migrations

_INITIAL = copy.deepcopy(mf._state)


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute(
        "CREATE TABLE market_extra_cache ("
        " symbol TEXT, date TEXT, data_type TEXT, payload_json TEXT, updated TEXT,"
        " PRIMARY KEY(symbol, data_type, date))"
    )
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE leaderboard_log (date TEXT, time TEXT, source TEXT, symbol_snapshot TEXT)")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL,"
        " high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    now_box = {"now": datetime(2026, 12, 22, 10, 0, 0, tzinfo=BEIJING_TZ)}
    monkeypatch.setattr(mf, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(mf, "now_beijing", lambda: now_box["now"])
    monkeypatch.setattr(mf, "_live_quotes", lambda: {})
    yield now_box


def _put_flow(
    db,
    symbol="SZ300001",
    date="2026-12-22",
    updated="2026-12-22T10:00:00+08:00",
    **kw,
):
    payload = {
        "price": 10.0,
        "percent": 1.0,
        "main_net": 1.0e8,
        "main_pct": 5.0,
        "name": "测试股",
        "amount": 5.0e8,
        "float_cap": 5.0e9,
        "vol_ratio": 1.5,
        "turnover": 3.0,
        "super_net": 6.0e7,
    }
    payload.update(kw)
    db.execute(
        "INSERT OR REPLACE INTO market_extra_cache(symbol, date, data_type, payload_json, updated) VALUES(?,?,?,?,?)",
        (symbol, date, "fund_flow", json.dumps(payload, ensure_ascii=False), updated),
    )
    db.commit()


def _events(db, date="2026-12-22"):
    return mf.load_events(db, date)


def test_first_round_sets_baseline_only(db):
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    assert mf._state["events"] == {}
    block = mf.format_terminal_block()
    assert block.startswith("◆ 异动追踪")
    assert "近10分钟 0 只 · 本轮新触发 0 只" in block
    assert "— ★本轮新触发" not in block


def test_adjacent_surge_records_event_and_persists(db, _reset):
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)

    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)

    assert list(mf._state["events"]) == [("SZ300001", "10:05:00")]
    ev = next(iter(mf._state["events"].values()))
    assert ev["delta"] == 4.0e7
    assert ev["main_net"] == 1.4e8
    block = mf.format_terminal_block()
    assert "近10分钟 1 只 · 本轮新触发 1 只" in block
    assert "★ 资金 10:05:00 SZ300001 测试股 10.00 +1.00%" in block
    assert "增量+4000万 累计+1.40亿 占额5.00%" in block
    assert "信号后 +0.00% 最高 +0.00%" in block

    rows = _events(db)
    assert rows is not None and len(rows) == 1
    assert rows[0]["symbol"] == "SZ300001"
    assert rows[0]["first_time"] == "10:05:00"
    assert rows[0]["delta"] == 4.0e7


def test_new_event_uses_live_quote_as_baseline(db, _reset, monkeypatch):
    """首次异动价取当轮横截面现价（更接近确认时刻）；缺失才回落快照价。"""
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ300001": {"price": 12.0, "percent": 6.0}})
    _put_flow(db, main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["first_price"] == 12.0 and ev["first_percent"] == 6.0
    assert "SZ300001 测试股 12.00 +6.00%" in mf.format_terminal_block()


def test_below_threshold_not_recorded(db, _reset):
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.29e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}
    assert _events(db) == []


def test_outflow_not_recorded(db, _reset):
    _put_flow(db, main_net=1.5e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=9.0e7, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}


def test_long_gap_rebaselines_without_event(db, _reset):
    """东财停更/恢复造成的跨时段累计差额不得当成 5 分钟增量。"""
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T09:30:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 0, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.6e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}

    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=2.0e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    ev = next(iter(mf._state["events"].values()))
    assert ev["delta"] == 4.0e7


def test_st_stock_skipped(db, _reset):
    _put_flow(db, main_net=1.0e8, name="ST测试")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.5e8, name="ST测试", updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}


def test_since_signal_and_peak_tracked(db, _reset, monkeypatch):
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)

    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ300001": {"price": 10.5, "percent": 5.0}})
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_price"] == 10.5 and ev["peak_price"] == 10.5
    assert "信号后 +5.00% 最高 +5.00%" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 7, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ300001": {"price": 10.2, "percent": 2.0}})
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_price"] == 10.2 and ev["peak_price"] == 10.5
    assert "信号后 +2.00% 最高 +5.00%" in mf.format_terminal_block()
    row = _events(db)[0]
    assert row["last_price"] == 10.2 and row["peak_price"] == 10.5


def test_day_rollover_and_restart_hydrate(db, _reset):
    """同日重启：进程内事件从存档恢复；跨日清空重新开始。"""
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1

    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    assert "近10分钟 1 只" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 23, 10, 0, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, date="2026-12-23", main_net=1.0e8, updated="2026-12-23T10:00:00+08:00")
    mf.observe(db)
    assert mf._state["date"] == "2026-12-23"
    assert mf._state["events"] == {}
    assert "近10分钟 0 只" in mf.format_terminal_block()


def test_disabled_skips_observe_and_block(db, monkeypatch):
    monkeypatch.setattr(mf, "MF_ENABLED", False)
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    assert mf._state["events"] == {}
    assert mf.format_terminal_block() == ""


def test_fake_inflow_flags_and_structure_fields(db, _reset):
    """超大单占比/量比/换手进展示；高量比与超大单弱打 ⚠ 事实标注。"""
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(
        db,
        main_net=1.4e8,
        super_net=4.0e7,
        vol_ratio=2.5,
        turnover=12.5,
        updated="2026-12-22T10:05:00+08:00",
    )
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "超大单+29% 量比2.50 换手12.50%" in block
    assert "⚠高量比" in block and "⚠超大单弱" in block


def test_follow_up_main_net_tracked(db, _reset):
    """后续=最新累计主力净额−首次异动时累计：继续流入为正、回吐为负。"""
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert "后续+0万" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.55e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_main_net"] == 1.55e8
    assert "后续+1500万" in mf.format_terminal_block()
    assert _events(db)[0]["last_main_net"] == 1.55e8

    _reset["now"] = datetime(2026, 12, 22, 10, 15, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.2e8, updated="2026-12-22T10:15:00+08:00")
    mf.observe(db)
    assert "后续-2000万" in mf.format_terminal_block()


def test_limit_up_not_recorded(db, _reset):
    """触发时接近涨停（主板 9.5% / 创业板 19%）不记异动。"""
    _put_flow(db, symbol="SZ002197", percent=9.0, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002197", percent=9.6, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}
    assert _events(db) == []

    _put_flow(db, symbol="SZ300001", percent=18.5, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300001", percent=19.2, main_net=1.5e8, updated="2026-12-22T10:06:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}

    _reset["now"] = datetime(2026, 12, 22, 10, 7, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300001", percent=6.0, main_net=2.0e8, updated="2026-12-22T10:07:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ300001", "10:07:00")]


def test_duplicate_symbol_keeps_only_first_event(db, _reset):
    """同一 symbol 当日只留首次异动；其他 symbol 不受影响。"""
    _put_flow(db, symbol="SZ300001", main_net=1.0e8)
    _put_flow(db, symbol="SZ300002", main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300001", main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    _put_flow(db, symbol="SZ300002", main_net=1.4e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ300001", "10:05:00"), ("SZ300002", "10:05:00")]

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300001", main_net=2.0e8, updated="2026-12-22T10:10:00+08:00")
    _put_flow(db, symbol="SZ300002", main_net=1.9e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ300001", "10:05:00"), ("SZ300002", "10:05:00")]
    assert len(_events(db)) == 2
    assert "剔近涨停(≥9.5%/19%) · 同票一行" in mf.format_terminal_block()


def test_restart_hydrate_filters_limit_up_and_duplicates(db, _reset):
    """同日重启恢复存档时剔涨停与重复，并清理不符口径的旧行。"""
    db.execute(
        "INSERT INTO main_force_surge(date,symbol,first_time,name,delta,main_net,first_percent)"
        " VALUES('2026-12-22','SZ002197','10:00:00','证通电子',5e7,1.5e8,9.95),"
        "('2026-12-22','SZ300001','10:01:00','测试甲',4e7,1.4e8,3.0),"
        "('2026-12-22','SZ300001','10:05:00','测试甲',5e7,1.9e8,6.0)"
    )
    db.commit()
    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ300001", "10:01:00")]
    rows = _events(db)
    assert rows is not None and len(rows) == 1
    assert rows[0]["first_time"] == "10:01:00"


def test_display_window_expires_old_events_keeps_archive(db, _reset):
    """近 10 分钟窗口滚动移出展示；存档保留当日全量，同票去重按全日。"""
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert "SZ300001" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 16, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300002", main_net=1.0e8, updated="2026-12-22T10:16:00+08:00")
    mf.observe(db)
    assert "近10分钟 0 只" in mf.format_terminal_block()
    assert "— ★本轮新触发" not in mf.format_terminal_block()
    assert len(_events(db)) == 1

    _reset["now"] = datetime(2026, 12, 22, 10, 21, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300002", main_net=1.4e8, updated="2026-12-22T10:21:00+08:00")
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "近10分钟 1 只" in block
    assert "SZ300002" in block and "SZ300001" not in block
    assert len(_events(db)) == 2

    _reset["now"] = datetime(2026, 12, 22, 10, 26, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ300001", main_net=3.0e8, updated="2026-12-22T10:26:00+08:00")
    mf.observe(db)
    assert len(_events(db)) == 2
    assert "SZ300001" not in mf.format_terminal_block()


def _item(symbol="SZ002086", name="东方海洋", percent=2.38, rank=8, rank_change=2229):
    return {
        "symbol": symbol,
        "name": name,
        "percent": percent,
        "rank": rank,
        "rank_change": rank_change,
    }


def test_prewatch_hit_and_no_repeat(db, _reset):
    """飙升榜前置：首次入榜命中，同票重复入榜不新增。"""
    mf.observe_prewatch(db, [_item()])
    block = mf.format_terminal_block()
    assert "近10分钟 1 只" in block
    assert "前置 10:00:00 SZ002086 东方海洋 +2.38% 榜位8 跃升+2229" in block

    _reset["now"] = datetime(2026, 12, 22, 10, 2, 0, tzinfo=BEIJING_TZ)
    mf.observe_prewatch(db, [_item(percent=3.5, rank_change=3000)])
    assert "近10分钟 1 只" in mf.format_terminal_block()
    assert "+3.50%" not in mf.format_terminal_block()


def test_prewatch_bounds_and_universe_filter(db, _reset):
    """前置阈值边界与非沪深主板/创业板标的过滤。"""
    items = [
        _item(symbol="SZ002086", percent=1.0, rank_change=2000),
        _item(symbol="SZ002415", name="海康威视", percent=6.99, rank_change=2001),
        _item(symbol="SZ002131", name="欧菲光", percent=0.99, rank_change=3000),
        _item(symbol="SZ002642", name="荣联科技", percent=7.0, rank_change=3000),
        _item(symbol="SZ002268", name="卫士通", percent=2.0, rank_change=1999),
        _item(symbol="00700", name="腾讯控股", percent=1.8, rank_change=5930),
        _item(symbol="SZ159516", name="ETF", percent=1.5, rank_change=4399),
        _item(symbol="SH688169", name="石头科技", percent=2.5, rank_change=2916),
        _item(symbol="SZ002001", name="ST测试", percent=3.0, rank_change=4000),
    ]
    mf.observe_prewatch(db, items)
    assert set(mf._state["prewatched"]) == {"SZ002086", "SZ002415"}
    assert "近10分钟 2 只" in mf.format_terminal_block()


def test_prewatch_upgrades_to_fund_event_same_symbol(db, _reset):
    """同票先出前置、资金确认后合并为一行，附前置读数，不重复占行。"""
    mf.observe_prewatch(db, [_item()])
    assert "近10分钟 1 只" in mf.format_terminal_block()
    assert "资金 10:05:00" not in mf.format_terminal_block()

    _put_flow(db, symbol="SZ002086", main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002086", main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "近10分钟 1 只" in block
    assert "资金 10:05:00 SZ002086" in block
    assert "| 前置 10:00:00 +2.38% 榜8 跃升+2229" in block
    assert "前置 10:00:00 SZ002086" not in block
    assert len(_events(db)) == 1


def test_prewatch_window_expiry_and_restart_hydrate(db, _reset):
    """前置窗口过期自动移出；重启从 leaderboard_log 恢复窗口内前置与已见集合。"""
    db.execute(
        "INSERT INTO leaderboard_log(date,time,source,symbol_snapshot) VALUES(?,?,?,?)",
        ("2026-12-22", "10:00:00", "biaosheng", json.dumps([_item()], ensure_ascii=False)),
    )
    db.commit()
    mf.observe_prewatch(db, [_item()])
    _reset["now"] = datetime(2026, 12, 22, 10, 11, 0, tzinfo=BEIJING_TZ)
    mf.observe(db)
    assert "近10分钟 0 只" in mf.format_terminal_block()

    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    mf.observe(db)
    assert "SZ002086" in mf.format_terminal_block()
    mf.observe_prewatch(db, [_item(percent=3.5, rank_change=3000)])
    assert "近10分钟 1 只" in mf.format_terminal_block()
    assert "+3.50%" not in mf.format_terminal_block()


def test_crosssection_latest_quotes_returns_copy(monkeypatch):
    """横截面层提供的当轮报价读取口：空缓冲返回 {}，有快照返回拷贝。"""
    cs._ring.clear()
    assert cs.latest_quotes() == {}
    cs._ring.append({"ts": 1.0, "symbols": {"SZ300001": {"price": 10.0}}})
    quotes = cs.latest_quotes()
    assert quotes == {"SZ300001": {"price": 10.0}}
    quotes["SZ300001"]["price"] = 99.0
    assert cs.latest_quotes()["SZ300001"]["price"] == 10.0
    cs._ring.clear()
