"""主板「连板启动」观察区行为与三出口契约（2026-12-24 画像池口径）。

口径：
  · 候选池 = 启动画像池（T-1 前20日>0 ∧ 站上MA20 ∧ 形态 A/B/E）；
  · 阶段 = 首板 / 连板N / 拉升 / 待启动 / 行情未就绪（依据今日涨幅与 T-1 是否涨停）；
  · 首板/连板用批量报价 low 判一字/换手；
  · 展示排序 = 阶段 → 非一字 → 异动增量 → 主力净额 → 代码；
  · 终端单一 `◆ 主板连板启动` 块，段标题一律 `—`，不再输出主力异动子段；
  · 存档只写展示集（前 MBL_TOP_N），`last_seen` 最大一批即终端最近一轮（AI 读取契约）。
"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime

import pytest

import scanner.main_force_watch as mf
import scanner.mainboard_launch_watch as mb
from scanner.config import BEIJING_TZ
from scanner.db.migrations import run_migrations

_INITIAL = copy.deepcopy(mb._state)
_MF_INITIAL = copy.deepcopy(mf._empty_state())


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


def _profile(**over):
    prof = {
        "date": "2026-11-25",
        "close": 10.0,
        "prev_pct": 2.0,
        "prev_lianban": 0,
        "ret20": 0.127,
        "ret5": 0.0,
        "ma20_dev": 0.041,
        "range20": 0.25,
        "upper_shadow": 0.01,
        "avg_volume20": 1e6,
        "zt10": 1,
        "zt20": 0,
        "form": "E",
        "form_note": "低点破9.80后收回",
        "strong20": True,
        "above_ma20": True,
        "form_match": True,
        "matched": True,
    }
    prof.update(over)
    return prof


def _pool(symbols=("SZ002187",), **over):
    return {sym: _profile(**over) for sym in symbols}


def _insert_flow(db, symbol="SZ002187", date="2026-11-26", **kw):
    payload = {"price": 9.30, "percent": 4.0, "main_net": 1.2e8, "name": "广博股份", "float_cap": 9.3e9}
    payload.update(kw)
    db.execute(
        "DELETE FROM market_extra_cache WHERE symbol=? AND data_type='fund_flow' AND date=?",
        (symbol, date),
    )
    db.execute(
        "INSERT INTO market_extra_cache(symbol,data_type,date,payload_json) VALUES(?,?,?,?)",
        (symbol, "fund_flow", date, json.dumps(payload, ensure_ascii=False)),
    )
    db.commit()


class _LiveAdapter:
    def __init__(self, quotes):
        self.quotes = quotes
        self.calls: list[list[str]] = []

    def fetch_hot_quotes_batch(self, symbols):
        self.calls.append(list(symbols))
        return {s: self.quotes[s] for s in symbols if s in self.quotes}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    mb._state.clear()
    mb._state.update(copy.deepcopy(_INITIAL))
    mf._state.clear()
    mf._state.update(copy.deepcopy(_MF_INITIAL))
    registered: list[list[str]] = []
    pool_box = {"pool": _pool()}
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(
        mb,
        "now_beijing",
        lambda: datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ),
    )
    monkeypatch.setattr(mb.mbl_launch_pool, "launch_pool", lambda conn: pool_box["pool"])
    monkeypatch.setattr(mb, "register_fund_flow_codes", lambda codes: registered.append(list(codes)))
    yield {"pool": pool_box, "registered": registered}
    mb._state.clear()
    mb._state.update(copy.deepcopy(_INITIAL))
    mf._state.clear()
    mf._state.update(copy.deepcopy(_MF_INITIAL))


# ── 阶段与画像展示 ────────────────────────────────────────────────────────────


def test_observe_renders_pending_with_launch_profile(db):
    _insert_flow(db)
    mb.observe(db, object(), None)

    assert mb._state["pool_total"] == 1
    row = mb._state["rows"][0]
    assert row["symbol"] == "SZ002187"
    assert row["stage"] == "待启动"
    assert row["form"] == "E 假破位反包"
    assert row["profile"] == (
        "待启动·前20日+12.7%·MA20+4.1%·涨停1日·20日振幅25.0%·20日换手0.1%·上影1.0%·流通93亿·主力+1.20亿"
    )

    block = mb.format_terminal_block()
    assert block.startswith("◆ 主板连板启动 · 10:00:00")
    assert "样本 画像池 1 只 · 命中 1 只 · 首板 0 · 连板 0 · 拉升 0 · 待启动 1" in block
    assert "— 待启动（画像匹配·今日未拉升）" in block
    assert "— 首板启动" not in block
    assert "SZ002187 广博股份 9.30 +4.00% | [E 假破位反包] 待启动" in block
    assert "旧洗盘判据已停用" in block

    payload = mb.snapshot_payload()
    assert payload["enabled"] is True
    assert payload["pool_total"] == 1 and payload["hits"] == 1
    assert payload["rows"][0]["stage"] == "待启动"
    assert len(payload["pending"]) == 1 and payload["started"] == []
    assert "sources" not in payload and "source_hits" not in payload


def test_first_board_buyability_from_live_quote(db):
    _insert_flow(db, percent=9.9, price=10.9)
    adapter = _LiveAdapter(
        {"SZ002187": {"name": "广博股份", "current": 10.90, "percent": 10.0, "low": 10.4, "last_close": 10.0}}
    )
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert row["stage"] == "首板" and row["lianban"] == 1
    assert row["one_word"] is False
    assert "首板·换手板·可买" in row["profile"]
    block = mb.format_terminal_block()
    assert "首板 1" in block.splitlines()[0]
    assert "当前无可买候选（首板 1 · 连板 0 · 拉升 0 · 待启动 0）" in block
    assert "SZ002187" not in block and "首板启动" not in block
    payload = mb.snapshot_payload()
    assert payload["started"] == [] and payload["pending"] == [] and payload["rows"] == []
    assert payload["hits"] == 1


def test_first_board_one_word_not_buyable(db):
    _insert_flow(db, percent=10.0, price=11.0)
    adapter = _LiveAdapter(
        {"SZ002187": {"name": "广博股份", "current": 11.0, "percent": 10.0, "low": 11.0, "last_close": 10.0}}
    )
    mb.observe(db, adapter, None)
    row = mb._state["rows"][0]
    assert row["one_word"] is True
    assert "首板·一字·不可买" in row["profile"]
    block = mb.format_terminal_block()
    assert "首板 1" in block.splitlines()[0]
    assert "SZ002187" not in block


def test_lianban_stage_uses_prev_lianban(db, _reset):
    _insert_flow(db, percent=10.0, price=11.0)
    pool = _pool()
    pool["SZ002187"].update({"prev_pct": 10.0, "prev_lianban": 1})
    _reset["pool"]["pool"] = pool
    adapter = _LiveAdapter(
        {"SZ002187": {"name": "广博股份", "current": 11.0, "percent": 10.0, "low": 10.8, "last_close": 10.0}}
    )
    mb.observe(db, adapter, None)
    row = mb._state["rows"][0]
    assert row["stage"] == "连板" and row["lianban"] == 2
    assert "连板2·换手板·可买" in row["profile"]
    block = mb.format_terminal_block()
    assert "连板 1" in block.splitlines()[0]
    assert "连板观察" not in block and "SZ002187" not in block
    assert mb.snapshot_payload()["started"] == []


def test_rising_and_unready_stages(db, _reset):
    pool = {"SZ002187": _profile(), "SZ000001": _profile()}
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ002187", percent=6.5, price=9.9, name="拉升股")
    _insert_flow(db, symbol="SZ000001", percent=4.0, price=9.3, name="待启动股")
    mb.observe(db, object(), None)
    rows = {r["symbol"]: r for r in mb._state["rows"]}
    assert rows["SZ002187"]["stage"] == "拉升"
    assert rows["SZ000001"]["stage"] == "待启动"
    block = mb.format_terminal_block()
    assert "— 已拉升（今日≥5%·未封板）" in block
    assert "— 待启动（画像匹配·今日未拉升）" in block
    payload = mb.snapshot_payload()
    assert [r["symbol"] for r in payload["started"]] == ["SZ002187"]
    assert [r["symbol"] for r in payload["pending"]] == ["SZ000001"]


def test_unready_stage_when_no_quote(db, _reset):
    _reset["pool"]["pool"] = {"SZ002187": _profile()}
    mb.observe(db, _LiveAdapter({}), None)
    row = mb._state["rows"][0]
    assert row["stage"] == "行情未就绪" and row["unready"] is True
    block = mb.format_terminal_block()
    assert "— 行情未就绪（报价未覆盖，不判阶段）" in block
    assert "1. SZ002187 — — —% | [E 假破位反包] 行情未就绪" in block
    payload = mb.snapshot_payload()
    assert payload["pending"] == [] and payload["started"] == []
    assert len(payload["unready"]) == 1 and payload["rows"][0]["unready"] is True
    from scanner.ai_digest.panel import parse_mbl_text

    parsed = parse_mbl_text(f"```text\n{block}\n```")
    assert parsed is not None and parsed.rows[0]["阶段"] == "行情未就绪"


def test_display_sort_prefers_rising_then_pending_and_skips_limit_up(db, _reset):
    pool = {"SZ000001": _profile(), "SZ000002": _profile(), "SZ000003": _profile()}
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ000001", percent=4.0, main_net=9.0e7, name="待甲")
    _insert_flow(db, symbol="SZ000002", percent=6.0, main_net=8.0e7, name="拉升乙")
    _insert_flow(db, symbol="SZ000003", percent=10.0, main_net=1.0e7, name="首板丙")
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000002", "SZ000001"]
    assert "SZ000003" not in mb.format_terminal_block()


def test_live_quote_overrides_stale_snapshot_pct(db):
    _insert_flow(db, price=33.2, percent=1.37, main_net=4.55e8, name="九阳股份")
    adapter = _LiveAdapter({"SZ002187": {"current": 36.52, "percent": 10.0}})
    mb.observe(db, adapter, None)
    row = mb._state["rows"][0]
    assert (row["price"], row["percent"]) == (36.52, 10.0)
    assert row["stage"] == "首板"
    block = mb.format_terminal_block()
    assert "36.52 +10.00%" not in block and "SZ002187" not in block
    assert "当前无可买候选（首板 1" in block


def test_live_quote_failure_is_fail_open(db):
    import requests

    class _BrokenAdapter:
        def fetch_hot_quotes_batch(self, symbols):
            raise requests.Timeout("upstream down")

    _insert_flow(db)
    mb.observe(db, _BrokenAdapter(), None)
    assert len(mb._state["rows"]) == 1
    assert mb._state["rows"][0]["percent"] == 4.0


# ── 合并块与解析 ──────────────────────────────────────────────────────────────


def test_merged_block_single_header_and_all_segments_prefixed(db):
    _insert_flow(db)
    mf._state.update(
        {"date": "2026-11-26", "time": "10:00:00", "sample": 3, "events": {}, "new_keys": [], "prewatched": {}}
    )
    mb.observe(db, object(), None)
    block = mb.format_terminal_block()
    assert block.count("◆") == 1
    first = block.splitlines()[0]
    assert first.startswith("◆ 主板连板启动 · 10:00:00")
    assert "样本 画像池 1 只" in first
    assert "主力异动" not in block
    assert "— 待启动（画像匹配·今日未拉升）" in block
    assert "  ◆" not in block


def test_merged_block_parseable_by_ai_panel_and_skips_mf_rows(db):
    from scanner.ai_digest.panel import parse_mbl_text

    _insert_flow(db)
    mb.observe(db, object(), None)
    block = mb.format_terminal_block()
    text = f"## 快照 2026-11-26 10:00\n\n```text\n{block}\n```\n"
    parsed = parse_mbl_text(text)
    assert parsed is not None
    assert parsed.date == "2026-11-26" and parsed.time == "10:00:00"
    assert parsed.checked == 1 and parsed.hits == 1
    assert parsed.rows[0]["symbol"] == "SZ002187"
    assert parsed.rows[0]["阶段"] == "待启动"
    assert parsed.note.startswith("首板=")
    assert len(parsed.rows) == 1, "块内行解析只含主板块行"


# ── 空池 / 未就绪 / 开关 ──────────────────────────────────────────────────────


def test_empty_pool_prints_zero_trace(db, _reset):
    _reset["pool"]["pool"] = {}
    mb.observe(db, object(), None)
    assert mb._state["pool_total"] == 0 and mb._state["rows"] == []
    block = mb.format_terminal_block()
    assert block.startswith("◆ 主板连板启动")
    assert "样本 画像池 0 只 · 命中 0 只" in block
    assert "画像池为空" in block
    assert "— 待启动" not in block


def test_stale_pool_prints_explicit_warning(db, _reset):
    _reset["pool"]["pool"] = None
    mb.observe(db, object(), None)
    assert mb._state["stale"] is True and mb._state["rows"] == []
    block = mb.format_terminal_block()
    assert "⚠ 启动画像池数据未就绪（主板日线未到 T-1）" in block
    assert mb.snapshot_payload()["stale"] is True


def test_no_pool_observation_prints_nothing(db):
    assert mb.format_terminal_block() == ""


def test_disabled_prints_nothing_and_skips_observe(db, monkeypatch):
    monkeypatch.setattr(mb, "MBL_ENABLED", False)
    mb.observe(db, object(), None)
    assert mb._state["rows"] == []
    assert mb.format_terminal_block() == ""
    assert mb.snapshot_payload() == {"enabled": False}


def test_registers_pool_codes_for_fund_flow(db, _reset):
    pool = {"SZ002187": _profile(), "SH600001": _profile()}
    _reset["pool"]["pool"] = pool
    mb.observe(db, object(), None)
    assert _reset["registered"] == [["SH600001", "SZ002187"]]


# ── 展示上限与计数 ────────────────────────────────────────────────────────────


def test_hit_count_and_histogram_not_capped_by_display_limit(db, _reset):
    from scanner.config import MBL_TOP_N

    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 1)]
    _reset["pool"]["pool"] = _pool(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, percent=4.0, main_net=(len(syms) - i) * 1.0e7, name=f"股{i}")
    mb.observe(db, object(), None)

    assert len(mb._state["rows"]) == MBL_TOP_N + 1
    block = mb.format_terminal_block()
    assert f"命中 {MBL_TOP_N + 1} 只" in block
    assert f"（展示前 {MBL_TOP_N}，画像池 {MBL_TOP_N + 1} 只）" in block
    assert block.count("SZ00001") == MBL_TOP_N
    assert f"形态分布 E×{MBL_TOP_N + 1}" in block
    payload = mb.snapshot_payload()
    assert payload["hits"] == MBL_TOP_N + 1 and len(payload["rows"]) == MBL_TOP_N


# ── 规则单源与说明 ────────────────────────────────────────────────────────────


def test_note_is_derived_from_config():
    from scanner.config import (
        MBL_ACTIVE_PER_LIST,
        MBL_DISPLAY_MAX_MA20_DEV,
        MBL_DISPLAY_MAX_PCT,
        MBL_DISPLAY_MAX_PREV_LIANBAN,
        MBL_DISPLAY_MAX_RET5,
        MBL_DISPLAY_MAX_RET20,
        MBL_DISPLAY_MAX_ZT20,
        MBL_LIMIT_PCT,
        MBL_PROFILE_FORMS,
        MBL_PROFILE_MA20_DEV_MIN,
        MBL_PROFILE_RET20_MIN,
        MBL_STARTED_MIN_PCT,
        MBL_TOP_N,
    )

    text = mb.note()
    for v in (MBL_LIMIT_PCT, MBL_STARTED_MIN_PCT, MBL_PROFILE_RET20_MIN, MBL_PROFILE_MA20_DEV_MIN):
        assert f"{v:g}" in text
    for form in MBL_PROFILE_FORMS:
        assert form in text
    assert f"展示前 {MBL_TOP_N} 只" in text
    assert f"前{MBL_ACTIVE_PER_LIST}∪前20日涨幅前{MBL_ACTIVE_PER_LIST}" in text
    assert f"涨幅<{MBL_DISPLAY_MAX_PCT:g}%" in text
    assert f"前20日≤{MBL_DISPLAY_MAX_RET20:g}" in text
    assert f"MA20偏差≤{MBL_DISPLAY_MAX_MA20_DEV:g}" in text
    assert f"近20日涨停≤{MBL_DISPLAY_MAX_ZT20}" in text
    assert f"近5日≤{MBL_DISPLAY_MAX_RET5:g}" in text
    assert f"T-1连板≤{MBL_DISPLAY_MAX_PREV_LIANBAN}" in text
    assert text.startswith("首板=") and "旧洗盘判据已停用" in text


def test_single_source_rules_reexported():
    from scanner import mbl_rules as mr

    assert mb._is_mainboard is mr.is_mainboard
    assert mb.classify_form is mr.classify_form
    assert mb.form_label is mr.form_label
    assert mb.stage_from_prev is mr.stage_from_prev
    assert mb.detect_wash is mr.wash_signal
    assert mb.MBL_FORM_LABELS is mr.MBL_FORM_LABELS


def test_zt_threshold_is_single_sourced(monkeypatch):
    from scanner import mbl_rules as mr
    from scanner.config import MBL_FORM_ZT_PCT

    hist = [
        {"date": "2026-11-01", "open": 10, "high": 10.97, "low": 9.9, "close": 10.97, "percent": 9.9, "volume": 1e7},
        {"date": "2026-11-02", "open": 10, "high": 11, "low": 10, "close": 10.5, "percent": -1.0, "volume": 1e7},
        {"date": "2026-11-03", "open": 10, "high": 10.6, "low": 10, "close": 10.2, "percent": 9.7, "volume": 1e7},
    ]
    assert mr.classify_form(hist)[0] != "A"
    monkeypatch.setattr(mr, "MBL_FORM_ZT_PCT", 9.5)
    assert mr.classify_form(hist)[0] == "A"
    assert MBL_FORM_ZT_PCT == 9.8


def test_mainboard_filter_domain():
    assert mb._is_mainboard("SZ000158") is True
    assert mb._is_mainboard("SH600001", "海润光伏") is True
    assert mb._is_mainboard("00100", "某港股") is False
    assert mb._is_mainboard("SZ159509", "ETF") is False
    assert mb._is_mainboard("SH513100", "ETF") is False
    assert mb._is_mainboard("SH600001", "*ST海润") is False
    assert mb._is_mainboard("SH600001", "退市海润") is False


def test_form_label_unknown_falls_back():
    assert mb.form_label("E") == "E 假破位反包"
    assert mb.form_label("Z") == "Z"


# ── 观察存档（m033）───────────────────────────────────────────────────────────


def _hits(db, date="2026-11-26"):
    return db.execute(
        "SELECT symbol, name, round_time, first_stage, first_percent, form, profile, main_net,"
        " last_stage, last_percent, last_seen, source, flow_surge, flow_surge_at"
        " FROM mainboard_launch_hit WHERE date=? ORDER BY symbol",
        (date,),
    ).fetchall()


def test_hit_is_persisted_with_frozen_first_columns(db):
    _insert_flow(db, percent=4.0)
    mb.observe(db, object(), None)

    rows = _hits(db)
    assert len(rows) == 1
    sym, name, t0, stage0, pct0, form, profile, net0, last_stage, last_pct, _seen, source, _fs, _fa = rows[0]
    assert sym == "SZ002187" and name == "广博股份" and t0 == "10:00:00"
    assert stage0 == "待启动" and pct0 == 4.0
    assert form == "E" and "前20日+12.7%" in profile and net0 == 1.2e8
    assert source == "启动画像池"

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.9, "percent": 6.5, "main_net": 1.5e8, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)

    rows = _hits(db)
    assert len(rows) == 1
    sym, name, t0, stage0, pct0, _form, _profile, net0, last_stage, last_pct, seen, _source, _fs, _fa = rows[0]
    assert (stage0, pct0) == ("待启动", 4.0)
    assert net0 == 1.2e8
    assert (last_stage, last_pct) == ("拉升", 6.5)
    assert seen.startswith("2026-11-26 10:00:00")


def test_missing_first_round_fields_are_backfilled_once(db):
    _insert_flow(db, name=None, price=None, percent=None, main_net=3.5e7)
    mb.observe(db, object(), None)
    _sym, name, _t0, _stage0, pct0, _form, _profile, net0, _ls, _lp, _seen, _src, _fs, _fa = _hits(db)[0]
    assert name is None and pct0 is None and net0 == 3.5e7

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.3, "percent": 4.0, "main_net": 3.5e7, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)
    _sym, name, _t0, _stage0, pct0, _form, _profile, net0, _ls, _lp, _seen, _src, _fs, _fa = _hits(db)[0]
    assert name == "广博股份" and pct0 == 4.0 and net0 == 3.5e7

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.9, "percent": 6.5, "main_net": 4.0e7, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)
    _s, _n, _t, _st, pct0, _f, _p, net0, last_stage, last_pct, _s2, _src, _fs, _fa = _hits(db)[0]
    assert pct0 == 4.0 and net0 == 3.5e7
    assert (last_stage, last_pct) == ("拉升", 6.5)


def test_persist_can_be_disabled(db, monkeypatch):
    _insert_flow(db)
    monkeypatch.setattr(mb, "MBL_PERSIST", False)
    mb.observe(db, object(), None)
    assert _hits(db) == []
    assert len(mb._state["rows"]) == 1


def test_persist_failure_does_not_break_display(db):
    class _BadWrite:
        def __init__(self, real):
            self._real = real

        def execute(self, *a, **k):
            return self._real.execute(*a, **k)

        def executemany(self, *a, **k):
            raise sqlite3.OperationalError("disk I/O error")

        def commit(self):
            return self._real.commit()

    _insert_flow(db)
    mb.observe(_BadWrite(db), object(), None)
    assert len(mb._state["rows"]) == 1
    assert "主板连板启动" in mb.format_terminal_block()


def test_load_hits_returns_labels_and_old_days_are_pruned(db):
    _insert_flow(db)
    mb.observe(db, object(), None)

    hits = mb.load_hits(db, "2026-11-26")
    assert len(hits) == 1
    assert hits[0]["form"] == "E 假破位反包"
    assert hits[0]["source"] == "启动画像池"
    assert hits[0]["last_stage"] == "待启动"

    from scanner.config import MBL_KEEP_DAYS

    for i in range(MBL_KEEP_DAYS + 5):
        day = f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}"
        db.execute(
            "INSERT OR IGNORE INTO mainboard_launch_hit(date, symbol, round_time) VALUES(?, '.', '09:30:00')",
            (day,),
        )
    db.commit()
    mb.observe(db, object(), None)
    days = [r[0] for r in db.execute("SELECT DISTINCT date FROM mainboard_launch_hit").fetchall()]
    assert len(days) <= MBL_KEEP_DAYS
    assert "2025-01-01" not in days


# ── 资金异动与人气画像 ────────────────────────────────────────────────────────


def test_flow_surge_detected_on_adjacent_snapshot(db):
    _insert_flow(db, main_net=1.0e7)
    mb.observe(db, object(), None)
    assert "资金异动" not in mb.format_terminal_block()

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.3, "percent": 4.0, "main_net": 5.0e7, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)

    block = mb.format_terminal_block()
    assert "— 资金异动（相邻快照增量 ≥ 3000万；近5分钟内优先，仅展示候选）" in block
    assert "增量+4000万" in block and "累计+5000万" in block
    assert mb._state["flow_alerts"]["SZ002187"]["delta"] == 4.0e7
    assert len(mb.snapshot_payload()["flow_surge"]) == 1
    surge, at = db.execute(
        "SELECT flow_surge, flow_surge_at FROM mainboard_launch_hit WHERE symbol='SZ002187'"
    ).fetchone()
    assert (surge, at) == (4.0e7, "10:00:00")


def test_display_order_prefers_flow_surge(db, _reset):
    pool = _pool(("SZ002187", "SZ000001", "SZ000002"))
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ002187", main_net=1.0e8)
    _insert_flow(db, symbol="SZ000001", main_net=9.0e7)
    _insert_flow(db, symbol="SZ000002", main_net=8.0e7)
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ002187", "SZ000001", "SZ000002"]

    _insert_flow(db, symbol="SZ000002", main_net=1.3e8)
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000002", "SZ002187", "SZ000001"]


def test_heat_profile_counts_board_limitups_and_quote(db):
    db.execute("CREATE TABLE leaderboard_log (date TEXT, symbol_snapshot TEXT)")
    for day, pct in (("2026-11-24", 10.0), ("2026-11-25", -1.2), ("2026-11-26", 0.5)):
        db.execute(
            "INSERT INTO daily_kline(symbol,date,open,close,high,low,volume,percent,finalized)"
            " VALUES('SZ002187',?,?,?,?,?,?,?,1)",
            (day, 10.0, 10.0, 10.0, 10.0, 1e6, pct),
        )
    for day in ("2026-11-25", "2026-11-26"):
        db.execute(
            "INSERT INTO leaderboard_log(date,symbol_snapshot) VALUES(?,?)",
            (day, json.dumps([{"symbol": "SZ002187", "name": "广博股份"}], ensure_ascii=False)),
        )
    _insert_flow(db, vol_ratio=1.89, turnover=7.67)
    db.commit()

    stat = mb.heat_profile(db, "2026-11-26", ["SZ002187"])["SZ002187"]
    assert len(stat["board_days"]) == 2
    assert len(stat["limit_days"]) == 1
    assert (stat["vol_ratio"], stat["turnover"]) == (1.89, 7.67)
    assert mb._fmt_heat(stat) == "榜2 涨停1 量比1.89 换手7.67%"


def test_heat_profile_fail_open_without_leaderboard_table(db):
    _insert_flow(db, vol_ratio=2.0, turnover=3.0)
    stat = mb.heat_profile(db, "2026-11-26", ["SZ002187"])["SZ002187"]
    assert stat["board_days"] == set()
    assert stat["vol_ratio"] == 2.0


# ── 跨出口一致性（终端 / 面板 / 存档·AI）────────────────────────────────────


def test_hard_display_filters_exclude_high_pct_extended_negative_net_and_extreme_volume(db, _reset):
    pool = {f"SZ0000{i:02d}": _profile() for i in range(1, 12)}
    pool["SZ000003"]["ret20"] = 0.31
    pool["SZ000004"]["ma20_dev"] = 0.11
    pool["SZ000009"]["zt20"] = 3
    pool["SZ000010"]["ret5"] = 0.15
    pool["SZ000011"]["prev_lianban"] = 1
    pool["SZ000008"].update({"ret20": 0.30, "ma20_dev": 0.10, "zt20": 2, "ret5": 0.10})
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ000001", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="合格甲")
    _insert_flow(db, symbol="SZ000002", percent=8.6, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="贴板乙")
    _insert_flow(db, symbol="SZ000003", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="远端丙")
    _insert_flow(db, symbol="SZ000004", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="偏离丁")
    _insert_flow(db, symbol="SZ000005", percent=6.0, main_net=-1.0e7, vol_ratio=5.0, turnover=10.0, name="流出戊")
    _insert_flow(db, symbol="SZ000006", percent=6.0, main_net=1.0e8, vol_ratio=11.0, turnover=10.0, name="巨量己")
    _insert_flow(db, symbol="SZ000007", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=21.0, name="过热庚")
    _insert_flow(db, symbol="SZ000008", percent=5.0, main_net=2.0e7, name="合格辛")
    _insert_flow(db, symbol="SZ000009", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="多板壬")
    _insert_flow(db, symbol="SZ000010", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="急涨癸")
    _insert_flow(db, symbol="SZ000011", percent=6.0, main_net=1.0e8, vol_ratio=5.0, turnover=10.0, name="昨板子")
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000001", "SZ000008"]
    block = mb.format_terminal_block()
    for sym in (
        "SZ000002",
        "SZ000003",
        "SZ000004",
        "SZ000005",
        "SZ000006",
        "SZ000007",
        "SZ000009",
        "SZ000010",
        "SZ000011",
    ):
        assert sym not in block
    assert "SZ000001" in block and "SZ000008" in block


def test_flow_alert_only_lists_displayed_candidates(db, _reset):
    pool = {"SZ000001": _profile(), "SZ000002": _profile()}
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ000001", percent=4.0, main_net=1.0e7, name="候选甲")
    _insert_flow(db, symbol="SZ000002", percent=10.0, main_net=1.0e7, name="涨停乙")
    mb.observe(db, object(), None)
    _insert_flow(db, symbol="SZ000001", percent=4.0, main_net=5.0e7, name="候选甲")
    _insert_flow(db, symbol="SZ000002", percent=10.0, main_net=5.0e7, name="涨停乙")
    mb.observe(db, object(), None)
    block = mb.format_terminal_block()
    assert "— 资金异动（相邻快照增量 ≥ 3000万；近5分钟内优先，仅展示候选）" in block
    assert "SZ000001" in block and "SZ000002" not in block
    assert "另有 1 条异动未展示：涨停 1" in block
    alerts = mb.snapshot_payload()["flow_surge"]
    assert [a["symbol"] for a in alerts] == ["SZ000001"]


def test_stale_flow_alert_loses_front_priority_but_stays_in_profile(db, monkeypatch, _reset):
    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])
    pool = {"SZ000001": _profile(), "SZ000002": _profile()}
    _reset["pool"]["pool"] = pool
    _insert_flow(db, symbol="SZ000001", percent=4.0, main_net=1.0e7, name="候选甲")
    _insert_flow(db, symbol="SZ000002", percent=4.0, main_net=5.0e7, name="候选乙")
    mb.observe(db, object(), None)
    _insert_flow(db, symbol="SZ000001", percent=4.0, main_net=4.5e7, name="候选甲")
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000001", "SZ000002"]

    clock[0] = datetime(2026, 11, 26, 10, 6, 0, tzinfo=BEIJING_TZ)
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000002", "SZ000001"]
    row = next(r for r in mb._state["rows"] if r["symbol"] == "SZ000001")
    assert row["flow_surge"] == 3.5e7 and row["flow_surge_fresh"] is False
    block = mb.format_terminal_block()
    assert "— 资金异动" not in block
    assert "异动+3500万" in block
    assert mb.snapshot_payload()["flow_surge"] == []


def test_hidden_fresh_alerts_grouped_by_reason(db, _reset):
    pool = {f"SZ00000{i}": _profile() for i in range(1, 10)}
    _reset["pool"]["pool"] = pool
    for sym in pool:
        _insert_flow(db, symbol=sym, percent=4.0, main_net=1.0e7, name=f"股{sym[-1]}")
    mb.observe(db, object(), None)
    _insert_flow(db, symbol="SZ000002", percent=10.0, main_net=6.0e7, name="涨停乙")
    _insert_flow(db, symbol="SZ000003", percent=4.0, main_net=6.0e7, vol_ratio=11.0, name="巨量丙")
    for i in range(4, 10):
        _insert_flow(db, symbol=f"SZ00000{i}", percent=4.0, main_net=6.0e7, name=f"股{i}")
    mb.observe(db, object(), None)
    block = mb.format_terminal_block()
    assert "另有 3 条异动未展示：涨停 1 / 未过硬过滤 1 / 超出前5 1" in block
    assert len(mb.snapshot_payload()["flow_surge"]) == 5


def test_money_formatter_zero_has_no_minus_sign():
    assert mb._fmt_money_bare(0.0) == "+0万"
    assert mb._fmt_money_bare(1.5e8) == "+1.50亿"
    assert mb._fmt_money_bare(-5.0e7) == "-5000万"
    assert mb._fmt_money_bare(None) == "—"


def test_signal_row_exposes_panel_column_keys(db):
    _insert_flow(db)
    mb.observe(db, object(), None)
    row = mb.snapshot_payload()["rows"][0]
    for key in ("symbol", "name", "price", "percent", "stage", "form", "profile", "source", "heat"):
        assert key in row, key
    assert len(mb.COLS_MBL) == 10


def test_archive_stores_display_set_only_and_ai_reads_latest_round(db, monkeypatch, _reset):
    from types import SimpleNamespace

    from scanner.ai_digest import sources
    from scanner.config import MBL_TOP_N

    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])

    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 2)]
    _reset["pool"]["pool"] = _pool(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=1.0e8 + (len(syms) - i) * 1.0e6, name=f"股{i}")
    mb.observe(db, object(), None)

    stored = db.execute("SELECT COUNT(*) FROM mainboard_launch_hit WHERE date='2026-11-26'").fetchone()[0]
    assert stored == MBL_TOP_N
    first_shown = [r["symbol"] for r in mb._display_rows()]

    clock[0] = datetime(2026, 11, 26, 10, 1, 0, tzinfo=BEIJING_TZ)
    _insert_flow(db, symbol=syms[-1], main_net=1.09e8, name=f"股{len(syms) - 1}")
    _insert_flow(db, symbol=syms[-2], main_net=1.085e8, name=f"股{len(syms) - 2}")
    mb.observe(db, object(), None)
    second_shown = [r["symbol"] for r in mb._display_rows()]
    assert second_shown != first_shown
    dropped = [s for s in first_shown if s not in second_shown]
    assert dropped

    all_rows = db.execute("SELECT symbol, last_seen FROM mainboard_launch_hit WHERE date='2026-11-26'").fetchall()
    assert len(all_rows) == MBL_TOP_N + 2
    seen = dict(all_rows)
    assert all(seen[s] == "2026-11-26 10:00:00" for s in dropped)

    info = sources._resolve_mbl(db, SimpleNamespace(date="2026-11-26", limit=None))
    assert [r["symbol"] for r in info["rows"]] == second_shown
    assert info["time"] == "10:01:00"


def test_two_round_turnover_parses_current_hits_only(db, monkeypatch, _reset):
    from scanner.ai_digest.panel import parse_mbl_text
    from scanner.config import MBL_TOP_N

    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])
    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 1)]
    _reset["pool"]["pool"] = _pool(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=1.0e8 + (len(syms) - i) * 1.0e6, name=f"股{i}")
    mb.observe(db, object(), None)
    first = [r["symbol"] for r in mb._display_rows()]

    clock[0] = datetime(2026, 11, 26, 10, 5, 0, tzinfo=BEIJING_TZ)
    _insert_flow(db, symbol="SZ000015", main_net=2.0e8, name="股15")
    mb.observe(db, object(), None)
    second = [r["symbol"] for r in mb._display_rows()]
    dropped = next(s for s in first if s not in second)

    block = mb.format_terminal_block()
    assert "当日进入过" not in block and "已离池" not in block and "最后可见" not in block
    assert dropped not in second and "departed" not in mb.snapshot_payload()

    text = f"## 快照 2026-11-26 10:05\n\n```text\n{block}\n```\n"
    parsed = parse_mbl_text(text)
    assert parsed is not None
    assert [r["symbol"] for r in parsed.rows] == second
