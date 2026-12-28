"""主力异动追踪（2026-12-23 第二版）行为契约。

口径：沪深主板且 T-1 启动画像 matched（创业板排除）；f62 主力净额相邻快照增量 ≥ 绝对下限且过两个相对下限；
累计主力净额 > 0；超大单占比门（量比仅标注）；剔近涨停与 ST；同票一行；
连续 2 档正增量确认；前 2 交易日超大单净流入先验；日内位置 <80%；
当日触发全量保留；次日处置给持有/离场提示；结果回填次日 OHLC/离场规则/收益。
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

_INITIAL = copy.deepcopy(mf._empty_state())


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

    def _fake_symbol_profile(conn, sym, end=None, *, limit_pct=None):
        if not sym.startswith(("SH60", "SZ00")):
            return None
        return {"matched": True, "ret20": 0.127, "ma20_dev": 0.041, "form": "E", "zt10": 1}

    monkeypatch.setattr(mf.mbl_launch_pool, "symbol_profile", _fake_symbol_profile)
    yield now_box


def _write_flow(db, symbol, date, updated, payload):
    db.execute(
        "INSERT OR REPLACE INTO market_extra_cache(symbol, date, data_type, payload_json, updated) VALUES(?,?,?,?,?)",
        (symbol, date, "fund_flow", json.dumps(payload, ensure_ascii=False), updated),
    )


def _seed_prior_cache(db, symbol, date, super_net=1.2e8):
    """给 symbol 的 date 之前 MF_PRIOR_DAYS 个交易日写正超大单快照。"""
    for d in mf._prior_trading_days(date, mf.MF_PRIOR_DAYS):
        _write_flow(
            db,
            symbol,
            d,
            f"{d}T15:00:00+08:00",
            {"name": "历史", "main_net": 1.0e8, "super_net": super_net, "price": 10.0, "percent": 0.0},
        )
    db.commit()


def _put_flow(
    db,
    symbol="SZ000001",
    date="2026-12-22",
    updated="2026-12-22T10:00:00+08:00",
    prior_super=1.2e8,
    **kw,
):
    payload = {
        "price": 10.0,
        "percent": 4.0,
        "main_net": 1.0e8,
        "main_pct": 5.0,
        "name": "测试股",
        "amount": 5.0e8,
        "float_cap": 5.0e9,
        "vol_ratio": 1.5,
        "turnover": 3.0,
        "super_net": 1.2e8,
    }
    payload.update(kw)
    _write_flow(db, symbol, date, updated, payload)
    if prior_super is not None:
        for d in mf._prior_trading_days(date, mf.MF_PRIOR_DAYS):
            hist = {**payload, "main_net": 1.0e8, "super_net": prior_super, "price": 10.0, "percent": 0.0}
            _write_flow(db, symbol, d, f"{d}T15:00:00+08:00", hist)
    db.commit()


def _events(db, date="2026-12-22"):
    return mf.load_events(db, date)


def _trigger(db, now_box, **kw):
    """10:00 基准 0.9 亿 → 10:04 正增量 1000 万（streak=1）→ 10:05 正增量 5000 万触发（streak=2）。"""
    now_box["now"] = datetime(2026, 12, 22, 10, 0, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, **(kw | {"main_net": 0.9e8, "updated": "2026-12-22T10:00:00+08:00"}))
    mf.observe(db)
    now_box["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, **(kw | {"main_net": 1.0e8, "updated": "2026-12-22T10:04:00+08:00"}))
    mf.observe(db)
    now_box["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, **(kw | {"main_net": 1.5e8, "updated": "2026-12-22T10:05:00+08:00"}))
    mf.observe(db)


def test_first_round_sets_baseline_only(db):
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    assert mf._state["events"] == {}
    block = mf.format_terminal_block()
    assert block.startswith("  — 主力异动（f62 增量）· ")
    assert "◆" not in block
    assert "今日触发 0 只 · 本轮新触发 0 只" in block
    assert "— ★本轮新触发" not in block


def test_main_block_shows_round_status_without_trigger_or_next_day(db):
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    assert mf._state["events"] == {}
    block = mf.format_main_block()
    assert block.startswith("◆ 主力异动 · 10:00:00 | 今日无触发 · 昨日信号 0 只")
    assert "本轮未通过（最接近 1 只）：" in block
    assert (
        "1. SZ000001 测试股 +4.00% 累计+1.00亿 超大单+120% 画像内"
        " | 未通过：等待下一档增量基准"
    ) in block


def test_main_block_reports_empty_snapshot(db):
    mf.observe(db)
    block = mf.format_main_block()
    assert "今日无触发" in block
    assert "本轮快照为空（f62 未取到或未刷新）" in block


def test_main_block_reports_static_gate_reason(db):
    _put_flow(db, main_net=1.0e8, percent=1.0)
    mf.observe(db)
    block = mf.format_main_block()
    assert (
        "1. SZ000001 测试股 +1.00% 累计+1.00亿 超大单+120%"
        " | 未通过：涨幅+1.00%<3%"
    ) in block


def test_main_block_surfaces_flow_warning(db, monkeypatch):
    import scanner.market_extra as me

    monkeypatch.setattr(me, "fund_flow_warning", lambda: "个股资金流获取失败（ConnectionError: reset）")
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    block = mf.format_main_block()
    assert "    [!] 个股资金流获取失败（ConnectionError: reset）" in block


def test_adjacent_surge_records_event_and_persists(db, _reset):
    _put_flow(db, main_net=0.9e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}, "单档正增量不触发（需连续 2 档）"
    assert "未通过：Δ+1000万<3000万；连续档1/2" in mf.format_main_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)

    assert list(mf._state["events"]) == [("SZ000001", "10:05:00")]
    ev = next(iter(mf._state["events"].values()))
    assert ev["delta"] == 5.0e7
    assert ev["main_net"] == 1.5e8
    assert ev["prior_super_sum"] == pytest.approx(2.4e8)
    assert ev["super_sum_3d"] == pytest.approx(3.6e8)
    block = mf.format_terminal_block()
    assert "今日触发 1 只 · 本轮新触发 1 只" in block
    assert "★ 10:05:00 SZ000001 测试股 10.00 +4.00%" in block
    assert "Δ+5000万 占流通1.00% 占额10.00% 累计+1.50亿 后续+0万" in block
    assert "信号后 +0.00% 最高 +0.00%" in block
    assert "流通50亿·50-120亿" in block
    assert "3日超大单+3.60亿·>2亿" in block

    rows = _events(db)
    assert rows is not None and len(rows) == 1
    assert rows[0]["symbol"] == "SZ000001"
    assert rows[0]["first_time"] == "10:05:00"
    assert rows[0]["delta"] == 5.0e7


def test_new_event_uses_live_quote_as_baseline(db, _reset, monkeypatch):
    """首次异动价取当轮横截面现价（更接近确认时刻）；缺失才回落快照价。"""
    _put_flow(db, main_net=0.9e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ000001": {"price": 12.0, "percent": 6.0}})
    _put_flow(db, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["first_price"] == 12.0 and ev["first_percent"] == 6.0
    assert "SZ000001 测试股 12.00 +6.00%" in mf.format_terminal_block()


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
    """东财停更/恢复造成的跨时段累计差额不得当成 5 分钟增量；连续档同步清零。"""
    _put_flow(db, main_net=1.0e8, super_net=1.5e8, updated="2026-12-22T09:30:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 0, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.6e8, super_net=1.5e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}

    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=2.05e8, super_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}, "重设基准后第一档正增量只记 streak=1"

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=2.55e8, super_net=1.5e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    ev = next(iter(mf._state["events"].values()))
    assert ev["delta"] == 5.0e7


def test_st_stock_skipped(db, _reset):
    _put_flow(db, main_net=1.0e8, name="ST测试")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.5e8, name="ST测试", updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}


def test_since_signal_and_peak_tracked(db, _reset, monkeypatch):
    _trigger(db, _reset)
    assert len(mf._state["events"]) == 1

    ev = next(iter(mf._state["events"].values()))
    assert ev["delta"] == 5.0e7

    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ000001": {"price": 10.5, "percent": 5.0}})
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_price"] == 10.5 and ev["peak_price"] == 10.5
    assert "信号后 +5.00% 最高 +5.00%" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 7, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mf, "_live_quotes", lambda: {"SZ000001": {"price": 10.2, "percent": 2.0}})
    mf.observe(db)
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_price"] == 10.2 and ev["peak_price"] == 10.5
    assert "信号后 +2.00% 最高 +5.00%" in mf.format_terminal_block()
    row = _events(db)[0]
    assert row["last_price"] == 10.2 and row["peak_price"] == 10.5


def test_day_rollover_and_restart_hydrate(db, _reset):
    """同日重启：进程内事件从存档恢复；跨日清空重新开始。"""
    _put_flow(db, main_net=0.9e8, updated="2026-12-22T10:00:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1

    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    assert "今日触发 1 只" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 23, 10, 0, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, date="2026-12-23", main_net=1.0e8, updated="2026-12-23T10:00:00+08:00")
    mf.observe(db)
    assert mf._state["date"] == "2026-12-23"
    assert mf._state["events"] == {}
    assert "今日触发 0 只" in mf.format_terminal_block()


def test_disabled_skips_observe_and_block(db, monkeypatch):
    monkeypatch.setattr(mf, "MF_ENABLED", False)
    _put_flow(db, main_net=1.0e8)
    mf.observe(db)
    assert mf._state["events"] == {}
    assert mf.format_terminal_block() == ""


def test_relative_thresholds_and_cumulative_gate(db, _reset):
    """相对下限（占流通/占额）、累计 <= 0、非主板/创业板均不记事件。"""
    # 占流通 0.05% < 0.10%
    _trigger(db, _reset, symbol="SZ000002", float_cap=1.0e11)
    assert ("SZ000002", "10:05:00") not in mf._state["events"]

    # 占额 0.50% < 1.00%
    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _trigger(db, _reset, symbol="SZ000003", amount=1.0e10)
    assert ("SZ000003", "10:05:00") not in mf._state["events"]

    # 累计主力净额仍为负（单笔反抽）
    _put_flow(db, symbol="SZ000004", main_net=-1.4e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 14, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000004", main_net=-1.1e8, updated="2026-12-22T10:14:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 15, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000004", main_net=-0.8e8, updated="2026-12-22T10:15:00+08:00")
    mf.observe(db)
    assert all(s != "SZ000004" for s, _ in mf._state["events"])

    # 科创板不入池
    _trigger(db, _reset, symbol="SH688001")
    assert all(s != "SH688001" for s, _ in mf._state["events"])

    # 主板可入池
    _trigger(db, _reset, symbol="SZ002086", name="东方海洋")
    assert ("SZ002086", "10:05:00") in mf._state["events"]


def test_vol_flag_label_and_super_ratio_gate(db, _reset):
    """高量比只标 ⚠ 不剔除；超大单/主力 <0.5 排除；缺 super_net fail-open。"""
    _trigger(db, _reset, symbol="SZ002011", vol_ratio=2.5)
    assert ("SZ002011", "10:05:00") in mf._state["events"]
    assert "⚠高量比" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _trigger(db, _reset, symbol="SZ002012", super_net=4.0e7)
    assert ("SZ002012", "10:05:00") not in mf._state["events"]

    _reset["now"] = datetime(2026, 12, 22, 10, 20, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002013", main_net=0.9e8, super_net=None, updated="2026-12-22T10:20:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 24, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002013", main_net=1.0e8, super_net=None, updated="2026-12-22T10:24:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 25, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002013", main_net=1.5e8, super_net=None, updated="2026-12-22T10:25:00+08:00")
    mf.observe(db)
    assert ("SZ002013", "10:25:00") in mf._state["events"]


def test_follow_up_main_net_tracked(db, _reset):
    """后续=最新累计主力净额−首次异动时累计：继续流入为正、回吐为负。"""
    _trigger(db, _reset)
    assert "后续+0万" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.65e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    assert len(mf._state["events"]) == 1
    ev = next(iter(mf._state["events"].values()))
    assert ev["last_main_net"] == 1.65e8
    assert "后续+1500万" in mf.format_terminal_block()
    assert _events(db)[0]["last_main_net"] == 1.65e8

    _reset["now"] = datetime(2026, 12, 22, 10, 15, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, main_net=1.3e8, updated="2026-12-22T10:15:00+08:00")
    mf.observe(db)
    assert "后续-2000万" in mf.format_terminal_block()


def test_limit_up_not_recorded(db, _reset):
    """触发时接近涨停（主板 9% / 创业板 18%）不记异动。"""
    _put_flow(db, symbol="SZ002197", percent=9.0, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002197", percent=9.6, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}
    assert _events(db) == []

    _put_flow(db, symbol="SZ000001", percent=18.5, main_net=1.0e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", percent=19.2, main_net=1.5e8, updated="2026-12-22T10:06:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}

    _reset["now"] = datetime(2026, 12, 22, 10, 7, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", percent=6.0, main_net=2.0e8, updated="2026-12-22T10:07:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ000001", "10:07:00")]


def test_duplicate_symbol_keeps_only_first_event(db, _reset):
    """同一 symbol 当日只留首次异动；其他 symbol 不受影响。"""
    _put_flow(db, symbol="SZ000001", main_net=0.9e8)
    _put_flow(db, symbol="SZ000002", main_net=0.9e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    _put_flow(db, symbol="SZ000002", main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    _put_flow(db, symbol="SZ000002", main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ000001", "10:05:00"), ("SZ000002", "10:05:00")]

    _reset["now"] = datetime(2026, 12, 22, 10, 10, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=2.0e8, updated="2026-12-22T10:10:00+08:00")
    _put_flow(db, symbol="SZ000002", main_net=1.9e8, updated="2026-12-22T10:10:00+08:00")
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ000001", "10:05:00"), ("SZ000002", "10:05:00")]
    assert len(_events(db)) == 2
    assert "剔近涨停(≥9%/18%)" in mf.format_terminal_block()


def test_restart_hydrate_filters_limit_up_and_duplicates(db, _reset):
    """同日重启恢复存档时剔涨停与重复，并清理不符口径的旧行。"""
    _seed_prior_cache(db, "SZ000001", "2026-12-22")
    db.execute(
        "INSERT INTO main_force_surge(date,symbol,first_time,name,delta,main_net,first_percent)"
        " VALUES('2026-12-22','SZ002197','10:00:00','证通电子',5e7,1.5e8,9.95),"
        "('2026-12-22','SZ000001','10:01:00','测试甲',5e7,1.5e8,3.0),"
        "('2026-12-22','SZ000001','10:05:00','测试甲',6e7,1.9e8,6.0)"
    )
    db.commit()
    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    mf.observe(db)
    assert list(mf._state["events"]) == [("SZ000001", "10:01:00")]
    rows = _events(db)
    assert rows is not None and len(rows) == 1
    assert rows[0]["first_time"] == "10:01:00"


def test_events_persist_all_day_and_new_first(db, _reset):
    """当日触发不再 10 分钟消失；新触发置顶；存档保留。"""
    _put_flow(db, symbol="SZ000001", main_net=0.9e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "SZ000001" in block

    _reset["now"] = datetime(2026, 12, 22, 10, 16, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000002", main_net=0.9e8, updated="2026-12-22T10:16:00+08:00")
    mf.observe(db)
    assert "SZ000001" in mf.format_terminal_block()

    _reset["now"] = datetime(2026, 12, 22, 10, 20, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000002", main_net=1.0e8, updated="2026-12-22T10:20:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 21, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000002", main_net=1.5e8, updated="2026-12-22T10:21:00+08:00")
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "今日触发 2 只 · 本轮新触发 1 只" in block
    s1 = block.index("SZ000001")
    s2 = block.index("SZ000002")
    assert s2 < s1, "新触发应置顶"
    assert len(_events(db)) == 2

    _reset["now"] = datetime(2026, 12, 22, 10, 26, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ000001", main_net=3.0e8, updated="2026-12-22T10:26:00+08:00")
    mf.observe(db)
    assert len(_events(db)) == 2
    assert "SZ000001" in mf.format_terminal_block()


def _item(symbol="SZ002086", name="东方海洋", percent=2.38, rank=8, rank_change=2229):
    return {
        "symbol": symbol,
        "name": name,
        "percent": percent,
        "rank": rank,
        "rank_change": rank_change,
    }


def test_prewatch_hit_recorded_but_not_standalone(db, _reset):
    """前置默认不单独占展示位，只作为同票资金确认行的附注。"""
    mf.observe_prewatch(db, [_item()])
    block = mf.format_terminal_block()
    assert "今日触发 0 只" in block
    assert "SZ002086" not in block
    assert "SZ002086" in mf._state["prewatched"]

    _reset["now"] = datetime(2026, 12, 22, 10, 2, 0, tzinfo=BEIJING_TZ)
    mf.observe_prewatch(db, [_item(percent=3.5, rank_change=3000)])
    assert "SZ002086" not in mf.format_terminal_block()
    assert mf._state["prewatched"]["SZ002086"]["percent"] == 2.38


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
    assert "今日触发 0 只" in mf.format_terminal_block()


def test_prewatch_upgrades_to_fund_event_same_symbol(db, _reset):
    """同票先出前置、资金确认后合并为一行，附前置读数，不重复占行。"""
    mf.observe_prewatch(db, [_item()])
    assert "SZ002086" not in mf.format_terminal_block()

    _put_flow(db, symbol="SZ002086", main_net=0.9e8, name="东方海洋")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002086", main_net=1.0e8, name="东方海洋", updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002086", main_net=1.5e8, name="东方海洋", updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    block = mf.format_terminal_block()
    assert "今日触发 1 只" in block
    assert "10:05:00 SZ002086 东方海洋" in block
    assert "| 前置 10:00:00 +2.38% 榜8 跃升+2229" in block
    assert "前置 10:00:00 SZ002086" not in block
    assert len(_events(db)) == 1


def test_prewatch_restart_hydrate(db, _reset):
    """重启从 leaderboard_log 恢复前置与已见集合。"""
    db.execute(
        "INSERT INTO leaderboard_log(date,time,source,symbol_snapshot) VALUES(?,?,?,?)",
        ("2026-12-22", "10:00:00", "biaosheng", json.dumps([_item()], ensure_ascii=False)),
    )
    db.commit()
    mf._state.clear()
    mf._state.update(copy.deepcopy(_INITIAL))
    mf.observe(db)
    assert "SZ002086" in mf._state["prewatched"]
    mf.observe_prewatch(db, [_item(percent=3.5, rank_change=3000)])
    assert mf._state["prewatched"]["SZ002086"]["percent"] == 2.38


class _QuoteAdapter:
    def __init__(self, quotes):
        self.quotes = quotes

    def fetch_hot_quotes_batch(self, symbols):
        return {s: self.quotes[s] for s in symbols if s in self.quotes}


def _seed_event(db, date="2026-12-21", symbol="SZ002086", first_price=10.0, last_price=10.2, name="东方海洋"):
    _seed_prior_cache(db, symbol, date)
    db.execute(
        "INSERT INTO main_force_surge(date,symbol,first_time,name,delta,main_net,first_percent,"
        "first_price,last_price,last_seen)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (date, symbol, "10:05:00", name, 5e7, 1.5e8, 4.0, first_price, last_price, f"{date} 14:57:00"),
    )
    db.commit()


def test_next_day_pending_then_1000_decision(db, _reset):
    """次日处置：10:00 前待判；10:00 涨停→持有、未涨停→离场；判定后当日固定。"""
    _seed_event(db, symbol="SZ002086", first_price=10.0, last_price=10.2)
    _seed_event(db, symbol="SZ000001", first_price=10.0, last_price=10.2, name="测试股")
    now_box = _reset
    adapter = _QuoteAdapter(
        {
            "SZ002086": {"current": 11.22, "percent": 10.0, "open": 10.5, "high": 11.22, "last_close": 10.2},
            "SZ000001": {"current": 9.6, "percent": -5.88, "open": 9.9, "high": 10.0, "last_close": 10.2},
        }
    )
    now_box["now"] = datetime(2026, 12, 22, 9, 40, 0, tzinfo=BEIJING_TZ)
    mf.observe(db, adapter=adapter)
    block = mf.format_next_day_block()
    assert "待10:00判定" in block
    rows = {r["symbol"]: r for r in mf.load_events(db, "2026-12-21")}
    assert rows["SZ002086"]["hint"] is None

    now_box["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    mf.observe(db, adapter=adapter)
    block = mf.format_next_day_block()
    assert "SZ002086 东方海洋" in block and "涨停·持有@11.22" in block
    assert "SZ000001 测试股" in block and "未涨停·离场@9.60" in block
    rows = {r["symbol"]: r for r in mf.load_events(db, "2026-12-21")}
    assert rows["SZ002086"]["hint"] == "持有" and rows["SZ002086"]["exit_price"] is None
    assert rows["SZ002086"]["exit_rule"] == "10:00涨停持有"
    assert rows["SZ000001"]["hint"] == "离场" and rows["SZ000001"]["hint_price"] == 9.6
    assert rows["SZ000001"]["exit_rule"] == "10:00未涨停离场"
    assert rows["SZ000001"]["exit_ret_pct"] == pytest.approx(-4.0)

    now_box["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    mf.observe(db, adapter=adapter)
    rows = {r["symbol"]: r for r in mf.load_events(db, "2026-12-21")}
    assert rows["SZ002086"]["hint"] == "持有" and rows["SZ002086"]["hint_at"].startswith("2026-12-22 10:05:00")
    assert rows["SZ000001"]["hint"] == "离场" and rows["SZ000001"]["hint_price"] == 9.6


def test_next_day_not_limit_exit(db, _reset):
    """10:00 未在涨停价 → 离场。"""
    _seed_event(db, symbol="SZ002086", first_price=10.0, last_price=10.2)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    quotes = {
        "SZ002086": {"current": 10.05, "percent": -1.47, "open": 10.0, "high": 10.1, "last_close": 10.2},
    }
    mf.observe(db, adapter=_QuoteAdapter(quotes))
    block = mf.format_next_day_block()
    assert "未涨停·离场" in block
    row = mf.load_events(db, "2026-12-21")[0]
    assert row["hint"] == "离场" and row["exit_price"] == 10.05


def test_old_rule_rows_excluded_from_disposition_and_backfill(db, _reset):
    """旧口径存量行若不过新准入，不进入次日处置与结果回填。"""
    _seed_event(db, date="2026-12-22", symbol="SZ002394", first_price=10.0, last_price=10.5, name="天孚通信")
    db.execute("UPDATE main_force_surge SET main_net=-2.27e8 WHERE symbol='SZ002394'")
    _seed_event(db, date="2026-12-22", symbol="SZ002086", first_price=10.0, last_price=10.5)
    db.commit()
    _reset["now"] = datetime(2026, 12, 23, 10, 5, 0, tzinfo=BEIJING_TZ)
    quotes = {
        "SZ002394": {"current": 10.8, "percent": 2.86, "open": 10.5, "high": 11.0, "last_close": 10.5},
        "SZ002086": {"current": 10.8, "percent": 2.86, "open": 10.5, "high": 11.0, "last_close": 10.5},
    }
    mf.observe(db, adapter=_QuoteAdapter(quotes))
    block = mf.format_next_day_block()
    assert "SZ002086" in block and "SZ002394" not in block

    db.execute(
        "INSERT INTO daily_kline(symbol,date,open,close,high,low,finalized) VALUES"
        "('SZ002394','2026-12-22',10.2,10.5,10.6,10.1,1),"
        "('SZ002394','2026-12-23',10.8,11.0,11.2,10.4,1),"
        "('SZ002086','2026-12-22',10.2,10.5,10.6,10.1,1),"
        "('SZ002086','2026-12-23',10.8,11.0,11.2,10.4,1)"
    )
    db.commit()
    assert mf.backfill_outcomes(db, today="2026-12-24") == 1
    rows = {r["symbol"]: r for r in mf.load_events(db, "2026-12-22")}
    assert rows["SZ002086"]["outcome_at"] is not None
    assert rows["SZ002394"]["outcome_at"] is None


def test_backfill_outcomes_guard_and_rule(db, _reset):
    _seed_event(db, date="2026-12-22", symbol="SZ002086", first_price=10.0, last_price=10.5)
    db.execute(
        "INSERT INTO daily_kline(symbol,date,open,close,high,low,finalized) VALUES"
        "('SZ002086','2026-12-22',10.2,10.5,10.6,10.1,1),"
        "('SZ002086','2026-12-23',10.8,11.0,11.2,10.4,1)"
    )
    db.commit()
    # nxt == today ⇒ 不能回填（防呆③）
    assert mf.backfill_outcomes(db, today="2026-12-23") == 0
    assert mf.backfill_outcomes(db, today="2026-12-24") == 1
    row = mf.load_events(db, "2026-12-22")[0]
    assert row["next_date"] == "2026-12-23"
    assert row["next_open"] == 10.8 and row["next_high"] == 11.2
    assert row["next_close_pct"] == round((11.0 / 10.5 - 1.0) * 100.0, 4)
    assert row["exit_rule"] is None and row["exit_price"] is None
    assert row["outcome_at"] is not None


def test_backfill_outcomes_low_open_and_stop(db, _reset):
    _seed_event(db, date="2026-12-22", symbol="SZ002086", first_price=10.0, last_price=10.5)
    _seed_event(db, date="2026-12-22", symbol="SZ000001", first_price=10.0, last_price=10.5)
    db.execute(
        "INSERT INTO daily_kline(symbol,date,open,close,high,low,finalized) VALUES"
        "('SZ002086','2026-12-22',10.2,10.5,10.6,10.1,1),"
        "('SZ002086','2026-12-23',10.2,10.1,10.3,9.9,1),"
        "('SZ000001','2026-12-22',10.2,10.5,10.6,10.1,1),"
        "('SZ000001','2026-12-23',10.6,9.8,10.7,9.7,1)"
    )
    db.commit()
    assert mf.backfill_outcomes(db, today="2026-12-24") == 2
    rows = {r["symbol"]: r for r in mf.load_events(db, "2026-12-22")}
    assert rows["SZ002086"]["next_open"] == 10.2 and rows["SZ002086"]["next_close"] == 10.1
    assert rows["SZ000001"]["next_open"] == 10.6 and rows["SZ000001"]["next_close"] == 9.8
    assert rows["SZ002086"]["exit_rule"] is None and rows["SZ000001"]["exit_rule"] is None


def test_min_trigger_pct_gate(db, _reset):
    """「强势」涨幅下限：触发时涨幅 <3% 不记；≥3% 通过。"""
    _trigger(db, _reset, symbol="SZ002061", percent=2.9)
    assert all(s != "SZ002061" for s, _ in mf._state["events"])
    _trigger(db, _reset, symbol="SZ002062", percent=3.0)
    assert ("SZ002062", "10:05:00") in mf._state["events"]


def test_prior_inflow_gate_requires_two_positive_super_days(db, _reset):
    """日级连续流入先验：前 2 交易日超大单均 >0 才通过；负值/缺失均拒绝。"""
    _trigger(db, _reset, symbol="SZ002021", prior_super=-1.0e8)
    assert all(s != "SZ002021" for s, _ in mf._state["events"])
    _trigger(db, _reset, symbol="SZ002022", prior_super=None)
    assert all(s != "SZ002022" for s, _ in mf._state["events"])
    _trigger(db, _reset, symbol="SZ002023", prior_super=0.6e8)
    assert ("SZ002023", "10:05:00") in mf._state["events"]


def test_confirm_rounds_reset_on_negative_delta(db, _reset):
    """正增量连续计数：中途出现负增量清零，需重新连续 2 档才触发。"""
    _put_flow(db, symbol="SZ002041", main_net=0.9e8)
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002041", main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002041", main_net=0.9e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db)
    _reset["now"] = datetime(2026, 12, 22, 10, 6, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002041", main_net=1.35e8, updated="2026-12-22T10:06:00+08:00")
    mf.observe(db)
    assert mf._state["events"] == {}, "负增量重置 streak 后单档正增量不触发"
    _reset["now"] = datetime(2026, 12, 22, 10, 7, 0, tzinfo=BEIJING_TZ)
    _put_flow(db, symbol="SZ002041", main_net=1.85e8, updated="2026-12-22T10:07:00+08:00")
    mf.observe(db)
    assert ("SZ002041", "10:07:00") in mf._state["events"]


def test_intraday_position_gate(db, _reset):
    """触发时日内位置 ≥80% 不记；位置 <80% 通过；缺高低价 fail-open。"""
    adapter = _QuoteAdapter(
        {
            "SZ002031": {"current": 9.9, "percent": 4.0, "high": 10.0, "low": 9.0},
            "SZ002032": {"current": 9.5, "percent": 4.0, "high": 10.0, "low": 9.0},
        }
    )
    for sym in ("SZ002031", "SZ002032"):
        _put_flow(db, symbol=sym, main_net=0.9e8)
    mf.observe(db, adapter=adapter)
    _reset["now"] = datetime(2026, 12, 22, 10, 4, 0, tzinfo=BEIJING_TZ)
    for sym in ("SZ002031", "SZ002032"):
        _put_flow(db, symbol=sym, main_net=1.0e8, updated="2026-12-22T10:04:00+08:00")
    mf.observe(db, adapter=adapter)
    _reset["now"] = datetime(2026, 12, 22, 10, 5, 0, tzinfo=BEIJING_TZ)
    for sym in ("SZ002031", "SZ002032"):
        _put_flow(db, symbol=sym, main_net=1.5e8, updated="2026-12-22T10:05:00+08:00")
    mf.observe(db, adapter=adapter)
    assert ("SZ002032", "10:05:00") in mf._state["events"]
    assert all(s != "SZ002031" for s, _ in mf._state["events"]), "位置 90% 应拒绝"
    ev = mf._state["events"][("SZ002032", "10:05:00")]
    assert ev["intraday_pos"] == pytest.approx(50.0)
    assert "位置50%" in mf.format_terminal_block()


def test_prior_gate_ignores_same_day_and_future_rows(db, _reset):
    """先验只读严格早于信号日的交易日快照（无前视）；当日/未来正超大单不顶替历史。"""
    _put_flow(db, symbol="SZ002051", date="2026-12-22", main_net=1.0e8, prior_super=None)
    _write_flow(
        db,
        "SZ002051",
        "2026-12-23",
        "2026-12-23T15:00:00+08:00",
        {"super_net": 1.0e9, "main_net": 1.0e9},
    )
    db.commit()
    ok, total = mf._prior_daily_inflow(db, "SZ002051", "2026-12-22")
    assert ok is False and total is None


def test_next_day_block_is_section_without_header(db, _reset):
    _seed_event(db, symbol="SZ002086", first_price=10.0, last_price=10.2)
    _reset["now"] = datetime(2026, 12, 22, 9, 40, 0, tzinfo=BEIJING_TZ)
    mf.observe(db, adapter=_QuoteAdapter({}))
    block = mf.format_next_day_section()
    assert block.startswith("  — 昨日信号·次日处置 · ")
    assert "◆" not in block
    assert "规则：次日" in block
    assert mf.format_next_day_block() == block


def test_main_block_shows_standalone_header_and_rows(db, _reset):
    _trigger(db, _reset)
    block = mf.format_main_block()
    assert block.startswith("◆ 主力异动 · 10:05:00 | 今日触发 1 只")
    assert "★ 10:05:00 SZ000001 测试股 10.00 +4.00%" in block
    assert "— 主力异动（f62 增量）" not in block


def test_main_block_next_day_only_uses_no_trigger_header(db, _reset):
    _seed_event(db, symbol="SZ002086", first_price=10.0, last_price=10.2)
    _reset["now"] = datetime(2026, 12, 22, 9, 40, 0, tzinfo=BEIJING_TZ)
    mf.observe(db, adapter=_QuoteAdapter({}))
    block = mf.format_main_block()
    assert block.startswith("◆ 主力异动 · 09:40:00 | 今日无触发 · 昨日信号 1 只")
    assert "  — 昨日信号·次日处置 · " in block
    assert "今日触发 0 只" not in block


def test_event_rows_annotate_and_rank_profile_match_first(db):
    """画像内主板票排前；画像外/创业板标注正确。"""
    matched = {
        "symbol": "SZ002086",
        "first_time": "10:05:00",
        "name": "东方海洋",
        "delta": 5e7,
        "main_net": 1.5e8,
        "last_price": 10.0,
        "last_percent": 4.0,
        "launch_profile": {
            "matched": True,
            "ret20": 0.127,
            "ma20_dev": 0.041,
            "form": "E",
            "zt10": 1,
        },
    }
    unmatched = {
        "symbol": "SZ002001",
        "first_time": "10:06:00",
        "name": "新和成",
        "delta": 5e7,
        "main_net": 1.5e8,
        "last_price": 10.0,
        "last_percent": 4.0,
        "launch_profile": {"matched": False, "ret20": -0.03, "ma20_dev": -0.01, "form": "G", "zt10": 0},
    }
    mf._state.update(
        {
            "date": "2026-12-22",
            "time": "10:06:00",
            "sample": 2,
            "events": {("SZ002086", "10:05:00"): matched, ("SZ002001", "10:06:00"): unmatched},
            "new_keys": [("SZ002001", "10:06:00")],
            "prewatched": {},
        }
    )
    section = mf.format_terminal_section()
    assert section.index("SZ002086") < section.index("SZ002001"), "画像内优先于本轮新触发"
    assert "| 画像内 前20日+12.7% MA20+4.1% 形态E 涨停1日" in section
    assert "| 画像外 前20日-3.0% MA20-1.0% 形态G 涨停0日" in section

    assert mf._profile_annotation({"symbol": "SZ300001", "name": "测试股"}) == " | 创业板·画像参考"
    assert mf._profile_annotation({"symbol": "SH600001", "name": "主板股"}) == " | 画像—"


def test_attach_profiles_uses_board_specific_limit_and_caches_day(db, _reset, monkeypatch):
    calls: list[tuple[str, str, float | None]] = []

    def fake_profile(conn, sym, end=None, *, limit_pct=None):
        calls.append((sym, str(end), limit_pct))
        return {"matched": False, "form": "G", "zt10": 0}

    monkeypatch.setattr(mf.mbl_launch_pool, "symbol_profile", fake_profile)
    events = {
        ("SH600001", "10:00:00"): {"symbol": "SH600001", "name": "主板股"},
        ("SZ300001", "10:00:01"): {"symbol": "SZ300001", "name": "创业股"},
    }
    mf._attach_profiles(db, events, "2026-12-22")
    assert ("SH600001", "2026-12-22", None) in calls
    assert any(s == "SZ300001" and lim is not None and lim > 0 for s, _d, lim in calls)
    assert events[("SH600001", "10:00:00")]["launch_profile"]["matched"] is False

    calls.clear()
    mf._attach_profiles(db, events, "2026-12-22")
    assert calls == [], "同一天不重复读取画像"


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


def test_mainboard_profile_gate_filters_unmatched_and_gem(db, _reset, monkeypatch):
    """主板票必须 launch_profile.matched；创业板与画像外都不进入事件。"""

    def fake(conn, sym, end=None, *, limit_pct=None):
        matched = sym == "SZ002086"
        return {"matched": matched, "ret20": 0.1 if matched else -0.1, "ma20_dev": 0.05, "form": "E", "zt10": 1}

    monkeypatch.setattr(mf.mbl_launch_pool, "symbol_profile", fake)
    _trigger(db, _reset, symbol="SZ002086", name="匹配股")
    _trigger(db, _reset, symbol="SZ000001", name="未匹配")
    _trigger(db, _reset, symbol="SZ300001", name="创业股")
    assert list(mf._state["events"]) == [("SZ002086", "10:05:00")]
    ev = mf._state["events"][("SZ002086", "10:05:00")]
    assert ev["launch_profile"]["matched"] is True


def test_profile_gate_fails_closed_when_profile_unavailable(db, _reset, monkeypatch):
    monkeypatch.setattr(mf.mbl_launch_pool, "symbol_profile", lambda *a, **k: None)
    _trigger(db, _reset, symbol="SZ002086", name="匹配股")
    assert mf._state["events"] == {}
    assert _events(db) == []


def test_main_block_display_cap_is_three():
    assert mf.MF_TOP_N == 3

    def row(symbol: str, first_time: str) -> dict:
        return {
            "symbol": symbol,
            "first_time": first_time,
            "name": symbol,
            "delta": 5e7,
            "main_net": 1.5e8,
            "first_price": 10.0,
            "last_price": 10.0,
            "last_percent": 4.0,
            "launch_profile": {"matched": True, "ret20": 0.1, "ma20_dev": 0.05, "form": "A", "zt10": 1},
        }

    mf._state.update(
        {
            "date": "2026-12-22",
            "time": "10:05:00",
            "sample": 4,
            "events": {
                ("SH600001", "10:03:00"): row("SH600001", "10:03:00"),
                ("SH600002", "10:02:00"): row("SH600002", "10:02:00"),
                ("SH600003", "10:01:00"): row("SH600003", "10:01:00"),
                ("SH600004", "10:00:00"): row("SH600004", "10:00:00"),
            },
            "new_keys": [],
            "prewatched": {},
        }
    )
    block = mf.format_main_block()
    assert "SH600001" in block and "SH600002" in block and "SH600003" in block
    assert "SH600004" not in block
    assert "（展示前 3，共 4 只）" in block
