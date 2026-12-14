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
    # 候选源换代（2026-12-14）：默认让池「未就绪」⇒ 走飙升榜兜底路径（原有用例口径不变），
    # 并挡住后台预热线程（否则单测会真发 THS 请求）。池路径由专门用例显式指定。
    monkeypatch.setattr(mb.mbl_universe, "request_warmup", lambda: None)
    monkeypatch.setattr(mb.mbl_universe, "universe", lambda: None)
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
    assert "检查 1 只 |" in block
    assert "命中 0 只" in block
    # 不得出现段标题（空段会污染 `—` 段解析，且段标题后必须有行）。
    assert "— 启动点" not in block


def test_no_mainboard_candidates_prints_nothing(db):
    """飙升榜没有主板票 ⇒ 检查数归零、整块不打印（避免空噪音）。"""
    board = [{"symbol": "SZ300001", "name": "创业板", "percent": 10.0}]
    mb.observe(db, _Adapter(_bars()), board)
    assert mb._state["checked"] == 0
    assert mb.format_terminal_block() == ""


# ── 输入校验 / 统计口径 / 数据缺口 ─────────────────────────────────────────────


class _SleepyAdapter:
    """每只票睡 `delay` 秒的适配器（量并发，不量实现）。"""

    def __init__(self, delay, bars):
        self.delay = delay
        self.bars = bars
        self.calls = []

    def fetch_kline(self, symbol, days=15):
        import time

        self.calls.append(symbol)
        time.sleep(self.delay)
        return self.bars


class _BoomAdapter:
    """只对指定票抛错的适配器（其余照常）。"""

    def __init__(self, boom, bars):
        self.boom = set(boom)
        self.bars = bars

    def fetch_kline(self, symbol, days=15):
        if symbol in self.boom:
            raise OSError("kline down")
        return self.bars


def test_hk_five_digit_code_is_not_mainboard(db):
    """榜单里混有港股（5 位码 `00100`）—— 不许被当成「001 深主板」。

    实测 2026-12-11 飙升榜 32 条里有 `00100`/`03993`/`06651` 与 7 只 ETF；旧实现
    取后 6 位做前缀判定，`00100` 命中「001」⇒ 白取一次 K 线，还计入 checked 与形态分布。
    """
    assert mb._is_mainboard("00100") is False
    assert mb._is_mainboard("SZ000158") is True
    assert mb._is_mainboard("SZ159509") is False  # ETF
    assert mb._is_mainboard("SH513100") is False  # ETF

    board = [
        {"symbol": "00100", "name": "某港股", "percent": 9.9},
        {"symbol": "SZ000158", "name": "常山北明", "percent": 1.0, "current": 10.0},
    ]
    mb.observe(db, _Adapter(_bars()), board)
    assert mb._state["candidates"] == 1, "港股不得进候选"


def test_delisting_name_is_excluded(db):
    """退市整理期的票不该出现在「启动点」里。"""
    assert mb._is_mainboard("SH600001", "退市海润") is False
    assert mb._is_mainboard("SH600001", "*ST海润") is False
    assert mb._is_mainboard("SH600001", "海润光伏") is True


def test_hit_count_is_not_capped_by_display_limit(db):
    """命中数 > MBL_TOP_N 时，块头/形态分布必须是**真实**命中数。

    以前 `observe` 直接存 `rows[:MBL_TOP_N]`，块头再打 `len(rows)`
    ⇒ 命中 6 只显示「命中 5 只」，形态分布也少算一只（统计口径被展示上限污染）。
    """
    from scanner.config import MBL_TOP_N

    syms = [f"SZ00000{i}" for i in range(1, MBL_TOP_N + 2)]  # TOP_N+1 只
    board = []
    for s in syms:
        _insert_flow(db, symbol=s, price=9.3, percent=4.0, main_net=1.2e8)
        board.append({"symbol": s, "name": f"票{s[-1]}", "percent": 4.0, "current": 9.3})
    mb.observe(db, _Adapter(_wash_bars()), board)

    assert len(mb._state["rows"]) == MBL_TOP_N + 1, "状态必须存全量命中"
    block = mb.format_terminal_block()
    assert f"命中 {MBL_TOP_N + 1} 只" in block
    assert f"（展示前 {MBL_TOP_N}）" in block
    assert block.count("SZ00000") == MBL_TOP_N, "终端只展示前 N 只"
    assert f"C 深度调整×{MBL_TOP_N + 1}" in block, "形态分布要按全量算"

    payload = mb.snapshot_payload()
    assert payload["hits"] == MBL_TOP_N + 1
    assert len(payload["rows"]) == MBL_TOP_N


