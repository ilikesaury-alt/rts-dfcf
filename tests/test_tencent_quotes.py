"""腾讯批量行情解析（scanner/tencent_quotes.py）。"""

from __future__ import annotations

from scanner import tencent_quotes as tq

_SAMPLE = (
    'v_sz300033="51~同花顺~300033~193.55~195.20~195.30~50545~22676~27869~193.55~4~193.54~84~'
    "193.52~5~193.51~35~193.50~62~193.56~4~193.57~5~193.58~146~193.59~127~193.60~7~~"
    "20261223161430~-1.65~-0.85~196.40~193.07~193.55/50545/982549351~50545~98255~1.15~36.10~~"
    "196.40~193.07~1.71~848.54~1456.73~16.95~234.24~156.16~0.81~-99~194.39~53.64~45.45~~~1.95~"
    "98254.9351~46.4520~24~ A A~GP-A-CYB~-14.47~-1.14~1.99~46.95~26.74~306.87~185.01~-3.34~-0.52~"
    '-7.91~438409939~752640000~-20.67~-7.56~438409939~~~-12.14~0.01~~CNY~";'
)


def test_xq_to_tx_mapping():
    assert tq._xq_to_tx("SZ300033") == "sz300033"
    assert tq._xq_to_tx("SH600519") == "sh600519"
    assert tq._xq_to_tx("300033") == "sz300033"
    assert tq._xq_to_tx("600519") == "sh600519"


def test_parse_line_fields_and_flow_net():
    parsed = tq._parse_line(_SAMPLE)
    assert parsed is not None
    sym, row = parsed
    assert sym == "SZ300033"
    assert row["name"] == "同花顺"
    assert row["price"] == 193.55
    assert row["percent"] == -0.85
    assert row["high"] == 196.40 and row["low"] == 193.07
    assert row["amount"] == 98255 * 1e4
    assert row["float_cap"] == 848.54 * 1e8
    assert row["turnover"] == 1.15
    assert row["vol_ratio"] == 0.81
    assert row["flow_net"] == (22676 - 27869) * 100.0 * 194.39
    assert row["ts"] is not None


def test_parse_empty_and_invalid_lines():
    assert tq._parse_line('v_pv_none_match="1"') is None
    assert tq._parse_line('v_sz300033="";') is None
    assert tq._parse_line('v_sz300033="51~同花顺~300033~0~";') is None


def test_fetch_tencent_quotes_batches(monkeypatch):
    batches: list[list[str]] = []

    def fake_batch(batch):
        batches.append(list(batch))
        return {batch[0]: {"price": 1.0}} if batch else {}

    monkeypatch.setattr(tq, "_fetch_batch", fake_batch)
    symbols = [f"SZ30{i:04d}" for i in range(250)]
    out = tq.fetch_tencent_quotes(symbols)
    assert len(batches) == 3
    assert [len(b) for b in batches] == [120, 120, 10]
    assert len(out) == 3
    assert tq.fetch_tencent_quotes([]) == {}
