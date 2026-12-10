"""横截面特征研究的 persist 口径测试（m032：落库计数优先，老行回退行数）。"""

from __future__ import annotations

from scripts.cs_feature_research import add_features


def _row(symbol: str, persist: int | None, cnt: int) -> dict:
    return {
        "date": "2026-12-10",
        "symbol": symbol,
        "persist": persist,
        "cnt": cnt,
        "price": 10.0,
        "percent": 2.0,
        "speed_1": 0.3,
        "speed_3": 0.6,
        "speed_5": 0.9,
        "amount_surge": 1.2,
        "vol_ratio": 1.5,
        "pct_rank": 0.99,
        "main_net": 5e6,
    }


def test_add_features_prefers_stored_persist():
    rows = [_row("SZ300824", 7, 3), _row("SZ301191", None, 5)]
    out = add_features(rows)
    assert [r["persist"] for r in out] == [7, 5]


def test_add_features_keeps_day_grouping():
    """同日特征分位仍按行计算，persist 替换不影响分组。"""
    rows = [_row("SZ300824", 7, 3), _row("SZ301191", 9, 5)]
    out = add_features(rows)
    assert [r["persist"] for r in out] == [7, 9]
    assert out[0]["percent_rank"] is not None