def test_kline_fetch_failure_is_counted_not_called_checked(db):
    """K 线取不到的票既不算「检查过」，也不能静默吞（否则「取不到」读成「没命中」）。"""
    _insert_flow(db, symbol="SZ000158", price=9.9, percent=1.0, main_net=1e8)
    board = [
        {"symbol": "SZ000158", "name": "能取到", "percent": 1.0, "current": 10.0},
        {"symbol": "SZ000002", "name": "取不到", "percent": 1.0, "current": 10.0},
    ]
    mb.observe(db, _BoomAdapter({"SZ000002"}, _wash_bars()), board)

    assert mb._state["checked"] == 1
    assert mb._state["missing"] == 1
    block = mb.format_terminal_block()
    assert "检查 1 只 |" in block
    assert "K线缺 1 只" in block


def test_all_kline_failures_still_print_a_warning(db):
    """所有 K 线都取不到 ⇒ 必须留痕（否则与「本轮没跑」无法区分）。"""
    board = [
        {"symbol": "SZ000158", "name": "甲", "percent": 1.0, "current": 10.0},
        {"symbol": "SZ000002", "name": "乙", "percent": 1.0, "current": 10.0},
    ]
    mb.observe(db, _BoomAdapter({"SZ000158", "SZ000002"}, _wash_bars()), board)

    assert mb._state["checked"] == 0
    block = mb.format_terminal_block()
    assert "K线全部取不到" in block
    assert "飙升榜（池未就绪·兜底） 2 只" in block


def test_missing_fund_flow_is_reported_and_wash_still_works(db):
    """无当日资金流 ⇒ 判据②不可能命中，必须写进块头；判据①（洗盘）不受影响。"""
    board = [
        {"symbol": "SZ000158", "name": "甲", "percent": 1.0, "current": 10.0},
        {"symbol": "SZ000002", "name": "乙", "percent": 1.0, "current": 10.0},
    ]
    mb.observe(db, _Adapter(_wash_bars()), board)  # 没有任何 fund_flow 行

    assert mb._state["flow_missing"] == 2
    block = mb.format_terminal_block()
    assert "资金流缺 2 只" in block
    assert "判据②对它们未生效" in block
    # 判据①不依赖资金流 ⇒ 两只都还能命中（但主力显示「—」）
    assert len(mb._state["rows"]) == 2
    assert "资金—" in block


def test_kline_fetch_is_parallel(db):
    """首轮多票 K 线必须并发：串行等于把网络往返相加（实测 16 只 × 0.15s 卡主循环）。"""
    import time

    board = [
        {"symbol": f"SZ00000{i}", "name": f"票{i}", "percent": 1.0, "current": 10.0}
        for i in (1, 2, 3, 4)
    ]
    adapter = _SleepyAdapter(0.2, _bars())
    t0 = time.time()
    mb.observe(db, adapter, board)
    dt = time.time() - t0

    assert len(adapter.calls) == 4
    assert dt < 0.6, f"4 只 × 0.2s 串行要 0.8s，实测 {dt:.2f}s"


def test_kline_is_cached_per_symbol_within_day(db):
    """同一只票当日内只取一次（第二轮的并发/请求量都必须归零）。"""
    board = [{"symbol": "SZ000158", "name": "甲", "percent": 1.0, "current": 10.0}]
    adapter = _SleepyAdapter(0.0, _bars())
    mb.observe(db, adapter, board)
    mb.observe(db, adapter, board)
    assert adapter.calls == ["SZ000158"]


def test_note_is_derived_from_config():
    """说明文字必须由 config 派生 —— 手抄阈值会在改配置后继续念旧口径。"""
    from scanner.config import (
        MBL_CURRENT_MIN_PCT,
        MBL_STRONG_MIN_PCT,
        MBL_TOP_N,
        MBL_WASH_T1_MIN_PCT,
        MBL_WASH_T2_MAX_PCT,
    )

    text = mb.note()
    for v in (MBL_WASH_T2_MAX_PCT, MBL_WASH_T1_MIN_PCT, MBL_STRONG_MIN_PCT, MBL_CURRENT_MIN_PCT):
        assert f"{v:g}" in text, f"阈值 {v} 未出现在说明里"
    assert f"展示前 {MBL_TOP_N} 只" in text


def test_zt_threshold_is_single_sourced(monkeypatch):
    """「涨停」判定阈值只认 config.MBL_FORM_ZT_PCT（原先硬编码 9.8）。"""
    from scanner.config import MBL_FORM_ZT_PCT

    hist = [
        {"date": "2026-11-1", "open": 10, "high": 10.97, "low": 9.9, "close": 10.97, "percent": 9.9, "volume": 1e7},
        {"date": "2026-11-2", "open": 10, "high": 11, "low": 10, "close": 10.5, "percent": -1.0, "volume": 1e7},
        {"date": "2026-11-3", "open": 10, "high": 10.6, "low": 10, "close": 10.2, "percent": 9.7, "volume": 1e7},
    ]
    # 9.9 / 9.7 都不达 → 不是 A 类
    assert mb.classify_form(hist)[0] != "A"
    monkeypatch.setattr(mb, "MBL_FORM_ZT_PCT", 9.5)
    assert mb.classify_form(hist)[0] == "A", "阈值调到 9.5 后两根都算涨停"
    assert MBL_FORM_ZT_PCT == 9.8, "生产值仍是 9.8（实证报告 §八.1）"


