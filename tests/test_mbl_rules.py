"""主板启动画像与阶段纯规则（`scanner/mbl_rules.py`）。"""

from __future__ import annotations

import pytest

from scanner import mbl_rules as mr
from scanner.config import (
    MBL_PROFILE_MIN_BARS,
    MBL_STAGE_FIRST_BOARD,
    MBL_STAGE_LIANBAN,
    MBL_STAGE_PENDING,
    MBL_STAGE_RISING,
    MBL_STAGE_UNREADY,
)


def _bar(date: str, close: float, pct: float = 0.0, *, low: float | None = None) -> dict:
    lo = close if low is None else low
    return {
        "date": date,
        "open": close,
        "close": close,
        "high": max(close, lo),
        "low": lo,
        "volume": 1e6,
        "percent": pct,
    }


def _bars(closes: list[float], pcts: list[float] | None = None, *, low_last: float | None = None) -> list[dict]:
    out = []
    for i, c in enumerate(closes):
        pct = pcts[i] if pcts else 0.0
        low = low_last if i == len(closes) - 1 else None
        out.append(_bar(f"2026-11-{i + 1:02d}", c, pct, low=low))
    return out


def _e_bars() -> list[dict]:
    """21 根：前 20 日 10.00 横盘，末日低点破前收后收回 ⇒ 形态 E 且 ret20>0/站上 MA20。"""
    return _bars([10.0] * 20 + [10.2], low_last=9.8)


def _b_bars() -> list[dict]:
    closes = [10.0] * 21
    pcts = [0.0] * 21
    closes[-7] = 11.0
    pcts[-7] = 10.0
    closes[-1] = 10.8
    pcts[-1] = -1.0
    return _bars(closes, pcts)


def _a_bars() -> list[dict]:
    closes = [10.0] * 21
    pcts = [0.0] * 21
    closes[-5] = 11.0
    pcts[-5] = 10.0
    closes[-3] = 12.1
    pcts[-3] = 10.0
    closes[-1] = 12.5
    pcts[-1] = 3.3
    return _bars(closes, pcts)


def _c_bars() -> list[dict]:
    closes = [10.0] * 17 + [10.5, 11.5, 13.0, 11.2]
    pcts = [0.0] * 17 + [5.0, 5.0, 5.0, -13.8]
    return _bars(closes, pcts)


def test_launch_profile_returns_none_when_bars_insufficient():
    assert mr.launch_profile(_bars([10.0] * (MBL_PROFILE_MIN_BARS - 1))) is None
    assert mr.launch_profile([]) is None


def test_launch_profile_rejects_non_positive_or_missing_close():
    bars = _e_bars()
    bars[-2]["close"] = 0.0
    assert mr.launch_profile(bars) is None
    bars[-2]["close"] = None
    assert mr.launch_profile(bars) is None


def test_launch_profile_matches_forms_a_b_e():
    for build, letter in ((_a_bars, "A"), (_b_bars, "B"), (_e_bars, "E")):
        prof = mr.launch_profile(build())
        assert prof is not None
        assert prof["matched"] is True
        assert prof["strong20"] is True and prof["above_ma20"] is True and prof["form_match"] is True
        assert prof["form"] == letter
        assert prof["date"] == "2026-11-21"
        assert prof["vr20"] == pytest.approx(1.0)


def test_launch_profile_excludes_form_c_and_weak20():
    prof = mr.launch_profile(_c_bars())
    assert prof is not None
    assert prof["form"] == "C"
    assert prof["strong20"] is True and prof["above_ma20"] is True
    assert prof["form_match"] is False
    assert prof["matched"] is False

    weak = mr.launch_profile(_bars([10.0] * 21))
    assert weak is not None
    assert weak["form"] == "G"
    assert weak["strong20"] is False
    assert weak["matched"] is False


def test_launch_profile_ma20_gate():
    """形态 A 但收盘跌破 MA20（或只满足前 20 日涨幅）不算 matched。"""
    bars = _a_bars()
    bars[-1] = _bar("2026-11-21", 8.0, 3.3)
    prof = mr.launch_profile(bars)
    assert prof is not None
    assert prof["above_ma20"] is False
    assert prof["matched"] is False


def test_launch_profile_vr20_requires_valid_volumes():
    bars = _e_bars()
    bars[-1]["volume"] = 2e6
    assert mr.launch_profile(bars)["vr20"] == pytest.approx(20 * 2e6 / (19 * 1e6 + 2e6))
    bars[-1]["volume"] = 0
    assert mr.launch_profile(bars)["vr20"] is None
    bars[-1]["volume"] = None
    assert mr.launch_profile(bars)["vr20"] is None


