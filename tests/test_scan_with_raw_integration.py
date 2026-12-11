"""`scan_with_raw` 最小集成测试（密封：临时库 + 假 adapter + 定点降级）。

`scanner/pipeline/__init__.py` 自己记着「`scan_with_raw` 零覆盖」——纯函数阶段有测试，
但真正把候选写 appearances / 市值缓存 / 掉榜池 / 质量日志的那段胶水没人测。
本测试不追求覆盖评分语义（score_stock 被替身），只钉住主链路的**副作用边界**：
榜单进来 → 观测表落库 → 空候选不会误写 recommendations → ScanResult 结构完整。
"""

from __future__ import annotations

import pytest

from scanner import database as db_mod
from scanner import orchestrator as orch
from scanner.config import now_beijing


class _FakeAdapter:
    name = "fake"

    def __init__(self) -> None:
        self.symbols: list[str] = []

    def fetch_market_caps_batch(self, symbols):
        self.symbols = list(symbols)
        return {
            s: {
                "current": 12.34,
                "percent": 5.0,
                "market_cap": 3_000_000_000,
                "circ_market_cap": 3_000_000_000,
            }
            for s in symbols
        }

    def fetch_market_index(self):
        return 0.5

    def get_market_index_meta(self):
        return (0.5, now_beijing().date().isoformat(), "fake")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr("scanner.config.DB_PATH", str(tmp_path / "scan.db"))
    c = db_mod.init_db()
    yield c
    c.close()


def test_scan_with_raw_writes_observation_tables_and_no_recommendations(monkeypatch, conn):
    raw = [{
        "symbol": "SZ300001",
        "code": "300001",
        "name": "测试票",
        "percent": 5.0,
        "current": 12.34,
        "value": 1.2e8,
        "rank": 3,
        "rank_change": 20,
    }]
    adapter = _FakeAdapter()

    # 只在「必然触发网络/外部依赖」的点位打桩；纯函数（filter_gem_stocks、
    # filter_by_market_cap、build_rps_inputs、split_and_sort_categories）一律走真实实现。
    monkeypatch.setattr(orch, "score_stock", lambda *a, **k: (None, None, None, None))
    monkeypatch.setattr(orch, "fetch_all_klines", lambda *a, **k: {})
    monkeypatch.setattr(orch, "compute_driving_concepts", lambda *a, **k: {})
    monkeypatch.setattr(orch, "ENABLE_CORE_DIP", False)
    monkeypatch.setattr("scanner.market_extra.collect_market_extra", lambda *a, **k: {})
    monkeypatch.setattr("scanner.fundamentals.collect_fund_risk", lambda *a, **k: {})

    res = orch.scan_with_raw(raw, conn, adapter)

    assert adapter.symbols == ["SZ300001"]
    assert [s.symbol for s in res.gem_stocks] == ["SZ300001"]
    assert (res.new_faces, res.momentum, res.rebound, res.short_term) == ([], [], [], [])

    today = now_beijing().date().isoformat()
    assert conn.execute("SELECT name, rank FROM appearances WHERE date=?", (today,)).fetchall() == [
        ("测试票", 3)
    ]
    assert conn.execute("SELECT COUNT(*) FROM market_cap_cache WHERE symbol='SZ300001'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM watch_pool WHERE symbol='SZ300001'").fetchone()[0] == 1
    assert conn.execute("SELECT gem_count FROM scan_quality_log WHERE date=?", (today,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM recommendations WHERE date=?", (today,)).fetchone()[0] == 0


def test_scan_with_raw_always_ensures_universe_fund_flow(monkeypatch, conn):
    """空候选轮也必须落全市场 f62（2026-12-11 开盘资金闸静默 fail-open）。

    横截面默认 xueqiu 源不拉资金流；`collect_market_extra` 缺 `ensure_universe`
    时遇空候选直接 return ⇒ market_extra_cache 零行 ⇒ ≡段/B段资金闸无数据。
    """
    calls: list[dict] = []

    def _spy(conn_arg, symbols, **kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(orch, "score_stock", lambda *a, **k: (None, None, None, None))
    monkeypatch.setattr(orch, "fetch_all_klines", lambda *a, **k: {})
    monkeypatch.setattr(orch, "compute_driving_concepts", lambda *a, **k: {})
    monkeypatch.setattr(orch, "ENABLE_CORE_DIP", False)
    monkeypatch.setattr("scanner.market_extra.collect_market_extra", _spy)
    monkeypatch.setattr("scanner.fundamentals.collect_fund_risk", lambda *a, **k: {})

    orch.scan_with_raw([], conn, _FakeAdapter())

    assert len(calls) == 1
    assert calls[0].get("ensure_universe") is True


def test_scan_with_raw_fills_current_from_quote_when_raw_zero(monkeypatch, conn):
    """市值/行情字典带 current 时回填 StockInfo.current（价格门依赖它）。"""
    raw = [{
        "symbol": "SZ300002",
        "code": "300002",
        "name": "零价票",
        "percent": 0.0,
        "current": 0.0,
        "value": 1.0e8,
        "rank": 7,
        "rank_change": 0,
    }]
    monkeypatch.setattr(orch, "score_stock", lambda *a, **k: (None, None, None, None))
    monkeypatch.setattr(orch, "fetch_all_klines", lambda *a, **k: {})
    monkeypatch.setattr(orch, "compute_driving_concepts", lambda *a, **k: {})
    monkeypatch.setattr(orch, "ENABLE_CORE_DIP", False)
    monkeypatch.setattr("scanner.market_extra.collect_market_extra", lambda *a, **k: {})
    monkeypatch.setattr("scanner.fundamentals.collect_fund_risk", lambda *a, **k: {})

    res = orch.scan_with_raw(raw, conn, _FakeAdapter())
    assert res.gem_stocks[0].current == 12.34
    assert isinstance(res.gem_stocks[0].market_cap, float)
