"""洗盘池候选源（`scanner/mbl_wash_pool.py`）：观察区四源之一（兼本地零网络源）。

口径：T-2 ≤ -7% 且 -8% < T-1 ≤ +5% 且形态 ∈ B/C；严格 T-1（上一交易日）、
数据缺失返回 None、合法空池返回 {}；缓存键 =（日期, 库中主板最新 bar 日期）。
构建路径：SQL 预筛（必要条件超集）→ `_screen` 复核（形态/ST/停牌/脏 bar）。
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime

import pytest

import scanner.mbl_wash_pool as mw
from scanner.config import BEIJING_TZ, MBL_WASH_T1_MAX_PCT


@pytest.fixture(autouse=True)
def _clean():
    mw.reset_for_tests()
    yield
    mw.reset_for_tests()


def _db(bars: dict[str, list[tuple[str, float, float]]]) -> sqlite3.Connection:
    """bars: {symbol: [(date, percent, close), ...]}（低/高/开按 close 近似）。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE daily_kline (symbol TEXT, timestamp INTEGER, date TEXT, open REAL, close REAL, "
        "high REAL, low REAL, volume REAL, percent REAL, finalized INTEGER, PRIMARY KEY(symbol, date))"
    )
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, date TEXT, data_type TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    for sym, rows in bars.items():
        for d, pct, close in rows:
            conn.execute(
                "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sym, None, d, close, close, close * 1.01, close * 0.99, 1e6, pct, 1),
            )
    conn.commit()
    return conn


# 2026-12-15 周二 → 预期 T-1 = 2026-12-14，T-2 = 2026-12-11。
_B_BARS = [
    ("2026-12-10", 10.0, 10.0),  # 近 10 日 1 次涨停 ⇒ B 类
    ("2026-12-11", -8.5, 9.15),
    ("2026-12-14", -1.0, 9.06),
]


def _c_bars() -> list[tuple[str, float, float]]:
    """无涨停 + 距 10 日高 ≤ -12% ⇒ C 类（T-2=-8.5、T-1=-1.0）。"""
    out = []
    close = 12.0
    for i in range(8):
        out.append((f"2026-12-{i + 1:02d}", 0.0, close))
    out.append(("2026-12-11", -8.5, close * 0.88))  # 10.56
    out.append(("2026-12-14", -1.0, close * 0.87))  # 10.44 → 距高 -13%
    return out


def _patch_now(monkeypatch, dt: datetime | None = None):
    fixed = dt or datetime(2026, 12, 15, 10, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(mw, "now_beijing", lambda: fixed)
    from scanner import mbl_universe as mu

    monkeypatch.setattr(mu, "now_beijing", lambda: fixed)


def test_expected_settle_date_skips_weekend():
    assert mw.expected_settle_date(date(2026, 12, 15)) == "2026-12-14"
    assert mw.expected_settle_date(date(2026, 12, 14)) == "2026-12-11"


def test_build_wash_pool_keeps_b_and_c_only(monkeypatch):
    _patch_now(monkeypatch)
    db = _db(
        {
            "SH600001": _B_BARS,
            "SH600002": _c_bars(),
            "SZ000001": [
                ("2026-12-10", 1.0, 10.0),
                ("2026-12-11", -9.0, 9.1),
                ("2026-12-14", -9.0, 8.28),  # T-1 连续杀跌 ⇒ 排除
            ],
            "SZ000002": [
                ("2026-12-10", 1.0, 10.0),
                ("2026-12-11", -8.5, 9.15),
                ("2026-12-14", 5.5, 9.65),  # T-1 > +5% ⇒ 排除（昨日已拉升）
            ],
            "SZ000003": [
                ("2026-12-10", 1.0, 10.0),
                ("2026-12-11", -6.9, 9.31),  # T-2 不够深 ⇒ 排除
                ("2026-12-14", -1.0, 9.22),
            ],
            "SZ300001": _B_BARS,  # 创业板 ⇒ 排除
            "SZ000004": [
                ("2026-12-10", 1.0, 10.0),
                ("2026-12-11", -8.5, 9.15),
                ("2026-12-14", 5.6, 9.66),  # 刚超 T-1 上限
            ],
        }
    )
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert set(pool or {}) == {"SH600001", "SH600002"}
    assert pool["SH600001"]["form"] == "B"
    assert pool["SH600001"]["wash_pct"] == -8.5
    assert pool["SH600001"]["settle_date"] == "2026-12-14"
    assert pool["SH600002"]["form"] == "C"


def test_st_stock_is_excluded_by_latest_name(monkeypatch):
    _patch_now(monkeypatch)
    db = _db({"SH600003": _B_BARS, "SH600004": _B_BARS})
    db.execute(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?)",
        ("SH600003", "2026-12-14", "fund_flow", '{"name":"ST某某"}'),
    )
    db.execute(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?)",
        ("SH600004", "2026-12-14", "fund_flow", '{"name":"正常股份"}'),
    )
    db.commit()
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert set(pool or {}) == {"SH600004"}


