"""主板日线回填的缺口分流与当日 bar 批量报价（`scripts/mbl_backfill_pool.py`）。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import scanner.market_extra as me

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mbl_backfill_pool.py"
_spec = importlib.util.spec_from_file_location("_mbl_backfill_pool", _SCRIPT)
assert _spec and _spec.loader
bp = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = bp
_spec.loader.exec_module(bp)


def test_split_todo_routes_only_previous_day_gap_to_quote():
    todo = ["SH600000", "SH600001", "SH600002", "SH600003"]
    latest = {
        "SH600000": "2026-12-18",
        "SH600001": "2026-12-17",
        "SH600002": "",
        "SH600003": "2026-12-18",
    }
    quote_syms, full_syms = bp._split_todo(todo, latest, "2026-12-18")
    assert quote_syms == ["SH600000", "SH600003"]
    assert full_syms == ["SH600001", "SH600002"]


def test_split_todo_without_prev_routes_all_to_ths():
    todo = ["SH600000", "SH600001"]
    assert bp._split_todo(todo, dict.fromkeys(todo, "2026-12-18"), "") == ([], todo)


def test_previous_trading_day_skips_weekend():
    assert bp._previous_trading_day("2026-12-21") == "2026-12-18"


def test_fetch_daily_bars_converts_hand_to_shares(monkeypatch):
    """报价行 → KlineBar：f15/f16/f17/f2 是 OHLC，f5 手 → 股。"""
    rows = [{"f12": "600000", "f2": 10.5, "f3": 0.86, "f5": 464184,
             "f15": 10.6, "f16": 10.38, "f17": 10.38}]

    class _Resp:
        def json(self):
            return {"data": {"diff": rows}}

    class _Requests:
        def get(self, *args, **kwargs):
            return _Resp()

    monkeypatch.setattr(me, "_requests", _Requests())
    bars = me.fetch_daily_bars(["SH600000"], "2026-12-21")
    assert bars["SH600000"]["close"] == 10.5
    assert bars["SH600000"]["volume"] == 46418400.0