def test_launch_profile_counts_zt10_and_prev_lianban_with_limit_pct():
    prof = mr.launch_profile(_b_bars())
    assert prof is not None
    assert prof["zt10"] == 1
    assert prof["zt20"] == 1
    assert prof["prev_lianban"] == 0

    a_prof = mr.launch_profile(_a_bars())
    assert a_prof is not None and a_prof["zt10"] == 2
    assert a_prof["zt20"] == 2

    gem = mr.launch_profile(_a_bars(), limit_pct=19.8)
    assert gem is not None
    assert gem["zt10"] == 0
    assert gem["zt20"] == 0
    assert gem["form"] != "A"


def test_launch_profile_ret5_and_zt20_windows():
    assert mr.launch_profile(_e_bars())["ret5"] == pytest.approx(0.02)
    assert mr.launch_profile(_b_bars())["ret5"] == pytest.approx(0.08)
    assert mr.launch_profile(_a_bars())["ret5"] == pytest.approx(0.25)

    bars = _e_bars()
    for k in (-20, -15, -10):
        bars[k] = _bar(bars[k]["date"], 10.0, 10.0)
    prof = mr.launch_profile(bars)
    assert prof is not None
    assert prof["zt10"] == 1
    assert prof["zt20"] == 3


def test_launch_profile_range20_upper_shadow_and_avg_volume20():
    e = mr.launch_profile(_e_bars())
    assert e is not None
    assert e["range20"] == pytest.approx(10.2 / 9.8 - 1)
    assert e["upper_shadow"] == pytest.approx(0.0)
    assert e["avg_volume20"] == pytest.approx(1e6)

    bars = _e_bars()
    bars[-1] = _bar("2026-11-21", 10.2, 2.0, low=9.8)
    bars[-1]["open"] = 10.0
    bars[-1]["high"] = 10.6
    prof = mr.launch_profile(bars)
    assert prof is not None
    assert prof["upper_shadow"] == pytest.approx((10.6 - 10.2) / 10.2)

    bars[-1]["high"] = None
    assert mr.launch_profile(bars)["upper_shadow"] is None


def test_consecutive_limit_ups_counts_trailing_run_only():
    bars = _e_bars()
    assert mr.consecutive_limit_ups(bars) == 0
    bars[-2] = _bar("2026-11-20", 11.0, 10.0)
    bars[-1] = _bar("2026-11-21", 12.1, 10.0)
    assert mr.consecutive_limit_ups(bars) == 2
    assert mr.consecutive_limit_ups(bars, limit_pct=19.8) == 0


def test_stage_from_prev_boundaries():
    assert mr.stage_from_prev(None, 2.0, 0) == (MBL_STAGE_UNREADY, None)
    assert mr.stage_from_prev(9.8, 2.0, 0) == (MBL_STAGE_FIRST_BOARD, 1)
    assert mr.stage_from_prev(10.0, 9.8, 2) == (MBL_STAGE_LIANBAN, 3)
    assert mr.stage_from_prev(9.79, 2.0, 0) == (MBL_STAGE_RISING, None)
    assert mr.stage_from_prev(5.0, 2.0, 0) == (MBL_STAGE_RISING, None)
    assert mr.stage_from_prev(4.99, 2.0, 0) == (MBL_STAGE_PENDING, None)
    assert mr.stage_from_prev(-3.0, 2.0, 0) == (MBL_STAGE_PENDING, None)


def test_stage_from_prev_respects_limit_pct():
    assert mr.stage_from_prev(15.0, 2.0, 0, limit_pct=19.8) == (MBL_STAGE_RISING, None)
    assert mr.stage_from_prev(19.8, 19.8, 1, limit_pct=19.8) == (MBL_STAGE_LIANBAN, 2)
    assert mr.stage_from_prev(19.8, 2.0, 0, limit_pct=19.8) == (MBL_STAGE_FIRST_BOARD, 1)


def test_intraday_stage_uses_prev_bars():
    prev = _bars([10.0, 10.0, 11.0, 12.1], [0.0, 0.0, 10.0, 10.0])
    assert mr.intraday_stage(10.0, prev) == (MBL_STAGE_LIANBAN, 3)
    assert mr.intraday_stage(10.0, prev[:-1]) == (MBL_STAGE_LIANBAN, 2)
    assert mr.intraday_stage(9.8, prev) == (MBL_STAGE_LIANBAN, 3)
    assert mr.intraday_stage(6.0, prev) == (MBL_STAGE_RISING, None)
    assert mr.intraday_stage(1.0, prev) == (MBL_STAGE_PENDING, None)
    assert mr.intraday_stage(None, prev) == (MBL_STAGE_UNREADY, None)
