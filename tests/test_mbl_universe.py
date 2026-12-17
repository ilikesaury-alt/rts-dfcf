"""涨停池候选源（`scanner/mbl_universe.py`）—— 观察区四源之一（另三源：洗盘池/飙升榜/横截面）。

口径：近 N 交易日主板首板（`lianban <= MBL_UNIVERSE_MAX_LIANBAN`）；预热未就绪
返回 None（观察层该源 stale 留痕，不换口径），空池（非交易日）返回 {}。
"""

from __future__ import annotations

import time
from datetime import date, datetime

import pytest

import scanner.mbl_universe as mu
from scanner.config import BEIJING_TZ
from scanner.mbl_rules import is_mainboard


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

    pool = mu.build_universe(days=1, is_mainboard=is_mainboard)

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

    pool = mu.build_universe(days=2, is_mainboard=is_mainboard, end=date(2026, 12, 11))

    assert pool["SH600001"]["zt_date"] == "2026-12-11"
    assert pool["SH600001"]["fengban_amt"] == 9e8


def test_build_universe_returns_none_when_all_fetch_fail(monkeypatch):
    """全失败 ⇒ None（区别于「合法空池」{}：前者下次要重试，后者是当日结论）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: 0)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", lambda **kw: None)

    assert mu.build_universe(days=2, is_mainboard=is_mainboard) is None


def test_build_universe_empty_pool_is_not_failure(monkeypatch):
    """非交易日空表 = 合法结果 {}（不是 None）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "k")
    monkeypatch.setattr(ths, "date_str_to_ms", lambda d: 0)
    monkeypatch.setattr(ths, "fetch_limit_up_pool", lambda **kw: {})

    assert mu.build_universe(days=1, is_mainboard=is_mainboard) == {}


def test_build_universe_without_ths_key_is_none(monkeypatch):
    """未配置 THS Key ⇒ None（走飙升榜兜底，不报错、不阻塞）。"""
    import scanner.ths_api as ths

    monkeypatch.setattr(ths, "get_api_key", lambda: "")
    assert mu.build_universe(days=1, is_mainboard=is_mainboard) is None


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
