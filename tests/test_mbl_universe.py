"""主板涨停池候选源（`scanner/mbl_universe.py`）与本地优先 K 线。

背景：主板连扳观察区原样本域 = 飙升榜主板票，而飙升榜按「排名跃升」上榜 ⇒
判据①要的「洗盘后企稳·今日未拉升」那种票**根本不可能上榜**，滞后是结构性的。
换代后样本 = 近 N 日主板首板票（涨停池），日线走本地 `daily_kline`。
"""

from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime

import pytest

import scanner.mainboard_launch_watch as mb
import scanner.mbl_universe as mu
from scanner.config import BEIJING_TZ


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    mu.reset_for_tests()
    yield
    mu.reset_for_tests()


def _pool_table(*rows):
    """`{6位代码: info}` 形态的涨停池（THS 契约）。"""
    return dict(rows)


def test_recent_trade_days_skips_weekend():
    """周末不是交易日：从周一回看 3 天应得 [周一, 周五, 周四]。"""
    assert mu.recent_trade_days(3, end=date(2026, 12, 14)) == [
        "2026-12-14",
        "2026-12-11",
        "2026-12-10",
    ]


def test_build_universe_keeps_only_mainboard_first_board(monkeypatch):
    """只留主板 + 首板：创业板/科创板/连板票必须被排除（连板已启动，无启动点意义）。"""
    import scanner.ths_api as ths

    table = _pool_table(
        ("600001", {"lianban": 1, "zt_stat": "首板", "fengban_amt": 1e8, "industry": "甲"}),
        ("000158", {"lianban": 1, "zt_stat": "首板", "fengban_amt": 2e8, "industry": "乙"}),
        ("300001", {"lianban": 1, "zt_stat": "首板", "fengban_amt": 3e8, "industry": "丙"}),
        ("688001", {"lianban": 1, "zt_stat": "首板", "fengban_amt": 4e8, "industry": "丁"}),
        ("002187", {"lianban": 3, "zt_stat": "3连板", "fengban_amt": 5e8, "industry": "戊"}),
    )
    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: 0)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", lambda **kw: table)

    pool = mu.build_universe(days=1, is_mainboard=mb._is_mainboard)

    assert set(pool or {}) == {"SH600001", "SZ000158"}
    assert pool["SH600001"]["industry"] == "甲"
    assert pool["SZ000158"]["lianban"] == 1


def test_build_universe_keeps_most_recent_zt_date(monkeypatch):
    """同一票多日涨停 ⇒ 取**最近**一天（池语义 = 最近一次涨停基因）。"""
    import scanner.ths_api as ths

    older = _pool_table(("600001", {"lianban": 1, "fengban_amt": 1e8}))
    newer = _pool_table(("600001", {"lianban": 1, "fengban_amt": 9e8}))
    calls: list[str] = []

    def _fetch(date_ms, include_break=True):  # noqa: ARG001
        key = ["2026-12-11", "2026-12-10"][len(calls)]
        calls.append(key)
        return newer if key == "2026-12-11" else older

    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: d)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", _fetch)

    pool = mu.build_universe(days=2, is_mainboard=mb._is_mainboard, end=date(2026, 12, 11))

    assert pool["SH600001"]["zt_date"] == "2026-12-11"
    assert pool["SH600001"]["fengban_amt"] == 9e8


def test_build_universe_returns_none_when_all_fetch_fail(monkeypatch):
    """全失败 ⇒ None（区别于「合法空池」{}：前者下次要重试，后者是当日结论）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: 0)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", lambda **kw: None)

    assert mu.build_universe(days=2, is_mainboard=mb._is_mainboard) is None


def test_build_universe_empty_pool_is_not_failure(monkeypatch):
    """非交易日空表 = 合法结果 {}（不是 None）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: 0)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", lambda **kw: {})

    assert mu.build_universe(days=1, is_mainboard=mb._is_mainboard) == {}


