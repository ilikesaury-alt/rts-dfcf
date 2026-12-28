"""启动画像池（`scanner/mbl_launch_pool.py`）：严格 T-1、缓存、空池/未就绪契约。"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

import pytest

import scanner.mbl_launch_pool as lp
from scanner.config import BEIJING_TZ


@pytest.fixture(autouse=True)
def _clean():
    lp.reset_for_tests()
    yield
    lp.reset_for_tests()


_DATES = [(date(2026, 11, 24) + timedelta(days=i)).isoformat() for i in range(21)]
# 末日 = 2026-12-14（2026-12-15 为周二，预期 T-1）。


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, date TEXT, data_type TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    return conn


def _insert(conn, symbol: str, closes: list[float], pcts: list[float] | None = None, *, low_last: float | None = None):
    assert len(closes) == len(_DATES)
    for i, (d, close) in enumerate(zip(_DATES, closes, strict=True)):
        pct = pcts[i] if pcts else 0.0
        low = low_last if i == len(closes) - 1 and low_last is not None else close
        conn.execute(
            "INSERT INTO daily_kline VALUES(?,?,?,?,?,?,?,?,?,?)",
            (symbol, None, d, close, close, max(close, low), low, 1e6, pct, 1),
        )


def _e_closes() -> tuple[list[float], list[float], float]:
    closes = [10.0] * 20 + [10.2]
    pcts = [0.0] * 20 + [2.0]
    return closes, pcts, 9.8


def _c_closes() -> tuple[list[float], list[float], None]:
    closes = [10.0] * 17 + [10.5, 11.5, 13.0, 11.2]
    pcts = [0.0] * 17 + [5.0, 5.0, 5.0, -13.8]
    return closes, pcts, None


def test_cap_by_activity_keeps_union_of_top_vr_and_top_ret20():
    pool = {
        "A": {"vr20": 5.0, "ret20": 0.01},
        "B": {"vr20": 1.0, "ret20": 0.50},
        "C": {"vr20": 2.0, "ret20": 0.20},
        "D": {"vr20": 0.5, "ret20": 0.10},
        "E": {"vr20": None, "ret20": 0.05},
    }
    kept = lp._cap_by_activity(pool, 2)
    assert set(kept) == {"A", "B", "C"}
    assert lp._cap_by_activity(pool, 0) is pool
    assert set(lp._cap_by_activity(pool, 10)) == set(pool)


def test_build_pool_applies_active_cap(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    monkeypatch.setattr(lp, "MBL_ACTIVE_PER_LIST", 1)
    monkeypatch.setattr(lp._wash, "_has_mainboard_bar", lambda conn, day: True)
    monkeypatch.setattr(lp, "_prescreen_symbols", lambda conn, day: ["SH600001", "SH600002", "SH600003"])
    fake_pool = {
        "SH600001": {"vr20": 5.0, "ret20": 0.01},
        "SH600002": {"vr20": 1.0, "ret20": 0.50},
        "SH600003": {"vr20": 0.5, "ret20": 0.10},
    }
    monkeypatch.setattr(lp, "_screen", lambda conn, syms, matcher, end=None: (fake_pool, True))
    conn = _db()
    try:
        pool = lp.build_launch_pool(conn, end="2026-12-15")
    finally:
        conn.close()
    assert set(pool) == {"SH600001", "SH600002"}


def test_build_pool_keeps_only_matched_profile(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    conn = _db()
    try:
        closes, pcts, low = _e_closes()
        _insert(conn, "SH600001", closes, pcts, low_last=low)
        c_closes, c_pcts, _ = _c_closes()
        _insert(conn, "SZ000001", c_closes, c_pcts)
        _insert(conn, "SZ000002", [10.0] * 21)  # 平盘 ⇒ G 且 ret20=0
        _insert(conn, "SZ000003", [10.0] * 21)  # ST 名称 ⇒ 排除
        conn.execute(
            "INSERT INTO market_extra_cache VALUES(?,?,?,?)",
            ("SZ000003", "2026-12-14", "fund_flow", '{"name":"ST某某"}'),
        )
        conn.commit()
        pool = lp.build_launch_pool(conn, end="2026-12-15")
    finally:
        conn.close()
    assert pool is not None
    assert set(pool) == {"SH600001"}
    prof = pool["SH600001"]
    assert prof["form"] == "E"
    assert prof["date"] == "2026-12-14"
    assert prof["matched"] is True
    assert prof["ret20"] == pytest.approx(0.02)
    assert prof["ma20_dev"] == pytest.approx(10.2 / ((19 * 10.0 + 10.2) / 20) - 1)


def test_stale_t1_returns_none_and_empty_pool_returns_dict(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    conn = _db()
    try:
        closes, pcts, low = _e_closes()
        _insert(conn, "SH600001", closes, pcts, low_last=low)
        # 删除末日 bar ⇒ 未到 T-1
        conn.execute("DELETE FROM daily_kline WHERE date='2026-12-14'")
        conn.commit()
        assert lp.build_launch_pool(conn, end="2026-12-15") is None

        # 有主板 T-1 bar 但无匹配 ⇒ 合法空池 {}
        _insert(conn, "SZ000002", [10.0] * 21)
        conn.execute(
            "DELETE FROM daily_kline WHERE symbol='SZ000002' AND date='2026-12-14'"
        )
        conn.execute(
            "INSERT INTO daily_kline VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("SZ000002", None, "2026-12-14", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0, 1),
        )
        conn.commit()
        assert lp.build_launch_pool(conn, end="2026-12-15") == {}
    finally:
        conn.close()


def test_stock_without_t1_bar_is_excluded_not_reused(monkeypatch):
    """停牌/缺 T-1 bar 的票不能拿旧 bar 冒充 T-1（即使前 20 日满足画像）。"""
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    conn = _db()
    try:
        closes, pcts, low = _e_closes()
        _insert(conn, "SH600001", closes, pcts, low_last=low)
        conn.execute("DELETE FROM daily_kline WHERE symbol='SH600001' AND date='2026-12-14'")
        _insert(conn, "SZ000002", [10.0] * 21)  # 让 T-1 日存在主板 bar
        conn.commit()
        pool = lp.build_launch_pool(conn, end="2026-12-15")
    finally:
        conn.close()
    assert pool == {}


def test_launch_pool_caches_by_date_and_version(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    calls: list[int] = []
    version = {"v": "2026-12-14"}

    def fake_build(conn, *a, **k):
        calls.append(1)
        return {"SH600001": {"matched": True}}

    monkeypatch.setattr(lp, "build_launch_pool", fake_build)
    monkeypatch.setattr(lp._wash, "_latest_mainboard_date", lambda conn: version["v"])
    conn = _db()
    try:
        first = lp.launch_pool(conn)
        second = lp.launch_pool(conn)
        assert first is second and len(calls) == 1

        version["v"] = "2026-12-15"
        lp.launch_pool(conn)
        assert len(calls) == 2
    finally:
        conn.close()


def test_none_result_is_not_cached(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    calls: list[int] = []

    def fake_build(conn, *a, **k):
        calls.append(1)

    monkeypatch.setattr(lp, "build_launch_pool", fake_build)
    monkeypatch.setattr(lp._wash, "_latest_mainboard_date", lambda conn: "2026-12-14")
    conn = _db()
    try:
        assert lp.launch_pool(conn) is None
        assert lp.launch_pool(conn) is None
        assert len(calls) == 2
    finally:
        conn.close()


def test_symbol_profile_requires_t1_and_supports_limit_pct(monkeypatch):
    fixed = datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(lp, "now_beijing", lambda: fixed)
    conn = _db()
    try:
        closes, pcts, low = _e_closes()
        _insert(conn, "SH600001", closes, pcts, low_last=low)
        conn.commit()
        prof = lp.symbol_profile(conn, "SH600001", end="2026-12-15")
        assert prof is not None and prof["matched"] is True and prof["form"] == "E"
        assert lp.symbol_profile(conn, "SH600001", end="2026-12-16") is None
        assert lp.symbol_profile(conn, "SH600001", end="2026-12-15", limit_pct=19.8)["form"] == "E"
        assert lp.symbol_profile(conn, "SH600099", end="2026-12-15") is None
    finally:
        conn.close()


def test_register_fund_flow_domain_adds_launch_pool_codes(monkeypatch):
    import unified_scanner as us

    calls = {"active": 0, "codes": []}
    monkeypatch.setattr(us, "register_active_mainboard_fund_flow_codes", lambda conn: calls.__setitem__("active", 1))
    monkeypatch.setattr(us.mbl_launch_pool, "launch_pool", lambda conn: {"SH600001": {}, "SZ002086": {}})
    monkeypatch.setattr(us, "register_fund_flow_codes", lambda codes: calls["codes"].append(sorted(codes)))

    us._register_fund_flow_domain(object())

    assert calls["active"] == 1
    assert calls["codes"] == [["SH600001", "SZ002086"]]