def test_missing_name_fails_open(monkeypatch):
    _patch_now(monkeypatch)
    db = _db({"SH600001": _B_BARS})
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert set(pool or {}) == {"SH600001"}


def test_wash_signal_t1_upper_bound_is_config_sourced(monkeypatch):
    from scanner import mbl_rules as mr

    bars = [
        {"date": "2026-12-11", "percent": -8.0, "close": 9.2},
        {"date": "2026-12-14", "percent": 5.6, "close": 9.7},
    ]
    assert mr.wash_signal(bars) is None
    # 把上限调到 6.0 ⇒ 通过（证明读的是 config 单源而非硬编码）
    monkeypatch.setattr(mr, "MBL_WASH_T1_MAX_PCT", 6.0)
    assert mr.wash_signal(bars) is not None
    assert MBL_WASH_T1_MAX_PCT == 5.0


def test_form_gate_excludes_other_forms(monkeypatch):
    """洗盘结构成立但形态不属于 B/C（此例落 E 假破位反包）⇒ 不入池（形态是准入域）。"""
    _patch_now(monkeypatch)
    db = _db(
        {
            # 无涨停、无深跌、低点不破前收 ⇒ G 平淡突破 ⇒ 排除
            "SH600010": [
                ("2026-12-10", 0.0, 10.0),
                ("2026-12-11", -8.5, 9.15),
                ("2026-12-14", -1.0, 9.06),
            ],
        }
    )
    # 无涨停、距 10 日高不足 -12%、低点破前收后收回 ⇒ E 假破位反包 ⇒ 排除
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert pool == {}


def test_suspended_or_stale_bar_is_excluded(monkeypatch):
    """最近 bar 不是 T-1（停牌/缺数）⇒ 该票剔除；全库无任何 T-1 bar ⇒ 返回 None。"""
    _patch_now(monkeypatch)
    db = _db(
        {
            "SH600001": _B_BARS,
            "SH600002": [("2026-12-10", 10.0, 10.0), ("2026-12-11", -8.5, 9.15)],  # 缺 T-1
        }
    )
    try:
        pool = mw.build_wash_pool(db, end="2026-12-15")
    finally:
        db.close()
    assert set(pool or {}) == {"SH600001"}

    stale = _db({"SH600001": [("2026-12-09", 10.0, 10.0), ("2026-12-10", -8.5, 9.15)]})
    try:
        assert mw.build_wash_pool(stale, end="2026-12-15") is None
    finally:
        stale.close()


def test_empty_pool_with_t1_data_is_empty_dict(monkeypatch):
    """库里有 T-1 数据但无符合条件票 ⇒ 合法空池 {}（区别于 None=数据未就绪）。"""
    _patch_now(monkeypatch)
    db = _db(
        {
            "SH600001": [
                ("2026-12-10", 1.0, 10.0),
                ("2026-12-11", 1.0, 10.1),
                ("2026-12-14", 1.0, 10.2),
            ]
        }
    )
    try:
        assert mw.build_wash_pool(db, end="2026-12-15") == {}
    finally:
        db.close()


def test_empty_db_is_none(monkeypatch):
    _patch_now(monkeypatch)
    db = _db({})
    try:
        assert mw.build_wash_pool(db, end="2026-12-15") is None
    finally:
        db.close()


