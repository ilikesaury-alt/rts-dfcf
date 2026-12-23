"""主板连扳启动点观察区（四源并列：洗盘池/飙升榜/涨停池/横截面）行为与展示/存档契约。

口径依据 docs/research/mbl-launch-startup-2026-12.md 与 2026-12-16 四源决策：
  · 四源各过同一套判据（T-2≤-7% 且 -8%<T-1≤+5% 且 形态 B/C 且 主板非 ST）；
  · 跨源去重保留 `SOURCE_ORDER` 首源；展示排序：异动增量 → 主力净额 → 代码；
  · 阶段：当日涨幅 ≥5% ⇒ 已启动；否则待启动；行情缺失 ⇒ 单列「行情未就绪」；
  · 数据缺失（来源 None/表不可读）该源 stale 留痕，不改用其他候选口径；
  · 存档只写展示集（终端屏幕上那几只）⇒ AI 读 `last_seen` 最大一批即终端最近一轮。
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
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


def _pool(**extra):
    base = {
        "SZ002187": {
            "wash_date": "2026-11-24",
            "wash_pct": -8.5,
            "settle_date": "2026-11-25",
            "settle_pct": -1.2,
            "form": "C",
            "form_note": "距10日高-15%",
        }
    }
    base.update(extra)
    return base


def _insert_flow(db, symbol="SZ002187", date="2026-11-26", **kw):
    payload = {"price": 9.30, "percent": 4.0, "main_net": 1.2e8, "name": "广博股份"}
    payload.update(kw)
    db.execute(
        "INSERT INTO market_extra_cache(symbol,data_type,date,payload_json) VALUES(?,?,?,?)",
        (symbol, "fund_flow", date, json.dumps(payload, ensure_ascii=False)),
    )
    db.commit()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    mb._state.clear()
    mb._state.update(copy.deepcopy(_INITIAL))
    mb._state["flow_prev"] = {}
    mb._state["flow_alerts"] = {}
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(
        mb,
        "now_beijing",
        lambda: datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ),
    )
    monkeypatch.setattr(mb.mbl_wash_pool, "wash_pool", lambda conn: _pool())
    monkeypatch.setattr(mb, "register_fund_flow_codes", lambda codes: None)
    monkeypatch.setattr(mb.mbl_universe, "request_warmup", lambda: None)
    monkeypatch.setattr(mb.mbl_universe, "universe", lambda: None)
    yield


# ── 观察与展示 ───────────────────────────────────────────────────────────────


def test_observe_renders_pending_with_wash_profile(db):
    _insert_flow(db)
    mb.observe(db, object(), None)

    assert mb._state["source"] == "洗盘池"
    assert mb._state["candidates"] == 1
    assert len(mb._state["rows"]) == 1
    row = mb._state["rows"][0]
    assert row["symbol"] == "SZ002187"
    assert row["stage"] == "待启动"
    assert row["form"] == "C 深度调整"
    assert "洗盘后企稳" in row["profile"]
    assert "-8.50%" in row["profile"]
    assert "主力+1.20亿" in row["profile"]

    block = mb.format_terminal_block()
    assert block.startswith("◆ 主板连扳启动点")
    assert "样本 洗盘池" in block
    assert "核对 1 只 · 命中 1 只" in block
    assert "— 待启动（结构成立·今日未拉升）" in block
    assert "— 已启动" not in block
    assert "SZ002187" in block

    payload = mb.snapshot_payload()
    assert payload["enabled"] is True
    assert payload["rows"][0]["symbol"] == "SZ002187"
    assert payload["rows"][0]["stage"] == "待启动"
    assert len(payload["pending"]) == 1
    assert payload["started"] == []


def test_started_stage_when_current_pct_reaches_threshold(db):
    _insert_flow(db, percent=6.5, price=9.9)
    mb.observe(db, object(), None)

    row = mb._state["rows"][0]
    assert row["stage"] == "已启动"
    block = mb.format_terminal_block()
    assert "— 已启动（今日已拉升·确认）" in block
    assert "— 待启动" not in block
    payload = mb.snapshot_payload()
    assert len(payload["started"]) == 1 and payload["pending"] == []


def test_block_is_parseable_by_ai_panel(db):
    """终端块 → `ai_digest.panel.parse_mbl_text` 契约（标题/检查/命中/分段/口径行）。"""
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
    assert parsed.note.startswith("待启动 = ")


def test_empty_pool_prints_zero_trace(db):
    """池合法为空 ⇒ 也要留痕（区分「跑了没符合票」与「这层没跑」）。"""
    mb.mbl_wash_pool.wash_pool = lambda conn: {}
    mb.observe(db, object(), None)
    assert mb._state["candidates"] == 0 and mb._state["rows"] == []
    block = mb.format_terminal_block()
    assert block.startswith("◆ 主板连扳启动点")
    assert "样本 洗盘池 0 只" in block
    assert "无符合洗盘后企稳" in block
    assert "— 待启动" not in block


def test_stale_pool_prints_explicit_warning(db):
    """数据未就绪（None）⇒ 显式 stale 告警，不产出信号、不换候选源。"""
    mb.mbl_wash_pool.wash_pool = lambda conn: None
    mb.observe(db, object(), None)
    assert mb._state["stale"] is True
    assert mb._state["rows"] == []
    block = mb.format_terminal_block()
    assert "⚠ 洗盘池数据未就绪" in block
    assert mb.snapshot_payload()["stale"] is True


def test_no_pool_observation_prints_nothing(db):
    """observe 还没跑过（time 为空）⇒ 整块不打印。"""
    assert mb.format_terminal_block() == ""


def test_disabled_prints_nothing_and_skips_observe(db, monkeypatch):
    monkeypatch.setattr(mb, "MBL_ENABLED", False)
    mb.observe(db, object(), None)
    assert mb._state["rows"] == []
    assert mb.format_terminal_block() == ""
    assert mb.snapshot_payload() == {"enabled": False}


def test_registers_pool_codes_for_fund_flow(db, monkeypatch):
    """洗盘票多不在涨停/创业板全集内 ⇒ 必须注册进资金流取数域，否则无实时价。"""
    registered: list[str] = []
    monkeypatch.setattr(mb, "register_fund_flow_codes", lambda codes: registered.extend(codes))
    mb.observe(db, object(), None)
    assert registered == ["SZ002187"]


def test_pool_is_truncated_by_depth_with_explicit_count(db, monkeypatch):
    """池超上限：按洗盘深度升序截断，块头报未核对数。"""

    monkeypatch.setattr(mb, "MBL_WASH_POOL_MAX", 2)
    pool = {}
    for i in range(4):
        pool[f"SZ00000{i}"] = {
            "wash_date": "2026-11-24",
            "wash_pct": -7.0 - i,
            "settle_date": "2026-11-25",
            "settle_pct": -1.0,
            "form": "B",
            "form_note": "涨停后整理",
        }
        _insert_flow(db, symbol=f"SZ00000{i}")
    mb.mbl_wash_pool.wash_pool = lambda conn: pool
    mb.observe(db, object(), None)
    assert mb._state["candidates"] == 2
    assert mb._state["truncated"] == 2
    assert sorted(r["symbol"] for r in mb._state["rows"]) == ["SZ000002", "SZ000003"]
    block = mb.format_terminal_block()
    assert "另有 2 只未核对" in block


def test_flow_gate_removed_all_candidates_pass(db):
    """主力净额为负、缺快照都不再剔除候选；净额只作画像展示。"""
    pool = {}
    for sym in ("SZ000001", "SZ000002", "SZ000003"):
        pool[sym] = {
            "wash_date": "2026-11-24",
            "wash_pct": -8.0,
            "settle_date": "2026-11-25",
            "settle_pct": -1.0,
            "form": "B",
            "form_note": "涨停后整理",
        }
    _insert_flow(db, symbol="SZ000001", main_net=1.2e8)
    _insert_flow(db, symbol="SZ000002", main_net=-5.0e6)
    mb.mbl_wash_pool.wash_pool = lambda conn: pool
    mb.observe(db, object(), None)

    assert sorted(r["symbol"] for r in mb._state["rows"]) == ["SZ000001", "SZ000002", "SZ000003"]
    assert "flow_below" not in mb._state and "flow_missing" not in mb._state
    assert sorted(h[0] for h in _hits(db)) == ["SZ000001", "SZ000002", "SZ000003"]

    block = mb.format_terminal_block()
    assert "命中 3 只" in block
    assert "主力-500万" in block and "资金—" in block
    assert "主力未达" not in block and "快照缺" not in block and "资金门槛" not in block


def test_no_flow_snapshot_still_lists_candidates(db):
    mb.observe(db, object(), None)  # 无任何快照 ⇒ 洗盘候选照常推出
    assert len(mb._state["rows"]) == 1
    block = mb.format_terminal_block()
    assert "命中 1 只" in block
    assert "SZ002187" in block
    assert "快照缺" not in block


def test_hit_count_and_histogram_not_capped_by_display_limit(db):
    from scanner.config import MBL_TOP_N

    pool = {}
    for i in range(MBL_TOP_N + 1):
        sym = f"SZ00001{i}"
        _insert_flow(db, symbol=sym, percent=4.0)
        pool[sym] = {
            "wash_date": "2026-11-24",
            "wash_pct": -8.0,
            "settle_date": "2026-11-25",
            "settle_pct": -1.0,
            "form": "C",
            "form_note": "距10日高-15%",
        }
    mb.mbl_wash_pool.wash_pool = lambda conn: pool
    mb.observe(db, object(), None)

    assert len(mb._state["rows"]) == MBL_TOP_N + 1, "状态存全量"
    block = mb.format_terminal_block()
    assert f"命中 {MBL_TOP_N + 1} 只" in block
    assert f"（展示前 {MBL_TOP_N}，共 {MBL_TOP_N + 1} 只）" in block
    assert block.count("SZ00001") == MBL_TOP_N
    assert f"C 深度调整×{MBL_TOP_N + 1}" in block

    payload = mb.snapshot_payload()
    assert payload["hits"] == MBL_TOP_N + 1
    assert len(payload["rows"]) == MBL_TOP_N


# ── 规则单源与说明 ────────────────────────────────────────────────────────────


def test_note_is_derived_from_config():
    from scanner.config import (
        MBL_STARTED_MIN_PCT,
        MBL_TOP_N,
        MBL_WASH_FORMS,
        MBL_WASH_T1_MAX_PCT,
        MBL_WASH_T1_MIN_PCT,
        MBL_WASH_T2_MAX_PCT,
    )

    text = mb.note()
    for v in (MBL_WASH_T2_MAX_PCT, MBL_WASH_T1_MIN_PCT, MBL_WASH_T1_MAX_PCT, MBL_STARTED_MIN_PCT):
        assert f"{v:g}" in text, f"阈值 {v} 未出现在说明里"
    for form in MBL_WASH_FORMS:
        assert form in text
    assert "3000万" not in text and "资金" not in text
    assert f"展示前 {MBL_TOP_N} 只" in text
    assert text.startswith("待启动 = ")


def test_single_source_rules_reexported():
    """规则单源在 `mbl_rules`；观察区只 re-export，不存在第二份实现。"""
    from scanner import mbl_rules as mr

    assert mb._is_mainboard is mr.is_mainboard
    assert mb.classify_form is mr.classify_form
    assert mb.form_label is mr.form_label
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
    assert mb._is_mainboard("00100", "某港股") is False  # 港股 5 位码
    assert mb._is_mainboard("SZ159509", "ETF") is False
    assert mb._is_mainboard("SH513100", "ETF") is False
    assert mb._is_mainboard("SH600001", "*ST海润") is False
    assert mb._is_mainboard("SH600001", "退市海润") is False


def test_form_label_unknown_falls_back():
    assert mb.form_label("C") == "C 深度调整"
    assert mb.form_label("Z") == "Z"


# ── 观察存档（m033：今日累计）────────────────────────────────────────────────


def _hits(db, date="2026-11-26"):
    return db.execute(
        "SELECT symbol, name, round_time, first_stage, first_percent, form, profile, main_net,"
        " last_stage, last_percent, last_seen, source FROM mainboard_launch_hit"
        " WHERE date=? ORDER BY symbol",
        (date,),
    ).fetchall()


def test_hit_is_persisted_with_frozen_first_columns(db):
    _insert_flow(db, percent=4.0)
    mb.observe(db, object(), None)  # 10:00，+4% ⇒ 待启动

    rows = _hits(db)
    assert len(rows) == 1
    sym, name, t0, stage0, pct0, form, profile, net0, last_stage, last_pct, _seen, _source = rows[0]
    assert sym == "SZ002187" and name == "广博股份" and t0 == "10:00:00"
    assert stage0 == "待启动" and pct0 == 4.0
    assert form == "C" and "洗盘后企稳" in profile and net0 == 1.2e8

    # 下一轮涨到 6.5% ⇒ 已启动；首写冻结列不得改写
    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.9, "percent": 6.5, "main_net": 1.5e8, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)

    rows = _hits(db)
    assert len(rows) == 1, "一票一天一行"
    sym, name, t0, stage0, pct0, _form, _profile, net0, last_stage, last_pct, seen, _source = rows[0]
    assert (stage0, pct0) == ("待启动", 4.0)
    assert net0 == 1.2e8
    assert (last_stage, last_pct) == ("已启动", 6.5)
    assert seen.startswith("2026-11-26 10:00:00")


def test_missing_first_round_fields_are_backfilled_once(db):
    """首轮快照只有主力净额（过门槛）而缺名称/涨幅/价格 ⇒ 冻结列落 NULL；
    下一轮到位补全一次（COALESCE），之后不再改写。"""
    _insert_flow(db, name=None, price=None, percent=None, main_net=3.5e7)
    mb.observe(db, object(), None)
    _sym, name, _t0, _stage0, pct0, _form, _profile, net0, _ls, _lp, _seen, _source = _hits(db)[0]
    assert name is None and pct0 is None and net0 == 3.5e7

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.3, "percent": 4.0, "main_net": 3.5e7, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)
    _sym, name, _t0, _stage0, pct0, _form, _profile, net0, _ls, _lp, _seen, _source = _hits(db)[0]
    assert name == "广博股份" and pct0 == 4.0 and net0 == 3.5e7

    # 第三轮变化不得改写已补齐的冻结列
    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.9, "percent": 6.5, "main_net": 4.0e7, "name": "广博股份"}, ensure_ascii=False),),
    )
    db.commit()
    mb.observe(db, object(), None)
    _s, _n, _t, _st, pct0, _f, _p, net0, last_stage, last_pct, _s2, _source = _hits(db)[0]
    assert pct0 == 4.0 and net0 == 3.5e7
    assert (last_stage, last_pct) == ("已启动", 6.5)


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
    assert "主板连扳启动点" in mb.format_terminal_block()


def test_load_hits_returns_labels_and_old_days_are_pruned(db):
    _insert_flow(db)
    mb.observe(db, object(), None)

    hits = mb.load_hits(db, "2026-11-26")
    assert len(hits) == 1
    assert hits[0]["form"] == "C 深度调整", "DB 存字母，读侧用 MBL_FORM_LABELS 单源还原"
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


# ── 多源候选（四源同一套判据·分源展示·分源存档）────────────────────────────


def test_board_source_uses_same_rules(db):
    """飙升榜候选过同一套判据，命中行带来源并按源分节展示。"""
    for d, pct, close in (
        ("2026-11-23", 10.0, 10.0),
        ("2026-11-24", -8.5, 9.15),
        ("2026-11-25", -1.0, 9.06),
    ):
        db.execute(
            "INSERT INTO daily_kline(symbol,date,open,close,high,low,volume,percent,finalized)"
            " VALUES(?,?,?,?,?,?,?,?,1)",
            ("SZ000001", d, close, close, close, close, 1e6, pct),
        )
    _insert_flow(db, symbol="SZ000001", name="榜单主板票")
    db.commit()
    mb.observe(db, object(), [{"symbol": "SZ000001", "name": "榜单主板票"}])

    board = mb._state["sources"]["飙升榜"]
    assert board["hits"] == 1 and board["rows"][0]["source"] == "飙升榜"
    assert board["rows"][0]["form"] == "B 涨停后回调"
    block = mb.format_terminal_block()
    assert "榜单主板票" in block and "· 飙升榜" in block
    assert all(r["source"] in ("洗盘池", "飙升榜", "涨停池", "横截面") for r in mb._state["rows"])
    assert _hits(db)[0][-1] in ("洗盘池", "飙升榜")


def test_all_four_sources_reported(db):
    """未就绪的源也要留痕：涨停池 None、横截面表缺失 ⇒ 各自小节报未就绪。"""
    mb.observe(db, object(), None)
    payload = mb.snapshot_payload()
    assert set(payload["sources"]) == {"洗盘池", "飙升榜", "涨停池", "横截面"}
    assert payload["sources"]["涨停池"]["stale"] is True
    assert payload["sources"]["横截面"]["hits"] == 0
    block = mb.format_terminal_block()
    head = block.splitlines()[0]
    for name in ("洗盘池", "飙升榜", "涨停池", "横截面"):
        assert name in head


def test_duplicate_across_sources_is_not_displayed_twice(db):
    """同票多源命中：首源展示，后续源只报重复数，面板载荷同步去重。"""
    for d, pct, close in (
        ("2026-11-23", 10.0, 10.0),
        ("2026-11-24", -8.5, 9.15),
        ("2026-11-25", -1.0, 9.06),
    ):
        db.execute(
            "INSERT INTO daily_kline(symbol,date,open,close,high,low,volume,percent,finalized)"
            " VALUES(?,?,?,?,?,?,?,?,1)",
            ("SZ002187", d, close, close, close, close, 1e6, pct),
        )
    _insert_flow(db)
    db.commit()
    mb.observe(db, object(), [{"symbol": "SZ002187", "name": "广博股份"}])

    block = mb.format_terminal_block()
    assert block.count("SZ002187") == 1
    assert "跨源重复 1 次" in block
    payload = mb.snapshot_payload()
    assert payload["sources"]["飙升榜"]["hits"] == 1
    assert payload["sources"]["飙升榜"]["shown"] == 0
    assert payload["sources"]["飙升榜"]["rows"] == []


# ── 早盘快照未落库时的批量报价补齐 ────────────────────────────────────────────


class _LiveAdapter:
    def __init__(self, quotes):
        self.quotes = quotes
        self.calls: list[list[str]] = []

    def fetch_hot_quotes_batch(self, symbols):
        self.calls.append(list(symbols))
        return {s: self.quotes[s] for s in symbols if s in self.quotes}


def test_live_batch_quotes_fill_missing_snapshot(db):
    """f62 当日快照尚未落库时，一次批量报价补齐名称/价格/涨幅并重判阶段。"""
    adapter = _LiveAdapter(
        {"SZ002187": {"name": "广博股份", "current": 9.9, "percent": 6.5}}
    )
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert adapter.calls == [["SZ002187"]]
    assert (row["name"], row["price"], row["percent"]) == ("广博股份", 9.9, 6.5)
    assert row["stage"] == "已启动" and row["unready"] is False


def test_live_quote_fills_turnover_and_detail_fills_vol_ratio(db):
    """f62 快照缺失时，雪球批量报价补换手、单票 detail 补量比（资金仍留空）。"""
    adapter = _LiveAdapter({"SZ002187": {"name": "广博股份", "current": 10.5, "percent": 6.5, "turnover_rate": 3.4}})
    details: list[str] = []

    def _detail(symbol):
        details.append(symbol)
        return {"volume_ratio": 1.8} if symbol == "SZ002187" else {}

    adapter.fetch_hot_quote_detail = _detail
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert "量比1.80 换手3.40%" in row["heat"]
    assert details == ["SZ002187"]
    assert row["main_net"] is None

    block = mb.format_terminal_block()
    assert "— 已启动（今日已拉升·确认）" in block
    assert "行情未就绪" not in block
    assert mb.snapshot_payload()["unready"] == []


def test_rows_still_missing_quotes_are_listed_separately(db):
    """批量报价也未覆盖的票单列「行情未就绪」，不混进两阶段分组。"""
    adapter = _LiveAdapter({})
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert row["unready"] is True
    block = mb.format_terminal_block()
    assert "— 行情未就绪（批量报价未覆盖，不判阶段）" in block
    assert "— 待启动" not in block and "— 已启动" not in block
    assert "1. SZ002187 — — —% |" in block, "名称回退成代码时不重复显示代码"

    payload = mb.snapshot_payload()
    assert payload["pending"] == [] and payload["started"] == []
    assert len(payload["unready"]) == 1 and payload["rows"][0]["unready"] is True

    from scanner.ai_digest.panel import parse_mbl_text

    parsed = parse_mbl_text(f"```text\n{block}\n```")
    assert parsed is not None and parsed.rows[0]["阶段"] == "行情未就绪"


def test_live_quote_failure_is_fail_open(db):
    import requests

    class _BrokenAdapter:
        def fetch_hot_quotes_batch(self, symbols):
            raise requests.Timeout("upstream down")

    mb.observe(db, _BrokenAdapter(), None)
    assert len(mb._state["rows"]) == 1
    assert mb._state["rows"][0]["unready"] is True


def test_snapshot_fields_with_snowball_quotes(db):
    """f62 快照提供资金/量比/换手，雪球报价覆盖现价/涨幅并重判阶段。"""
    _insert_flow(db, price=9.3, percent=4.0, main_net=1.0e8, vol_ratio=1.0, turnover=2.0)
    adapter = _LiveAdapter({"SZ002187": {"name": "广博股份", "current": 10.5, "percent": 6.5}})
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert (row["price"], row["percent"], row["main_net"]) == (10.5, 6.5, 1.0e8)
    assert row["stage"] == "已启动"
    assert "-8.50%" in row["profile"] and "主力+1.00亿" in row["profile"]
    assert "量比1.00 换手2.00%" in row["heat"]

    block = mb.format_terminal_block()
    assert "10.50 +6.50%" in block
    assert "主力+1.00亿" in block
    payload = mb.snapshot_payload()
    assert payload["rows"][0]["percent"] == 6.5
    assert payload["started"] and not payload["pending"]


def test_snowball_quote_overrides_stale_pct(db):
    """雪球报价覆盖 f62 陈旧涨幅：已涨停票按实时涨幅判阶段。"""
    _insert_flow(db, price=33.2, percent=1.37, main_net=4.55e8)
    adapter = _LiveAdapter({"SZ002187": {"name": "九阳股份", "current": 36.52, "percent": 10.0}})
    mb.observe(db, adapter, None)

    row = mb._state["rows"][0]
    assert (row["price"], row["percent"]) == (36.52, 10.0)
    assert row["stage"] == "已启动"
    assert "36.52 +10.00%" in mb.format_terminal_block()


def test_heat_profile_counts_board_limitups_and_quote(db):
    """人气画像只读本地库：上榜天数 / 涨停天数 / 当日量比换手。"""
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
    """榜单表缺失时只丢上榜次数，其余字段照常返回。"""
    _insert_flow(db, vol_ratio=2.0, turnover=3.0)
    stat = mb.heat_profile(db, "2026-11-26", ["SZ002187"])["SZ002187"]
    assert stat["board_days"] == set()
    assert stat["vol_ratio"] == 2.0


def test_display_order_prefers_flow_surge(db):
    """前 N 只按相邻快照增量优先，其次累计净额；增量来自后写入的同日行。"""
    pool = _pool()
    for sym in ("SZ000001", "SZ000002"):
        pool[sym] = {
            "wash_date": "2026-11-24",
            "wash_pct": -8.5,
            "settle_date": "2026-11-25",
            "settle_pct": -1.2,
            "form": "C",
            "form_note": "距10日高-15%",
        }
    mb.mbl_wash_pool.wash_pool = lambda conn: pool
    _insert_flow(db, symbol="SZ002187", main_net=1.0e8)
    _insert_flow(db, symbol="SZ000001", main_net=9.0e7)
    _insert_flow(db, symbol="SZ000002", main_net=8.0e7)
    mb.observe(db, object(), None)
    assert [r["symbol"] for r in mb._state["rows"]] == ["SZ002187", "SZ000001", "SZ000002"]

    _insert_flow(db, symbol="SZ000002", main_net=1.3e8)  # 增量 +5000万
    mb.observe(db, object(), None)
    assert mb._state["rows"][0]["symbol"] == "SZ000002"
    assert [r["symbol"] for r in mb._display_rows()] == ["SZ000002", "SZ002187", "SZ000001"]


def test_flow_surge_detected_on_adjacent_snapshot(db):
    """相邻 f62 快照增量达阈值即告警；首轮没有基准不报。"""
    _insert_flow(db, main_net=1.0e7)
    mb.observe(db, object(), None)
    assert "资金异动" not in mb.format_terminal_block()

    db.execute(
        "UPDATE market_extra_cache SET payload_json=?",
        (json.dumps({"price": 9.3, "percent": 4.0, "main_net": 5.0e7, "name": "广博股份"}),),
    )
    db.commit()
    mb.observe(db, object(), None)

    block = mb.format_terminal_block()
    assert "— 资金异动（相邻快照增量 ≥ 3000万）" in block
    assert "增量+4000万" in block and "累计+5000万" in block
    assert mb._state["flow_alerts"]["SZ002187"]["delta"] == 4.0e7
    assert len(mb.snapshot_payload()["flow_surge"]) == 1

    surge, at = db.execute(
        "SELECT flow_surge, flow_surge_at FROM mainboard_launch_hit WHERE symbol='SZ002187'"
    ).fetchone()
    assert (surge, at) == (4.0e7, "10:00:00")


# ── 跨出口一致性（终端 / 面板 / 存档·AI）────────────────────────────────────


def _pool_rows(symbols: list[str]) -> dict[str, dict]:
    return {
        sym: {
            "wash_date": "2026-11-24",
            "wash_pct": -8.0,
            "settle_date": "2026-11-25",
            "settle_pct": -1.0,
            "form": "B",
            "form_note": "涨停后整理",
        }
        for sym in symbols
    }


def test_money_formatter_zero_has_no_minus_sign():
    assert mb._fmt_money_bare(0.0) == "+0万"
    assert mb._fmt_money_bare(1.5e8) == "+1.50亿"
    assert mb._fmt_money_bare(-5.0e7) == "-5000万"
    assert mb._fmt_money_bare(None) == "—"


def test_dedupe_prefers_source_order_regardless_of_input_order():
    """同一 symbol 撞源时保留 `SOURCE_ORDER` 里最靠前源，与源/排序键无关。"""
    wash = {"symbol": "SZ000001", "source": "洗盘池", "main_net": 1.0, "profile": "洗"}
    board = {"symbol": "SZ000001", "source": "飙升榜", "main_net": 1.0, "profile": "榜"}
    assert [r["source"] for r in mb._dedupe_rows([board, wash])] == ["洗盘池"]
    assert [r["source"] for r in mb._dedupe_rows([wash, board])] == ["洗盘池"]


def test_payload_sources_partition_the_display_set(db):
    from scanner.config import MBL_TOP_N

    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 2)]
    mb.mbl_wash_pool.wash_pool = lambda conn: _pool_rows(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=(len(syms) - i) * 1.0e7)
    mb.observe(db, object(), None)

    payload = mb.snapshot_payload()
    shown_total = sum(s["shown"] for s in payload["sources"].values())
    assert shown_total == len(payload["rows"]) == MBL_TOP_N
    for name, s in payload["sources"].items():
        assert len(s["rows"]) == s["shown"]
        assert all(r["source"] == name for r in s["rows"])
    assert payload["summary"] == mb._summary_text()
    assert mb.format_terminal_block().splitlines()[0].endswith(payload["summary"])
    assert "missing" not in payload and "flow_missing" not in payload


def test_signal_row_exposes_panel_column_keys(db):
    """面板行键与 `COLS_MBL` / 前端 `MBL_CELLS` 一一对应（少一个就静默空白格）。"""
    _insert_flow(db)
    mb.observe(db, object(), None)
    row = mb.snapshot_payload()["rows"][0]
    for key in ("symbol", "name", "price", "percent", "stage", "form", "profile", "source", "heat"):
        assert key in row, key
    assert len(mb.COLS_MBL) == 10


def test_archive_stores_display_set_only_and_dropped_rows_freeze(db, monkeypatch):
    """存档每轮只写展示集：掉出前 N 的票保留行但 `last_seen` 不再前移 ⇒
    `last_seen` 最大一批即终端最近一轮（AI 读侧契约）。"""
    from types import SimpleNamespace

    from scanner.ai_digest import sources
    from scanner.config import MBL_TOP_N

    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])

    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 2)]
    mb.mbl_wash_pool.wash_pool = lambda conn: _pool_rows(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=1.0e8 + (len(syms) - i) * 1.0e6)
    mb.observe(db, object(), None)

    stored = db.execute("SELECT COUNT(*) FROM mainboard_launch_hit WHERE date='2026-11-26'").fetchone()[0]
    assert stored == MBL_TOP_N
    first_shown = [r["symbol"] for r in mb._display_rows()]

    # 第二轮：末尾两只净额微升进入前 N（增量 < 3000万，不触发异动告警）
    clock[0] = datetime(2026, 11, 26, 10, 1, 0, tzinfo=BEIJING_TZ)
    _insert_flow(db, symbol=syms[-1], main_net=1.09e8)
    _insert_flow(db, symbol=syms[-2], main_net=1.085e8)
    mb.observe(db, object(), None)
    second_shown = [r["symbol"] for r in mb._display_rows()]
    assert second_shown != first_shown
    dropped = [s for s in first_shown if s not in second_shown]
    assert dropped

    all_rows = db.execute("SELECT symbol, last_seen FROM mainboard_launch_hit WHERE date='2026-11-26'").fetchall()
    assert len(all_rows) == MBL_TOP_N + 2, "累计行保留"
    seen = dict(all_rows)
    assert all(seen[s] == "2026-11-26 10:00:00" for s in dropped), "掉出展示的票 last_seen 不前移"

    info = sources._resolve_mbl(db, SimpleNamespace(date="2026-11-26", limit=None))
    assert [r["symbol"] for r in info["rows"]] == second_shown, "AI 素材 = 终端展示集且同顺序"
    assert info["time"] == "10:01:00"


# ── 当日进入过（已离池）─────────────────────────────────────────────────────


def _two_round_turnover(db, monkeypatch, bump_symbol: str):
    """首轮展示前 N；次轮抬高 `bump_symbol` 净额，令首轮末位掉出展示。"""
    from scanner.config import MBL_TOP_N

    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])
    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 1)]
    mb.mbl_wash_pool.wash_pool = lambda conn: _pool_rows(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=1.0e8 + (len(syms) - i) * 1.0e6)
    mb.observe(db, object(), None)
    first = [r["symbol"] for r in mb._display_rows()]

    clock[0] = datetime(2026, 11, 26, 10, 5, 0, tzinfo=BEIJING_TZ)
    _insert_flow(db, symbol=bump_symbol, main_net=2.0e8)
    mb.observe(db, object(), None)
    return first, [r["symbol"] for r in mb._display_rows()]


def test_departed_section_lists_dropped_stock_with_last_seen(db, monkeypatch):
    first, second = _two_round_turnover(db, monkeypatch, bump_symbol="SZ000015")
    dropped = next(s for s in first if s not in second)

    block = mb.format_terminal_block()
    assert "— 当日进入过（已离池，1 只）" in block
    assert f"· {dropped}" in block
    assert "最后可见 10:00:00" in block
    assert [h["symbol"] for h in mb._state["departed"]] == [dropped]
    assert [h["symbol"] for h in mb.snapshot_payload()["departed"]] == [dropped]
    assert dropped not in second


def test_departed_section_absent_on_first_round(db, monkeypatch):
    from scanner.config import MBL_TOP_N

    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N)]
    mb.mbl_wash_pool.wash_pool = lambda conn: _pool_rows(syms)
    for sym in syms:
        _insert_flow(db, symbol=sym)
    mb.observe(db, object(), None)

    assert mb._state["departed"] == []
    assert "当日进入过" not in mb.format_terminal_block()


def test_truncated_previously_displayed_hit_is_marked_departed(db, monkeypatch):
    """掉出展示上限即「已离池」，即使仍是当前命中票。"""
    from scanner.config import MBL_TOP_N

    clock = [datetime(2026, 11, 26, 10, 0, 0, tzinfo=BEIJING_TZ)]
    monkeypatch.setattr(mb, "now_beijing", lambda: clock[0])
    syms = [f"SZ00001{i}" for i in range(MBL_TOP_N + 1)]
    mb.mbl_wash_pool.wash_pool = lambda conn: _pool_rows(syms)
    for i, sym in enumerate(syms):
        _insert_flow(db, symbol=sym, main_net=1.0e8 + (len(syms) - i) * 1.0e6)
    mb.observe(db, object(), None)

    clock[0] = datetime(2026, 11, 26, 10, 5, 0, tzinfo=BEIJING_TZ)
    _insert_flow(db, symbol=syms[-1], main_net=1.025e8)
    mb.observe(db, object(), None)

    shown = {r["symbol"] for r in mb._display_rows()}
    hits = {r["symbol"] for r in mb._state["rows"]}
    truncated = hits - shown
    assert truncated, "存在被展示上限截断的命中票"
    assert {h["symbol"] for h in mb._state["departed"]} == truncated
    assert "当日进入过" in mb.format_terminal_block()


def test_departed_rows_not_parsed_as_current_hits(db, monkeypatch):
    from scanner.ai_digest.panel import parse_mbl_text

    _first, second = _two_round_turnover(db, monkeypatch, bump_symbol="SZ000015")
    block = mb.format_terminal_block()
    text = f"## 快照 2026-11-26 10:05\n\n```text\n{block}\n```\n"
    parsed = parse_mbl_text(text)

    assert parsed is not None
    assert [r["symbol"] for r in parsed.rows] == second
    assert not any("最后可见" in r["画像"] for r in parsed.rows)