def test_build_universe_without_ths_key_is_none(monkeypatch):
    """未配置 THS Key ⇒ None（走飙升榜兜底，不报错、不阻塞）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "")
    assert mu.build_universe(days=1, is_mainboard=mb._is_mainboard) is None


def test_warmup_publishes_pool_asynchronously(monkeypatch):
    """预热成功 ⇒ `universe()` 就绪（调用方不必等首轮）。"""
    monkeypatch.setattr(
        mu, "build_universe", lambda *a, **k: {"SH600001": {"symbol": "SH600001", "zt_date": "2026-12-11"}}
    )
    monkeypatch.setattr(mu, "now_beijing", lambda: datetime(2026, 12, 14, 10, 0, 0, tzinfo=BEIJING_TZ))
    assert mu.universe() is None  # 预热前未就绪

    mu.request_warmup()
    for _ in range(100):
        if mu.universe() is not None:
            break
        time.sleep(0.02)

    assert mu.universe() == {"SH600001": {"symbol": "SH600001", "zt_date": "2026-12-11"}}


def test_warmup_failure_backs_off(monkeypatch):
    """失败后不把空结果当就绪，且退避期内不再起线程（别每轮重拉 5 次历史池）。"""
    calls: list[int] = []
    monkeypatch.setattr(mu, "build_universe", lambda *a, **k: calls.append(1) or None)
    monkeypatch.setattr(mu, "now_beijing", lambda: datetime(2026, 12, 14, 10, 0, 0, tzinfo=BEIJING_TZ))

    mu.request_warmup()
    for _ in range(100):
        with mu._pool_lock:
            if mu._pool_cache["stamp"] and mu._warmup_thread is not None and not mu._warmup_thread.is_alive():
                break
        time.sleep(0.02)

    assert mu.universe() is None
    before = len(calls)
    mu.request_warmup()  # 退避期内
    time.sleep(0.1)
    assert len(calls) == before


# ── 本地优先 K 线（`_load_bars`）────────────────────────────────────────


def _kline_db(rows: dict[str, list[tuple[str, float]]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    for sym, bars in rows.items():
        for d, close in bars:
            conn.execute(
                "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sym, None, d, close, close, close + 0.2, close - 0.2, 1e6, 1.0, 1),
            )
    conn.commit()
    return conn


class _CountingAdapter:
    def __init__(self):
        self.calls: list[str] = []

    def fetch_kline(self, symbol, days=15):
        self.calls.append(symbol)
        return []


def test_local_kline_is_used_before_network(monkeypatch):
    """离线补过日线 ⇒ 盘中**零网络**（池化后单轮要核 100+ 只，逐只联网会打穿 60s 节拍）。"""
    monkeypatch.setattr(mb, "now_beijing", lambda: datetime(2026, 12, 14, 10, 0, 0, tzinfo=BEIJING_TZ))
    db = _kline_db(
        {
            "SH600001": [
                ("2026-12-09", 10.0),
                ("2026-12-10", 10.1),
                ("2026-12-11", 10.2),
                ("2026-12-12", 10.3),
            ]
        }
    )
    mb._kline_cache.clear()
    adapter = _CountingAdapter()
    try:
        out = mb._load_bars(db, adapter, ["SH600001"], "2026-12-14")
    finally:
        db.close()

    assert len(out["SH600001"]) == 4
    assert adapter.calls == []


def test_network_kline_is_capped_per_round(monkeypatch):
    """本地没有的票：联网只补 `MBL_NET_KLINE_MAX` 只，其余计缺口（不打爆雪球）。"""
    import scanner.mainboard_launch_watch as watch

    monkeypatch.setattr(watch, "MBL_NET_KLINE_MAX", 2)
    monkeypatch.setattr(mb, "now_beijing", lambda: datetime(2026, 12, 14, 10, 0, 0, tzinfo=BEIJING_TZ))
    db = _kline_db({})
    mb._kline_cache.clear()
    adapter = _CountingAdapter()
    syms = ["SH600001", "SH600002", "SH600003", "SH600004"]
    try:
        mb._load_bars(db, adapter, syms, "2026-12-14")
    finally:
        db.close()

    assert len(adapter.calls) == 2  # 限额生效
    assert set(adapter.calls) == {"SH600001", "SH600002"}  # 按传入顺序（池已排好优先级）


def test_observe_uses_pool_when_ready(monkeypatch):
    """池就绪后 `observe` 样本来自涨停池（不再是飙升榜），块头标出来源域。"""
    monkeypatch.setattr(mb, "now_beijing", lambda: datetime(2026, 12, 14, 10, 0, 0, tzinfo=BEIJING_TZ))
    monkeypatch.setattr(mb, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(mb.mbl_universe, "request_warmup", lambda: None)
    monkeypatch.setattr(
        mb.mbl_universe,
        "universe",
        lambda: {"SZ000158": {"symbol": "SZ000158", "zt_date": "2026-12-10", "lianban": 1, "fengban_amt": 1e8}},
    )

    # 洗盘后企稳结构：T-2 大跌、T-1 企稳（判据①命中）；需要 >= _MIN_BARS 根
    bars = [
        {
            "date": f"2026-12-{d:02d}",
            "open": 11.0,
            "high": 11.2,
            "low": 10.8,
            "close": 11.0,
            "percent": 1.0,
            "volume": 1e6,
        }
        for d in (3, 4, 5, 8)
    ]
    bars[2] = {**bars[2], "close": 10.1, "percent": -8.2}  # T-2 洗盘
    bars[3] = {**bars[3], "close": 10.2, "percent": 1.0}  # T-1 企稳

    class _Adapter:
        def fetch_kline(self, symbol, days=15):
            return bars

    db = _kline_db({})
    db.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    db.execute(
        "INSERT INTO market_extra_cache VALUES (?,?,?,?)",
        ("SZ000158", "fund_flow", "2026-12-14", '{"name": "常山北明", "price": 10.2, "percent": 1.0, "main_net": 5e6}'),
    )
    db.commit()

    monkeypatch.setattr(
        mb,
        "_state",
        {
            "date": "",
            "time": "",
            "rows": [],
            "forms": [],
            "candidates": 0,
            "checked": 0,
            "missing": 0,
            "flow_missing": 0,
            "source": "",
        },
    )
    mb._kline_cache.clear()
    try:
        mb.observe(db, _Adapter(), board_items=None)
    finally:
        db.close()

    assert mb._state["candidates"] == 1
    assert mb._state["checked"] == 1
    assert mb._state["source"].startswith("涨停池")
    block = mb.format_terminal_block()
    assert "样本 涨停池·近" in block
    assert "检查 1 只" in block
    # 本用例只守「样本域切换」，命中与否取决于形态/判据（另有专门用例覆盖）：留痕即可
    assert "命中" in block