def test_wash_pool_cache_reuses_result(monkeypatch):
    _patch_now(monkeypatch)
    calls: list[int] = []

    def _fake(conn):
        calls.append(1)
        return {"SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5}}

    monkeypatch.setattr(mw, "build_wash_pool", _fake)
    db = _db({"SH600001": _B_BARS})
    try:
        assert mw.wash_pool(db) is not None
        assert mw.wash_pool(db) is not None
    finally:
        db.close()
    assert len(calls) == 1


def test_wash_pool_cache_invalidates_when_mainboard_data_advances(monkeypatch):
    """盘中补数推进了主板最新 bar 日期 ⇒ 版本键变化 ⇒ 重建（不把半套结果冻结一天）。"""
    _patch_now(monkeypatch)
    calls: list[int] = []

    def _fake(conn):
        calls.append(1)
        return {"SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5}}

    monkeypatch.setattr(mw, "build_wash_pool", _fake)
    db = _db({"SH600001": _B_BARS})
    try:
        mw.wash_pool(db)
        db.execute(
            "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("SH600001", None, "2026-12-15", 9.0, 9.0, 9.1, 8.9, 1e6, -0.5, 1),
        )
        db.commit()
        mw.wash_pool(db)
    finally:
        db.close()
    assert len(calls) == 2


def test_wash_pool_none_is_not_cached(monkeypatch):
    """数据未就绪返回 None 不缓存（下一轮数据到了要能重算）。"""
    _patch_now(monkeypatch)
    results = iter([None, {"SH600001": {"wash_date": "2026-12-11", "wash_pct": -8.5}}])
    monkeypatch.setattr(mw, "build_wash_pool", lambda conn: next(results))
    db = _db({"SH600001": _B_BARS})
    try:
        assert mw.wash_pool(db) is None
        assert mw.wash_pool(db) is not None
    finally:
        db.close()


def test_sql_prescreen_is_equivalent_to_full_screen(monkeypatch):
    """SQL 预筛只缩候选：边界值/脏 bar/停牌/非 B-C 形态下与全量 `_screen` 逐票相等。"""
    _patch_now(monkeypatch)
    b_bars = _B_BARS
    cases: dict[str, list[tuple[str, float, float]]] = {
        "SH600001": b_bars,
        "SH600002": _c_bars(),
        # T-1 脏 bar（close=0 被 make_kline_bar 剔除）⇒ 排除
        "SZ000011": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -8.5, 9.15),
            ("2026-12-14", -1.0, 9.06),
        ],
        # T-2 有脏 bar（high=0）⇒ 最后一根变 12-10（+1%）⇒ 排除
        "SZ000012": [
            ("2026-12-10", 1.0, 10.0),
            ("2026-12-11", -8.5, 9.15),
            ("2026-12-14", -1.0, 9.06),
        ],
        # 边界：T-2 恰好 -7.0 / T-1 恰好 +5.0 ⇒ 通过
        "SZ000014": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -7.0, 9.3),
            ("2026-12-14", 5.0, 9.76),
        ],
        # 边界外：T-2 -6.999 / T-1 -8.0 / T-1 +5.01 ⇒ 排除
        "SZ000015": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -6.999, 9.3),
            ("2026-12-14", -1.0, 9.2),
        ],
        "SZ000016": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -8.5, 9.15),
            ("2026-12-14", -8.0, 8.42),
        ],
        "SZ000017": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -8.5, 9.15),
            ("2026-12-14", 5.01, 9.6),
        ],
        # T-1 停牌（缺 12-14）⇒ 排除
        "SZ000018": [
            ("2026-12-09", 10.0, 10.0),
            ("2026-12-11", -8.5, 9.15),
        ],
        # bar 不足 2 根 ⇒ 排除
        "SZ000019": [("2026-12-14", -1.0, 9.06)],
        # 非主板 ⇒ 排除
        "SZ300001": b_bars,
    }
    db = _db(cases)
    try:
        db.execute("UPDATE daily_kline SET close=0 WHERE symbol='SZ000011' AND date='2026-12-14'")
        db.execute("UPDATE daily_kline SET high=0 WHERE symbol='SZ000012' AND date='2026-12-11'")
        db.execute(
            "INSERT INTO market_extra_cache VALUES(?,?,?,?)",
            ("SH600003", "2026-12-14", "fund_flow", '{"name":"*ST候选"}'),
        )
        db.commit()
        # 全量 `_screen` 对照（旧路径）；SH600003 额外加一只 ST 票（有日线但名称 ST）
        db.execute(
            "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("SH600003", None, "2026-12-09", 10.0, 10.0, 10.1, 9.9, 1e6, 10.0, 1),
        )
        db.execute(
            "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("SH600003", None, "2026-12-11", 9.15, 9.15, 9.2, 9.1, 1e6, -8.5, 1),
        )
        db.execute(
            "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("SH600003", None, "2026-12-14", 9.06, 9.06, 9.1, 9.0, 1e6, -1.0, 1),
        )
        db.commit()

        import scanner.mbl_wash_pool as m

        all_syms = [str(r[0]) for r in db.execute("SELECT DISTINCT symbol FROM daily_kline").fetchall()]
        old, have = m._screen(db, dict.fromkeys(all_syms, ""), m._default_mainboard_filter(), end="2026-12-15")
        assert have is True
        new = mw.build_wash_pool(db, end="2026-12-15")
        assert set(new or {}) == set(old or {}), set(new or {}) ^ set(old or {})
        assert "SH600001" in (new or {}) and "SZ000014" in (new or {})
        assert "SH600003" not in (new or {}), "ST 仍由 _screen 名称过滤排除"
    finally:
        db.close()
