"""主板连扳启动点观察区：只展示、不写库、不读次日标签。

口径依据 docs/research/mbl-launch-startup-2026-12.md（全市场 2920 样本实证）：
  · 形态标签 7 类互斥，**纯展示不过滤**；
  · 启动判据两条：①洗盘后企稳（T-2≤-7% 且 T-1>-8%）②常山北明式反包。
"""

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


def _wash_bars():
    """洗盘后企稳样本：T-2（11/24）跌 -8.5%，T-1（11/25）跌 -1.2%（未连续杀跌）。

    注意 bar 的位置：today=11/26，故最后一根 bar 是 T-1，倒数第二根是 T-2。
    """
    return [
        {"date": "2026-11-20", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0, "percent": 0.5, "volume": 1e7},
        {"date": "2026-11-21", "open": 10.0, "high": 10.3, "low": 9.5, "close": 9.55, "percent": -4.5, "volume": 2e7},
        {"date": "2026-11-24", "open": 9.6, "high": 9.7, "low": 8.8, "close": 8.73, "percent": -8.5, "volume": 5e7},
        {"date": "2026-11-25", "open": 8.8, "high": 9.3, "low": 8.7, "close": 8.63, "percent": -1.2, "volume": 3e7},
    ]


def _insert_flow(db, symbol="SZ000158", date="2026-11-26", **kw):
    payload = {"price": 13.88, "percent": 9.98, "main_net": 537140580.0, "name": "常山北明"}
    payload.update(kw)
    db.execute(
        "INSERT INTO market_extra_cache(symbol,data_type,date,payload_json) VALUES(?,?,?,?)",
        (symbol, "fund_flow", date, json.dumps(payload, ensure_ascii=False)),
    )
    db.commit()


def test_observe_emits_start_point_from_board_mainboard(db):
    _insert_flow(db)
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
    # 当日 +9.98% ⇒ 属「已启动」（今日已拉升·确认）
    assert "— 已启动（今日已拉升·确认）" in block
    assert "— 待启动" not in block
    assert "SZ000158" in block

    payload = mb.snapshot_payload()
    assert payload["enabled"] is True
    assert payload["rows"][0]["symbol"] == "SZ000158"
    assert payload["rows"][0]["stage"] == "已启动"
    assert len(payload["started"]) == 1
    assert payload["pending"] == []


def test_wash_pattern_hits_when_t2_dropped_and_t1_not_collapsed(db):
    """洗盘后企稳：T-2≤-7% 且 T-1>-8% ⇒ 命中，无需当日反包结构。"""
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]

    mb.observe(db, _Adapter(_wash_bars()), board)

    assert len(mb._state["rows"]) == 1
    row = mb._state["rows"][0]
    assert row["section"] == "洗盘后企稳"
    assert "洗盘后企稳" in row["profile"]
    assert "-8.50%" in row["profile"]
    # 当日 +4.0% < 5% ⇒ 「待启动」（结构成立·今日未拉升）
    assert row["stage"] == "待启动"
    block = mb.format_terminal_block()
    assert "— 待启动（结构成立·今日未拉升）" in block
    assert "— 已启动" not in block


def test_pending_row_is_shown_before_started(db):
    """两阶段分列：当日涨幅 <5% ⇒ 待启动；≥5% ⇒ 已启动。"""
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]
    mb.observe(db, _Adapter(_wash_bars()), board)

    payload = mb.snapshot_payload()
    assert len(payload["pending"]) == 1
    assert payload["pending"][0]["symbol"] == "SZ002187"
    assert payload["started"] == []


def test_wash_judgement_only_applies_to_configured_forms(db):
    """判据①仅适用于 MBL_WASH_FORMS（B/C）—— 形态不对时不走洗盘分支。

    实证依据：分形态命中晋级率 B 47.8% / C 41.5%，而 A 仅 30.2%、E 为 0%
    （只留 B/C 后样本外 1.88x → 2.00x）。
    """
    from scanner.config import MBL_WASH_FORMS

    assert "B" in MBL_WASH_FORMS and "C" in MBL_WASH_FORMS
    assert "E" not in MBL_WASH_FORMS
    # 洗盘结构本身成立
    assert mb.detect_wash(_wash_bars()) is not None
    # 但形态不在白名单 ⇒ 走不到 wash 分支
    bars = _wash_bars()
    assert mb.detect_start(bars, {"percent": 4.0, "price": 9.3, "main_net": 1e8}, "E") is None
    # 白名单内 ⇒ 命中
    assert mb.detect_start(bars, {"percent": 4.0, "price": 9.3, "main_net": 1e8}, "C") is not None


def test_form_letter_and_label_are_consistent(db):
    """classify_form 返回字母；展示用 form_label 拼完整标签。"""
    letter, _note = mb.classify_form(_wash_bars())
    assert letter == "C"
    assert mb.form_label("C") == "C 深度调整"
    assert mb.form_label("E") == "E 假破位反包"
    # 未知字母回退原样（不抛）
    assert mb.form_label("Z") == "Z"


def test_consecutive_selloff_is_excluded(db):
    """T-2 与 T-1 连续大跌 ⇒ 不算洗盘后企稳（大盘暴跌日普跌会误判）。

    bar 位置：最后一根 = T-1，倒数第二根 = T-2。
    """
    bars = [
        {"date": "2026-11-20", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0, "percent": 0.5, "volume": 1e7},
        {"date": "2026-11-21", "open": 10.0, "high": 10.3, "low": 9.1, "close": 9.15, "percent": -8.5, "volume": 5e7},
        {"date": "2026-11-24", "open": 9.2, "high": 9.3, "low": 8.5, "close": 8.60, "percent": -6.0, "volume": 6e7},
        {"date": "2026-11-25", "open": 8.6, "high": 8.8, "low": 8.4, "close": 8.70, "percent": 1.2, "volume": 3e7},
    ]
    _insert_flow(db, symbol="SZ002187", price=8.8, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 8.8}]

    mb.observe(db, _Adapter(bars), board)

    assert mb._state["rows"] == []


def test_form_label_is_shown_even_without_hit(db):
    """形态标签对所有检查过的票都算（纯展示），不命中也进 forms。"""
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]

    # 平盘样本：低点 9.9 破前收 10.0 但收回 ⇒ 假破位反包（E 类），不命中判据
    flat = [
        {"date": f"2026-11-{d:02d}", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0,
         "percent": 0.5, "volume": 1e6}
        for d in (18, 19, 20, 21, 24, 25)
    ]
    mb.observe(db, _Adapter(flat), board)

    assert mb._state["rows"] == []
    assert len(mb._state["forms"]) == 1
    assert mb._state["forms"][0]["form"].startswith("E")
    block = mb.format_terminal_block()
    assert "形态分布" in block

def test_non_mainboard_and_st_are_excluded(db):
    board = [
        {"symbol": "SZ300001", "name": "创业板", "percent": 10.0},
        {"symbol": "SZ000001", "name": "ST平安", "percent": 10.0},
    ]
    mb.observe(db, _Adapter(_bars()), board)
    assert mb._state["rows"] == []


def test_zero_hit_still_leaves_a_trace(db):
    """命中 0 时必须留一行痕迹：否则「没跑」与「跑了没命中」在终端无法区分。"""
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