# ── 观察存档（m033：今日累计）──────────────────────────────────────────────


def _hits(db, date="2026-11-26"):
    return db.execute(
        "SELECT symbol, round_time, first_stage, first_percent, form, profile, main_net,"
        " last_stage, last_percent, last_seen FROM mainboard_launch_hit"
        " WHERE date=? ORDER BY symbol",
        (date,),
    ).fetchall()


def test_hit_is_persisted_with_frozen_first_columns(db):
    """首写冻结 + `last_*` 覆盖：AI 要能看出「进场时待启动 → 后来已启动」。

    ⚠ 冻结列记录「当初以什么身份被推出」，拿它当实时价会得出过期判断。
    """
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]
    mb.observe(db, _Adapter(_wash_bars()), board)  # 10:00，+4% ⇒ 待启动

    rows = _hits(db)
    assert len(rows) == 1
    sym, t0, stage0, pct0, form, profile, net0, last_stage, last_pct, _seen = rows[0]
    assert sym == "SZ002187" and t0 == "10:00:00"
    assert stage0 == "待启动" and pct0 == 4.0
    assert form == "C" and "洗盘后企稳" in profile and net0 == 1.2e8
    assert (last_stage, last_pct) == ("待启动", 4.0)

    # 同一只票下一轮涨到 6.5% ⇒ 已启动；冻结列不得被改写
    db.execute("UPDATE market_extra_cache SET payload_json=?",
               (json.dumps({"price": 9.9, "percent": 6.5, "main_net": 1.5e8, "name": "广博股份"},
                           ensure_ascii=False),))
    db.commit()
    mb.observe(db, _Adapter(_wash_bars()),
               [{"symbol": "SZ002187", "name": "广博股份", "percent": 6.5, "current": 9.9}])

    rows = _hits(db)
    assert len(rows) == 1, "一票一天一行（主键 date,symbol）"
    sym, t0, stage0, pct0, _form, _profile, net0, last_stage, last_pct, seen = rows[0]
    assert (stage0, pct0) == ("待启动", 4.0), "首写冻结：进场那一刻的事实不许被覆盖"
    assert net0 == 1.2e8
    assert (last_stage, last_pct) == ("已启动", 6.5), "last_* 覆盖：现状要能看出来"
    assert seen.startswith("2026-11-26 10:00:00")


def test_persist_can_be_disabled(db):
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]
    try:
        mb.MBL_PERSIST = False
        mb.observe(db, _Adapter(_wash_bars()), board)
    finally:
        mb.MBL_PERSIST = True
    assert _hits(db) == []
    # 展示不受影响（开关只管存档）
    assert len(mb._state["rows"]) == 1


def test_persist_failure_does_not_break_display(db):
    """写库失败只告警：观察层绝不影响主循环（本轮照常出结果）。"""
    import sqlite3 as _sqlite3

    class _BadWrite:
        def __init__(self, real):
            self._real = real

        def execute(self, *a, **k):
            return self._real.execute(*a, **k)

        def executemany(self, *a, **k):
            raise _sqlite3.OperationalError("disk I/O error")

        def commit(self):
            return self._real.commit()

    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]
    mb.observe(_BadWrite(db), _Adapter(_wash_bars()), board)
    assert len(mb._state["rows"]) == 1
    assert "主板连扳启动点" in mb.format_terminal_block()


def test_load_hits_returns_labels_and_old_days_are_pruned(db):
    """读侧把形态字母还原成标签（单源），并演示按天淘汰。"""
    _insert_flow(db, symbol="SZ002187", price=9.30, percent=4.0, main_net=1.2e8)
    board = [{"symbol": "SZ002187", "name": "广博股份", "percent": 4.0, "current": 9.30}]
    mb.observe(db, _Adapter(_wash_bars()), board)

    hits = mb.load_hits(db, "2026-11-26")
    assert len(hits) == 1
    assert hits[0]["form"] == "C 深度调整", "DB 存字母，读侧用 MBL_FORM_LABELS 单源还原"
    assert hits[0]["last_stage"] == "待启动"

    # 预置一条超保留期的老日期；下次落库应把超出 MBL_KEEP_DAYS 的天整日淘汰
    from scanner.config import MBL_KEEP_DAYS

    for i in range(MBL_KEEP_DAYS + 5):
        day = f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}"
        db.execute(
            "INSERT OR IGNORE INTO mainboard_launch_hit(date, symbol, round_time)"
            " VALUES(?, '.', '09:30:00')",
            (day,),
        )
    db.commit()
    mb.observe(db, _Adapter(_wash_bars()), board)
    days = [r[0] for r in db.execute("SELECT DISTINCT date FROM mainboard_launch_hit").fetchall()]
    assert len(days) <= MBL_KEEP_DAYS
    assert "2025-01-01" not in days
