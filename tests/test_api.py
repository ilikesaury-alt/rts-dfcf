from datetime import datetime as _real_dt
from unittest.mock import MagicMock, patch

import pytest
import requests

from scanner.api import (
    _biaosheng_circuit_breaker,
    _fetch_minute_data,
    _normalize_minute_item,
    analyze_intraday,
    analyze_opening_strength,
    compute_surge_sentiment,
    estimate_live_volume,
)
from scanner.config import BEIJING_TZ


class _FakeDatetime:
    """datetime 替身：fromtimestamp 走真实转换，now() 固定为指定时刻（模拟盘中时点）。"""

    def __init__(self, fixed):
        self._fixed = fixed

    def fromtimestamp(self, ts, tz=None):
        return _real_dt.fromtimestamp(ts, tz) if tz else _real_dt.fromtimestamp(ts)

    def now(self, tz=None):
        return self._fixed


class TestComputeSurgeSentiment:
    def test_boiling(self):
        items = [{"percent": 8}] * 10 + [{"percent": 5}] * 5
        r = compute_surge_sentiment(items)
        assert r["phase"] == "boiling"
        assert r["bonus"] == 5

    def test_warm(self):
        items = [{"percent": 5}] * 4 + [{"percent": 3.5}] * 11
        r = compute_surge_sentiment(items)
        assert r["phase"] == "warm"
        assert r["bonus"] == 2

    def test_frozen(self):
        items = [{"percent": -3}] * 10 + [{"percent": -1}] * 5
        r = compute_surge_sentiment(items)
        assert r["phase"] == "frozen"
        assert r["bonus"] == -5

    def test_cool(self):
        items = [{"percent": 0.5}] * 10 + [{"percent": -0.5}] * 5
        r = compute_surge_sentiment(items)
        assert r["phase"] == "cool"
        assert r["bonus"] == -2

    def test_neutral(self):
        items = [{"percent": 2}] * 10 + [{"percent": 1}] * 5
        r = compute_surge_sentiment(items)
        assert r["phase"] == "neutral"
        assert r["bonus"] == 0

    def test_empty_items(self):
        r = compute_surge_sentiment([])
        assert r["phase"] == "cool"
        assert r["bonus"] == -2

    def test_string_percent_and_rank_change_coerced(self):
        """回归：原始行情 percent/rank_change 为字符串时不抛 TypeError
        （此前 sum(str + float) 崩溃，拖垮整个扫描周期）。"""
        items = [
            {"percent": "8.5", "rank_change": "500"},
            {"percent": 7.0, "rank_change": 200},
            {"percent": "6.2", "rank_change": None},
            {"percent": None, "rank_change": "-"},
        ]
        r = compute_surge_sentiment(items)
        assert r["phase"] == "boiling"
        assert r["avg_top10_pct"] == pytest.approx(5.42)  # (8.5+7.0+6.2+0.0)/4
        assert r["pct_gt_5_ratio"] == pytest.approx(0.75)
        assert r["avg_rank_churn"] == pytest.approx(175.0)  # (500 + 200 + 0 + 0) / 4


class TestBiaoshengCircuitBreaker:
    def test_success_updates_cache(self):
        raw = [{"symbol": "300001"}]
        r = _biaosheng_circuit_breaker(raw, success=True)
        assert r == raw

    def test_success_with_empty(self):
        r = _biaosheng_circuit_breaker([], success=True)
        assert r == []

    def test_failure_returns_cached(self):
        _biaosheng_circuit_breaker([{"symbol": "300001"}], success=True)
        r = _biaosheng_circuit_breaker([], success=False)
        assert r == [{"symbol": "300001"}]

    def test_failure_no_cache_returns_empty(self):
        from scanner.api import _biaosheng_cb

        _biaosheng_cb["cached"] = []
        r = _biaosheng_circuit_breaker([], success=False)
        assert r == []

    def test_three_failures_enters_cooldown(self):
        from scanner.api import _biaosheng_cb

        _biaosheng_cb["cached"] = [{"symbol": "300001"}]
        _biaosheng_cb["failures"] = 0
        _biaosheng_cb["cooldown_until"] = 0

        for _ in range(3):
            _biaosheng_circuit_breaker([], success=False)

        assert _biaosheng_cb["cooldown_until"] > 0


_minute_5_items = [
    {"current": 100.0, "volume": 500},
    {"current": 100.5, "volume": 600},
    {"current": 101.0, "volume": 700},
    {"current": 101.5, "volume": 400},
    {"current": 102.0, "volume": 300},
]


class TestAnalyzeOpeningStrength:
    def test_strong_opening(self):
        with patch(
            "scanner.api._fetch_minute_data",
            return_value=_minute_5_items
            + [
                {"current": 102.0, "volume": 200},
            ],
        ):
            score = analyze_opening_strength(MagicMock(), "300501")
        assert score is not None
        assert score > 0

    def test_weak_opening(self):
        items = [{"current": 100.0, "volume": 500}, {"current": 99.0, "volume": 600}]
        with patch("scanner.api._fetch_minute_data", return_value=items):
            score = analyze_opening_strength(MagicMock(), "300502")
        assert score is None or score < 0

    def test_insufficient_data_returns_none(self):
        items = [{"current": 100.0, "volume": 500}] * 3
        with patch("scanner.api._fetch_minute_data", return_value=items):
            score = analyze_opening_strength(MagicMock(), "300503")
        assert score is None


class TestAnalyzeIntraday:
    def test_returns_float_for_good_data(self):
        items = [{"current": 100.0 + i * 0.1, "volume": 100} for i in range(250)]
        with patch("scanner.api._fetch_minute_data", return_value=items):
            score = analyze_intraday(MagicMock(), "300999")
        assert isinstance(score, float)

    def test_insufficient_data_returns_none(self):
        items = [{"current": 100.0, "volume": 100}]
        with patch("scanner.api._fetch_minute_data", return_value=items):
            score = analyze_intraday(MagicMock(), "300111")
        assert score is None

    def test_none_data_returns_none(self):
        with patch("scanner.api._fetch_minute_data", return_value=None):
            score = analyze_intraday(MagicMock(), "300222")
        assert score is None


class TestEstimateLiveVolume:
    def test_basic_estimate(self):
        items = [{"current": 100.0, "volume": 100}] * 120
        with patch("scanner.api._fetch_minute_data", return_value=items):
            vol = estimate_live_volume(MagicMock(), "300333")
        assert vol == 24000.0

    def test_none_data_returns_none(self):
        with patch("scanner.api._fetch_minute_data", return_value=None):
            vol = estimate_live_volume(MagicMock(), "300444")
        assert vol is None


class TestNormalizeMinuteItem:
    def test_raw_array_normalized_to_dict(self):
        # 列序与 fetch_kline 一致: [ts, volume, open, high, low, close, chg, percent, turnoverrate, amount]
        raw = [1609459200000, 500, 99.0, 102.0, 98.0, 101.0, 1.0, 1.0, 0.5, 50500.0]
        d = _normalize_minute_item(raw)
        assert isinstance(d, dict)
        assert d["volume"] == 500
        # current = close = raw[5]
        assert d["current"] == 101.0
        # avg_price = amount / volume = 50500 / 500
        assert d["avg_price"] == pytest.approx(101.0)

    def test_dict_passthrough(self):
        raw = {"current": 10.0, "volume": 1}
        assert _normalize_minute_item(raw) is raw

    def test_short_array_safe(self):
        d = _normalize_minute_item([1])
        assert d["current"] == 0.0

    def test_array_preserves_high_low_percent(self):
        """2026-08-17 审查修复：数组形态保留 high/low/percent——盘中分时兜底
        minute_bar.build_today_bar_from_minute 依赖 high/low 构造今日 bar 振幅、percent 构造
        今日涨幅，此前被裁剪丢弃（high/low 恒=current）致振幅失真。"""
        raw = [1609459200000, 500, 99.0, 102.0, 98.0, 101.0, 1.0, 1.5, 0.5, 50500.0]
        d = _normalize_minute_item(raw)
        assert d["high"] == 102.0
        assert d["low"] == 98.0
        assert d["percent"] == 1.5

    def test_short_array_high_low_percent_zero(self):
        d = _normalize_minute_item([1])
        assert d["high"] == 0.0
        assert d["low"] == 0.0
        assert d["percent"] == 0.0

    def test_string_values_coerced(self):
        """回归：分时接口与 kline 同源，偶发返回字符串/None/NaN 数值字段。
        保持字符串会让 analyze_opening_strength / estimate_live_volume 抛 TypeError
        丢分时信号（与 fetch_kline 的 _num 同族修复）。"""
        raw = [1609459200000, "500", 99.0, 102.0, 98.0, "101.0", 1.0, 1.0, 0.5, "50500.0"]
        d = _normalize_minute_item(raw)
        assert isinstance(d["volume"], float) and d["volume"] == 500.0
        assert isinstance(d["current"], float) and d["current"] == 101.0
        assert isinstance(d["avg_price"], float) and d["avg_price"] == pytest.approx(101.0)

    def test_dict_string_values_coerced_by_fetch(self):
        """dict 直通形态的字符串字段由 _fetch_minute_data 统一兜底强转，
        三个消费者（opening_strength/live_volume/intraday）不抛 TypeError。"""
        raw_items = [
            {"timestamp": 1609459200000 + i * 60000, "volume": "100", "avg_price": "10.0", "current": "10.0"}
            for i in range(20)
        ]
        fake_resp = MagicMock()
        fake_resp.json.return_value = {"data": {"items": raw_items}}
        with patch("scanner.api._request_with_retry", return_value=fake_resp):
            items = _fetch_minute_data(MagicMock(), "300555")
        assert items is not None
        assert isinstance(items[0]["current"], float)
        assert isinstance(items[0]["volume"], float)
        # 消费者不再崩溃
        assert analyze_opening_strength(MagicMock(), "300555") is not None
        assert estimate_live_volume(MagicMock(), "300555") is not None
        assert analyze_intraday(MagicMock(), "300555") is not None


class TestFetchMinuteDataRawArray:
    def test_raw_array_items_yield_dicts(self):
        raw_items = [
            [1609459200000 + i * 60000, 100, 10.0 + i, 10.0 + i, 10.0 + i, 10.0 + i, 1.0, 1.0, 0.5, 1000.0 + i * 100]
            for i in range(30)
        ]
        fake_resp = MagicMock()
        fake_resp.json.return_value = {"data": {"items": raw_items}}
        with patch("scanner.api._request_with_retry", return_value=fake_resp):
            items = _fetch_minute_data(MagicMock(), "300001")
        assert items is not None
        assert all(isinstance(it, dict) for it in items)
        assert items[0]["current"] == 10.0
        assert items[0]["avg_price"] == pytest.approx(10.0)
        # 消费者按 dict 访问不应崩溃
        score = analyze_intraday(MagicMock(), "300001")
        assert isinstance(score, float)
        opening = analyze_opening_strength(MagicMock(), "300001")
        assert opening is not None


class TestFetchMarketCapsCoercion:
    """回归：batch quote 各字段强转 float，字符串/缺失不抛 TypeError（拖垮扫描）。"""

    def _fake_resp(self, payload):
        r = MagicMock()
        r.json.return_value = payload
        return r

    def test_market_caps_values_coerced(self):
        from scanner.api import fetch_market_caps_batch

        payload = {
            "data": {
                "SZ300001": {
                    "quote": {
                        "symbol": "SZ300001",
                        "market_capital": "5000000000",
                        "float_market_capital": "3000000000",
                        "turnover_rate": "5.5",
                        "current": "12.5",
                        "percent": "3.2",
                    }
                },
                "SZ300002": {"quote": {"symbol": "SZ300002"}},  # 缺数值字段 → 0.0
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            result = fetch_market_caps_batch(MagicMock(), ["SZ300001", "SZ300002"])
        q1 = result["SZ300001"]
        assert q1["market_cap"] == 5000000000.0 and isinstance(q1["market_cap"], float)
        assert q1["circ_market_cap"] == 3000000000.0
        assert q1["turnover_rate"] == 5.5
        assert q1["current"] == 12.5 and q1["percent"] == 3.2
        q2 = result["SZ300002"]
        assert q2["market_cap"] == 0.0 and q2["percent"] == 0.0

    def test_items_array_form_coerced(self):
        from scanner.api import fetch_market_caps_batch

        payload = {
            "data": {
                "items": [
                    {
                        "quote": {
                            "symbol": "SZ300003",
                            "market_capital": "1000000000",
                            "float_market_capital": "800000000",
                            "turnover_rate": 2.0,
                            "current": 20.0,
                            "percent": "1.5",
                        }
                    }
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            result = fetch_market_caps_batch(MagicMock(), ["SZ300003"])
        assert result["SZ300003"]["current"] == 20.0
        assert result["SZ300003"]["percent"] == 1.5
        assert isinstance(result["SZ300003"]["percent"], float)


class TestFetchListSoftErrorCircuitBreaker:
    """软错误（HTTP 200 但 data 缺失/为空）必须按失败计，不得重置熔断计数。"""

    def _fake_resp(self, payload):
        r = MagicMock()
        r.json.return_value = payload
        return r

    def test_biaosheng_empty_data_not_success(self):
        from scanner.api import _biaosheng_cb, fetch_biaosheng

        _biaosheng_cb["failures"] = 0
        _biaosheng_cb["cooldown_until"] = 0
        _biaosheng_cb["cached"] = []
        resp = self._fake_resp({"error_code": 40016, "error_description": "too many requests"})
        with patch("scanner.api._request_with_retry", return_value=resp):
            r = fetch_biaosheng(MagicMock(), 100)
        assert r == []
        assert _biaosheng_cb["failures"] == 1, "软错误应按失败计，熔断计数递增"

    def test_biaosheng_real_data_is_success(self):
        from scanner.api import _biaosheng_cb, fetch_biaosheng

        _biaosheng_cb["failures"] = 0
        _biaosheng_cb["cooldown_until"] = 0
        _biaosheng_cb["cached"] = []
        resp = self._fake_resp({"data": {"items": [{"symbol": "SZ300001"}]}})
        with patch("scanner.api._request_with_retry", return_value=resp):
            r = fetch_biaosheng(MagicMock(), 100)
        assert r == [{"symbol": "SZ300001"}]
        assert _biaosheng_cb["failures"] == 0, "正常数据重置失败计数"


class TestFetchBiaoshengPagination:
    """飙升榜必须**翻页拼装**（2026-11-13 实测：上游把单页上限压到 8 条）。

    旧实现只取第 1 页 ⇒ 「飙升榜」退化成「前 8 名」⇒ 当日创业板候选 1~2 只、
    候选池整天 0 只（面板「创业板共 0 只」），并连带 B/C 段无快照。
    """

    def _fake_resp(self, items):
        r = MagicMock()
        r.json.return_value = {"data": {"items": items}}
        return r

    def _reset_cb(self):
        from scanner.api import _biaosheng_cb

        _biaosheng_cb["failures"] = 0
        _biaosheng_cb["cooldown_until"] = 0
        _biaosheng_cb["cached"] = []
        _biaosheng_cb["stale_warned"] = False

    def _run(self, pages):
        from scanner.api import fetch_biaosheng

        calls: list[str] = []

        def _req(session, url):
            calls.append(url)
            return self._fake_resp(pages[len(calls) - 1])

        self._reset_cb()
        with patch("scanner.api._request_with_retry", side_effect=_req):
            return fetch_biaosheng(MagicMock(), 100), calls

    def test_pages_are_concatenated(self):
        """8 条/页时逐页拼接，末页（空）即停。"""
        pages = [
            [{"symbol": f"SZ30000{i}"} for i in range(1, 9)],
            [{"symbol": f"SZ30001{i}"} for i in range(1, 9)],
            [],
        ]
        rows, calls = self._run(pages)
        assert [r["symbol"] for r in rows] == [f"SZ30000{i}" for i in range(1, 9)] + [
            f"SZ30001{i}" for i in range(1, 9)
        ]
        assert len(calls) == 3, "两页满 + 一页空 ⇒ 3 次请求"
        assert "page=2" in calls[1]

    def test_single_full_page_issues_one_request(self):
        """上游恢复单页 100 条时**只有 1 次请求**（翻页不带来额外成本）。"""
        rows, calls = self._run([[{"symbol": f"SZ3{i:05d}"} for i in range(100)]])
        assert len(rows) == 100
        assert len(calls) == 1

    def test_repeated_page_does_not_loop_forever(self):
        """上游不认 page 参数（每页都回同一批）⇒ 零新增即停，不得死循环。"""
        rows, calls = self._run([[{"symbol": "SZ300001"}]] * 20)
        assert [r["symbol"] for r in rows] == ["SZ300001"]
        assert len(calls) == 2

    def test_first_page_failure_counts_as_failure(self):
        from scanner.api import _biaosheng_cb, fetch_biaosheng

        self._reset_cb()
        with patch("scanner.api._request_with_retry", side_effect=requests.RequestException("boom")):
            rows = fetch_biaosheng(MagicMock(), 100)
        assert rows == []
        assert _biaosheng_cb["failures"] == 1, "第 1 页就失败 ⇒ 按软错误计（原语义不变）"

    def test_tail_page_failure_keeps_earlier_pages(self):
        """尾页抖动不应把已到手的前几页整榜归零。"""
        from scanner.api import fetch_biaosheng

        calls: list[str] = []
        first = [{"symbol": f"SZ30000{i}"} for i in range(1, 9)]

        def _req(session, url):
            calls.append(url)
            if len(calls) == 1:
                return self._fake_resp(first)
            raise requests.RequestException("tail boom")

        self._reset_cb()
        with patch("scanner.api._request_with_retry", side_effect=_req):
            rows = fetch_biaosheng(MagicMock(), 100)
        assert [r["symbol"] for r in rows] == [r["symbol"] for r in first]


class TestFetchKlineCoercion:
    """回归：K 线 OHLCV/percent 必须强转数值，字符串/None/NaN 不再漏进下游
    closes 算术（此前 close=None 落库后 analyze_short_term 减法抛 TypeError）。"""

    def _fake_resp(self, payload):
        r = MagicMock()
        r.json.return_value = payload
        return r

    def test_ohlcv_values_coerced(self):
        from scanner.api import fetch_kline

        # 列序: [ts, volume, open, high, low, close, chg, percent, ...]
        payload = {
            "data": {
                "item": [
                    [1609459200000, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            kline = fetch_kline(MagicMock(), "SZ300001", days=15)
        assert kline is not None and len(kline) == 1
        bar = kline[0]
        assert isinstance(bar["open"], float) and bar["open"] == 10.5
        assert isinstance(bar["close"], float) and bar["close"] == 10.8
        assert isinstance(bar["volume"], float) and bar["volume"] == 500.0
        assert isinstance(bar["percent"], float) and bar["percent"] == 2.3

    def test_none_and_nan_ohlcv_do_not_crash(self):
        from scanner.api import fetch_kline

        payload = {
            "data": {
                "item": [
                    [1609459200000, None, None, None, None, None, None, None],
                    [1609459200000, float("nan"), "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            kline = fetch_kline(MagicMock(), "SZ300001", days=15)
        assert kline is not None
        # 2026-08-11 契约收紧（重构 P0-1）：make_kline_bar 统一剔除 close<=0 脏 bar
        # （与 get_cached_kline 口径一致，此前 fetch_kline 保留 close=0 靠 analyze_* 兜底，
        # 两个生产端行为不一致）。None bar 的 close 归 0 → 被剔除；NaN/字符串 bar 正常强转保留。
        assert len(kline) == 1
        assert kline[0]["open"] == 10.5 and kline[0]["close"] == 10.8

    def test_short_item_skipped(self):
        from scanner.api import fetch_kline

        # 缺列 item（长度 <8）应跳过该根，不抛 IndexError
        payload = {
            "data": {
                "item": [
                    [1609459200000, "500"],
                    [1609459200000, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            kline = fetch_kline(MagicMock(), "SZ300001", days=15)
        assert kline is not None and len(kline) == 1
        assert kline[0]["close"] == 10.8

    def test_malformed_timestamp_bar_skipped_not_abort(self):
        """回归：时间戳为 None/字符串等脏值时应跳过该根 bar，而不是抛异常
        拖垮整只票的 K 线解析（datetime.fromtimestamp 对 None/str 抛 TypeError）。"""
        from scanner.api import fetch_kline

        good_ts = 1609459200000
        payload = {
            "data": {
                "item": [
                    [None, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                    ["not-a-number", "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                    [good_ts, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            kline = fetch_kline(MagicMock(), "SZ300001", days=15)
        assert kline is not None and len(kline) == 1
        assert kline[0]["close"] == 10.8
        assert kline[0]["timestamp"] == good_ts

    def test_negative_or_zero_timestamp_bar_skipped(self):
        """回归：时间戳为 0/负值（无法映射为有效交易日）的 bar 同样跳过，
        避免产出 1970 年脏日期。"""
        from scanner.api import fetch_kline

        good_ts = 1609459200000
        payload = {
            "data": {
                "item": [
                    [0, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                    [-1, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                    [good_ts, "500", "10.5", 11.0, "10.0", 10.8, 1.0, "2.3"],
                ]
            }
        }
        with patch("scanner.api._request_with_retry", return_value=self._fake_resp(payload)):
            kline = fetch_kline(MagicMock(), "SZ300001", days=15)
        assert kline is not None and len(kline) == 1
        assert kline[0]["close"] == 10.8


class TestNumInf:
    """回归：_num 对 ±inf 必须按 0 处理（此前仅判 `f != f`，inf 会漏进下游）。

    Python json 默认可解析 JSON 字面量 NaN/Infinity，inf 与数值比较恒为真/假，
    会绕过 s.current > MAX_STOCK_PRICE 等越界判断，与 NaN 同族。
    """

    def test_inf_coerced_to_default(self):
        from scanner.api import _num

        assert _num(float("inf")) == 0.0
        assert _num(float("-inf")) == 0.0

    def test_inf_string_coerced(self):
        from scanner.api import _num

        assert _num("Infinity") == 0.0
        assert _num("-Infinity") == 0.0

    def test_finite_unchanged(self):
        from scanner.api import _num

        assert _num("5.23") == 5.23
        assert _num(None) == 0.0
        assert _num(float("nan")) == 0.0


class TestFetchMarketIndexCoercion:
    """回归：大盘指数涨幅列偶发字符串/NaN 时强转，否则 enhancer 比较抛 TypeError
    拖垮整轮扫描（enhancer._record_dimensions: market_idx_pct > MARKET_STRONG_THRESHOLD）。"""

    def _fake_resp(self, item):
        r = MagicMock()
        r.json.return_value = {"data": {"item": [item]}}
        return r

    def test_string_pct_coerced(self):
        import scanner.api as api

        # 列序: [ts, volume, open, high, low, close, chg, percent, ...]
        with patch(
            "scanner.api._request_with_retry",
            return_value=self._fake_resp([1700000000000, 1, 10, 11, 9, 10, 0.1, "-0.12", 1.2]),
        ):
            api._market_index_cache = (None, None, 0)  # 清缓存防跨测试污染
            pct = api.fetch_market_index(MagicMock())
        assert isinstance(pct, float) and pct == pytest.approx(-0.12)
        # 下游比较不再崩溃
        assert (pct > 0.5) is False

    def test_nan_pct_coerced(self):
        import scanner.api as api

        with patch(
            "scanner.api._request_with_retry",
            return_value=self._fake_resp([1700000000000, 1, 10, 11, 9, 10, 0.1, float("nan"), 1.2]),
        ):
            api._market_index_cache = (None, None, 0)
            pct = api.fetch_market_index(MagicMock())
        assert pct == 0.0  # NaN → 0（中性，不触发大盘强弱标签）

    def test_none_pct_returns_none(self):
        import scanner.api as api

        with patch(
            "scanner.api._request_with_retry",
            return_value=self._fake_resp([1700000000000, 1, 10, 11, 9, 10, 0.1, None, 1.2]),
        ):
            api._market_index_cache = (None, None, 0)
            pct = api.fetch_market_index(MagicMock())
        assert pct is None

    def test_picks_latest_bar_in_window(self):
        """回归（2026-08-19）：count=2 & begin=now-3d 只返回窗口内最旧两根 bar，
        items[-1] 错取昨日涨幅（创业板指当日 -6.26% 被读成昨日 -0.93% → 大盘中性）。
        窗口内 3 根 bar 时必须取最后一根（当日）且 URL 用 count=5。"""
        import scanner.api as api

        # 列序: [ts, volume, open, high, low, close, chg, percent, ...]
        # ts = 北京时区当日 00:00 的 epoch ms（雪球日K时间戳语义）
        bars = [
            [1786896000000, 1, 10, 11, 9, 10, 0.1, 3.14, 1.2],  # 08-17
            [1786982400000, 1, 10, 11, 9, 10, 0.1, -0.93, 1.2],  # 08-18
            [1787068800000, 1, 10, 11, 9, 10, 0.1, -6.26, 1.2],  # 08-19（当日崩盘）
        ]
        resp = MagicMock()
        resp.json.return_value = {"data": {"item": bars}}
        url_seen = {}

        def fake_get(_session, url):
            url_seen["url"] = url
            return resp

        with patch("scanner.api._request_with_retry", side_effect=fake_get):
            api._market_index_cache = (None, None, 0)
            pct = api.fetch_market_index(MagicMock())
        assert pct == pytest.approx(-6.26), f"应取当日涨幅，got {pct}"
        assert "count=5" in url_seen["url"], "窗口内最多 3 根交易日 bar，count 必须覆盖全部"

    def test_meta_exposes_bar_date(self):
        """bar 日期是「读到哪一天的数据」的权威证据（曾把 -6.26% 读成 -0.93% 而无痕）。"""
        import scanner.api as api

        bars = [
            [1786896000000, 1, 10, 11, 9, 10, 0.1, 3.14, 1.2],  # 08-17
            [1786982400000, 1, 10, 11, 9, 10, 0.1, -0.93, 1.2],  # 08-18
            [1787068800000, 1, 10, 11, 9, 10, 0.1, -6.26, 1.2],  # 08-19（当日崩盘）
        ]
        resp = MagicMock()
        resp.json.return_value = {"data": {"item": bars}}
        with patch("scanner.api._request_with_retry", return_value=resp):
            api._market_index_cache = (None, None, 0)
            api.fetch_market_index(MagicMock())
        pct, bar_date = api.get_market_index_meta()
        assert pct == pytest.approx(-6.26)
        assert bar_date == "2026-08-19"

    def test_stale_bar_warns_and_meta_records(self, monkeypatch, capsys):
        """读到旧 bar（bar 日期 < 今日且交易日 09:30 后）→ fail-loud 告警 + meta 记录证据。"""
        import scanner.api as api

        now = _real_dt(2026, 8, 19, 14, 59, tzinfo=BEIJING_TZ)
        monkeypatch.setattr("scanner.api.datetime", _FakeDatetime(now))
        bars = [
            [1786896000000, 1, 10, 11, 9, 10, 0.1, 3.14, 1.2],  # 08-17
            [1786982400000, 1, 10, 11, 9, 10, 0.1, -0.93, 1.2],  # 08-18（旧 bar）
        ]
        resp = MagicMock()
        resp.json.return_value = {"data": {"item": bars}}
        with patch("scanner.api._request_with_retry", return_value=resp):
            api._market_index_cache = (None, None, 0)
            pct = api.fetch_market_index(MagicMock())
        assert pct == pytest.approx(-0.93)
        assert api.get_market_index_meta()[1] == "2026-08-18"
        # ⚠ 告警走 **stderr**（2026-11-12）：共享模块的 print 打 stdout 会污染
        # `--json` 的输出（机器消费方 json.loads 直接炸）。改到 stderr 后这里
        # 必须跟着断 err 而不是 out。
        err = capsys.readouterr().err
        assert "读到旧 bar" in err and "2026-08-18" in err

    def test_no_stale_warning_before_open(self, monkeypatch, capsys):
        """开盘前（<09:30）今日 bar 尚未生成，读到昨日 bar 属正常 → 不告警。"""
        import scanner.api as api

        now = _real_dt(2026, 8, 19, 9, 15, tzinfo=BEIJING_TZ)
        monkeypatch.setattr("scanner.api.datetime", _FakeDatetime(now))
        bars = [
            [1786896000000, 1, 10, 11, 9, 10, 0.1, 3.14, 1.2],
            [1786982400000, 1, 10, 11, 9, 10, 0.1, -0.93, 1.2],
        ]
        resp = MagicMock()
        resp.json.return_value = {"data": {"item": bars}}
        with patch("scanner.api._request_with_retry", return_value=resp):
            api._market_index_cache = (None, None, 0)
            api.fetch_market_index(MagicMock())
        out = capsys.readouterr().out
        assert "读到旧 bar" not in out


class TestSessionExpirySelfHeal:
    """回归（2026-08-12）：长驻进程雪球 cookie 失效后，所有 API 请求返回 401/403/
    登录页 HTML，K 线补拉静默失败导致列表饿死。现于 _request_with_retry 统一自愈：
    检测失效信号 → 清 cookie 重建 → 重试一次。"""

    @pytest.fixture(autouse=True)
    def _offline_handshake(self, monkeypatch):
        """隔离三条握手通道的网络与退避状态。

        `_handshake` 现在会先试 curl_cffi 与外部 cookie —— 不中和就会在单测里真联网；
        退避状态是模块级全局，不重置则前一个用例的冷却会把后一个用例挡成 False。
        """
        import scanner.api as api_mod

        monkeypatch.setattr(api_mod, "_curl_requests_module", lambda: None)
        monkeypatch.setattr(api_mod, "resolve_xq_cookie", lambda: "")
        monkeypatch.setattr(api_mod, "_handshake_fail_streak", 0)
        monkeypatch.setattr(api_mod, "_handshake_blocked_until", 0.0)
        yield

    class _FakeCookies:
        def __init__(self):
            self.cleared = False
            self.jar: dict[str, str] = {}

        def clear(self):
            self.cleared = True
            self.jar.clear()

        def update(self, mapping):
            self.jar.update(mapping)

        def get(self, name, default=None):
            # 2026-10-21：`_has_auth_cookie` 用 cookies.get("xq_a_token") 作握手唯一判据，
            # 假件必须能表达“握手到底有没有拿到 token”，否则新逻辑在测试里恒判失败。
            return self.jar.get(name, default)

    class _FakeResp:
        def __init__(
            self,
            status_code,
            content_type="application/json",
            url="https://stock.xueqiu.com/v5/stock/chart/kline.json",
            body=None,
        ):
            self.status_code = status_code
            self.headers = {"Content-Type": content_type}
            self.url = url
            self._body = body if body is not None else {}

        def json(self):
            return self._body

        def raise_for_status(self):
            # 2026-08-29：原实现抛裸 `Exception(f"HTTP {n}")`。真实
            # requests.Response 抛的是 `requests.HTTPError`（RequestException 子类），
            # 而生产代码 `_request_with_retry` 只捕获 RequestException 族——假件抛裸
            # Exception 会让异常绕过重试逻辑直接冒泡，测试并未真正走通重试路径。
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

    class _FakeSession:
        def __init__(self, responses, handshake_token=True):
            self.responses = list(responses)
            self.cookies = TestSessionExpirySelfHeal._FakeCookies()
            self.calls = []
            # True：握手成功（写入 xq_a_token）；False：模拟 567 反爬挑战拿不到 token
            self.handshake_token = handshake_token

        def get(self, url, timeout=None, headers=None):
            self.calls.append(url)
            if "xueqiu.com/hq" in url:
                # 重建握手请求单独返回（不消耗 API 响应队列）
                if self.handshake_token:
                    self.cookies.jar["xq_a_token"] = "fake-token"
                    return TestSessionExpirySelfHeal._FakeResp(200)
                return TestSessionExpirySelfHeal._FakeResp(567, content_type="text/html; charset=utf-8")
            if not self.responses:
                # 2026-08-29：队列耗尽时原实现抛 IndexError，会被误当成"重试逻辑异常"。
                # 真实 HTTP 客户端不会因"调用次数超出脚本预期"而崩，而是继续返回最后一次
                # 的响应。用 503（可重试的 5xx）表达"服务持续不可用"，让重试逻辑按真实
                # 语义跑完而不是意外炸掉。
                return TestSessionExpirySelfHeal._FakeResp(503)
            return self.responses.pop(0)

    def test_401_triggers_rebuild_and_retries(self):
        from scanner.api import _request_with_retry

        sess = self._FakeSession([self._FakeResp(401), self._FakeResp(200)])
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=2)
        assert resp.status_code == 200
        assert sess.cookies.cleared
        # 重建握手请求发给 /hq
        assert any("xueqiu.com/hq" in u for u in sess.calls)

    def test_html_login_page_triggers_rebuild(self):
        from scanner.api import _request_with_retry

        sess = self._FakeSession(
            [
                self._FakeResp(200, content_type="text/html; charset=utf-8", url="https://passport.xueqiu.com/"),
                self._FakeResp(200),
            ]
        )
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=2)
        assert resp.status_code == 200
        assert sess.cookies.cleared

    def test_normal_json_no_rebuild(self):
        from scanner.api import _request_with_retry

        sess = self._FakeSession([self._FakeResp(200)])
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=2)
        assert resp.status_code == 200
        assert not sess.cookies.cleared

    def test_server_error_does_not_rebuild(self):
        # 5xx 是服务端问题，非 cookie 失效，走既有重试而非重建 session
        from scanner.api import _request_with_retry

        sess = self._FakeSession([self._FakeResp(500), self._FakeResp(200)])
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=2)
        assert resp.status_code == 200
        assert not sess.cookies.cleared

    def test_rebuild_only_once(self):
        # 重建后仍 401 → 不再重复重建，按原逻辑抛错（防重建风暴）
        import pytest

        from scanner.api import _request_with_retry

        sess = self._FakeSession([self._FakeResp(401), self._FakeResp(401), self._FakeResp(401)])
        with pytest.raises(requests.RequestException):
            _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=3)
        # 只重建过一次（重建握手 + 3 次 API 请求 = 4 次 get）
        assert sess.calls.count("https://xueqiu.com/hq") == 1

    def test_400_400016_triggers_rebuild(self):
        """2026-08-19 回归：cookie 过期后雪球返回 HTTP 400 + error_code=400016
        （而非 401/403）。此前漏检导致自愈不触发 → 市值批量查询全批失败。
        400016 签名应触发重建并重试成功。"""
        from scanner.api import _request_with_retry

        expired = self._FakeResp(
            400,
            body={
                "error_description": "遇到错误，请刷新页面或者重新登录帐号后再试",
                "error_uri": "/v5/stock/batch/quote.json",
                "error_code": "400016",
            },
        )
        sess = self._FakeSession([expired, self._FakeResp(200)])
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/stock/batch/quote.json?symbol=x", max_retries=2)
        assert resp.status_code == 200
        assert sess.cookies.cleared
        assert any("xueqiu.com/hq" in u for u in sess.calls)

    def test_567_waf_challenge_triggers_rebuild(self):
        """回归（2026-10-21）：雪球 WAF 对 GET /hq 返回 HTTP 567「请求异常已被安全策略
        拦截」挑战页（不写 xq_a_token）时，后续所有 /v5/ 接口恒 400016。

        线上症状：`_refresh_session` 自己也用被拦的 UA 握手 ⇒ 永远拿不到 token ⇒
        "重建 cookie 后重试"自愈路径空转，飙升榜恒空、终端只打
        `[!] 飙升榜数据为空，等待刷新...`。
        567 必须被识别为失效信号（触发换 UA 档位重建），而不是当普通 4xx 重试。
        """
        from scanner.api import _is_session_expired

        assert _is_session_expired(self._FakeResp(567, content_type="text/html; charset=utf-8"))

    def test_handshake_returns_false_when_no_token(self):
        """握手判据是 xq_a_token，不是 HTTP 200。全部 UA 档位都被 567 挡住时
        `_refresh_session` 必须返回 False（供上层告警"反爬挑战"而非"cookie 过期"）。

        `_FakeSession` 的 handshake_token=False 模拟持续 567，故重建必然失败。
        """
        from scanner.api import _XUEQIU_HANDSHAKE_PROFILES, _refresh_session

        sess = self._FakeSession([], handshake_token=False)
        assert _refresh_session(sess) is False
        # 每次重建都必须试满所有 UA 档位（单档失败不等于雪球全站不可用）
        assert sess.calls.count("https://xueqiu.com/hq") == len(_XUEQIU_HANDSHAKE_PROFILES)

    def test_handshake_accepts_token_not_just_200(self):
        """反向守卫：握手拿到 200 但**没有** xq_a_token 时必须判失败。

        只认状态码的实现会在此失效：雪球只给 acw_tc、不给 token 的会话调任何
        /v5/ 接口都是 400016（实测），把 200 当成功会让自愈白跑一轮。
        """
        from scanner.api import _has_auth_cookie

        class _Sess:
            def __init__(self, jar):
                self.cookies = type("C", (), {"get": lambda self, k, d=None: jar.get(k, d)})()

        assert _has_auth_cookie(_Sess({"acw_tc": "x"})) is False  # 只有 WAF cookie
        assert _has_auth_cookie(_Sess({"xq_a_token": "t"})) is True

    def test_4xx_caught_and_retried(self, monkeypatch):
        """回归（2026-08-29）：4xx 经 raise_for_status() 抛出的 HTTPError 必须被
        _request_with_retry 的 `except requests.RequestException` 分支捕获并重试。

        覆盖缺口：本分支此前没有任何测试真正验证"捕获后重试"——其余 4xx 用例要么
        走 session 重建、要么断言抛错，把捕获分支改成不匹配的异常类型也照样全绿。
        本用例断言"重试后成功返回"，是该分支唯一的守护。
        """
        from scanner.api import _request_with_retry

        slept: list[float] = []
        monkeypatch.setattr("scanner.api.time.sleep", lambda s: slept.append(s))
        sess = self._FakeSession([self._FakeResp(404), self._FakeResp(200)])
        resp = _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=2)
        assert resp.status_code == 200  # 捕获后重试并成功
        assert slept, "捕获 RequestException 后应退避重试，而非直接抛出"
        assert not sess.cookies.cleared  # 404 不是会话失效，不得重建

    def test_400_other_error_no_rebuild(self):
        """普通 400 业务错误（非 400016）不应触发 cookie 重建——防止误判
        参数错误为会话失效而清 cookie 打断正常请求。

        2026-08-29：max_retries 设为 1（单次尝试后即耗尽），使调用确实抛错。
        原为 max_retries=2 + 末尾补一个 200 —— 在假件改成抛真实 HTTPError 后，
        第二次尝试会拿到那个 200 并成功返回，根本不会抛错（原断言靠假件抛裸
        Exception 绕过重试逻辑才成立）。
        """
        from scanner.api import _request_with_retry

        bad_request = self._FakeResp(400, body={"error_code": "405000", "error_description": "参数错误"})
        sess = self._FakeSession([bad_request])
        with pytest.raises(requests.RequestException):
            _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=1)
        assert not sess.cookies.cleared

    def test_400_non_json_no_rebuild(self):
        """400 但响应不是 JSON（网关错误页）不触发重建。"""
        from scanner.api import _request_with_retry

        resp = requests.Response()
        resp.status_code = 400
        resp.headers = {"Content-Type": "text/plain"}
        resp._content = b"Bad Gateway"
        resp.url = "https://stock.xueqiu.com/v5/x"
        sess = self._FakeSession([resp, self._FakeResp(200)])
        with pytest.raises(requests.RequestException):
            _request_with_retry(sess, "https://stock.xueqiu.com/v5/x", max_retries=1)
        assert not sess.cookies.cleared

    def test_edgeone_captcha_page_recognized_as_bot_challenge(self):
        """回归（2026-12-14）：EdgeOne 把人机验证页包成 **HTTP 200 + HTML**，只种 acw_tc。

        症状与 567 同款（拿不到 xq_a_token → /v5/ 恒 400016），形态不同。只按状态码
        判会把它读成「雪球没发 cookie」，告警就会指向错误方向（cookie 过期）。
        """
        from scanner.api import _is_bot_challenge, _is_session_expired

        def _page(text: str) -> requests.Response:
            r = requests.Response()
            r.status_code = 200
            r.headers = {"Content-Type": "text/html; charset=utf-8"}
            r._content = text.encode()
            r.url = "https://xueqiu.com/hq"
            return r

        assert _is_bot_challenge(_page('<script>const key="EO-Bot-Captcha-Token=";</script>')) is True
        assert _is_bot_challenge(_page("TencentEOCaptchaWidget")) is True
        assert _is_bot_challenge(_page("<html>normal page</html>")) is False
        # 567 老形态：不是 200，但同样是失效信号（触发自愈重建）
        assert _is_bot_challenge(self._FakeResp(567, content_type="text/html")) is False
        assert _is_session_expired(self._FakeResp(567, content_type="text/html")) is True
        assert _is_session_expired(_page("EO-Bot-Captcha-Token")) is True

    def test_curl_cffi_channel_preferred_and_cookies_transferred(self, monkeypatch):
        """EdgeOne 下唯一自动通道：curl_cffi 的浏览器 TLS 指纹拿到 token 后灌回
        调用方的 requests 会话，且不再白撞三档 UA（少三次 WAF 请求）。"""
        import scanner.api as api_mod

        class _FakeCurlResp:
            status_code = 200
            text = "<html>ok</html>"

        class _FakeCurlSession:
            def __init__(self, impersonate=None):
                self.impersonate = impersonate
                self.cookies = {"acw_tc": "a", "xq_a_token": "curl-token"}

            def get(self, url, timeout=None):
                return _FakeCurlResp()

        class _FakeCurlModule:
            Session = _FakeCurlSession

        monkeypatch.setattr(api_mod, "_curl_requests_module", lambda: _FakeCurlModule)
        sess = self._FakeSession([], handshake_token=False)
        assert api_mod._refresh_session(sess) is True
        assert sess.cookies.jar.get("xq_a_token") == "curl-token"
        assert sess.calls == [], "curl_cffi 已成功，不得再走 UA 档位轮试"

    def test_external_cookie_used_when_probe_passes(self, monkeypatch):
        """人工逃生口：`.env` 的 RTS_XQ_COOKIE 验活通过时直接用，零握手请求。"""
        import scanner.api as api_mod

        monkeypatch.setattr(api_mod, "resolve_xq_cookie", lambda: "u=1; device_id=d; xq_a_token=ext")
        monkeypatch.setattr(api_mod, "_token_usable", lambda session: True)
        sess = self._FakeSession([], handshake_token=False)
        assert api_mod._refresh_session(sess) is True
        assert sess.cookies.jar.get("xq_a_token") == "ext"
        assert sess.cookies.jar.get("device_id") == "d"
        assert sess.calls == []

    def test_stale_external_cookie_falls_back_to_handshake(self, monkeypatch):
        """粘来的 cookie 过期（验活失败）必须回落握手 —— 否则整轮扫描白喂 400016。"""
        import scanner.api as api_mod

        monkeypatch.setattr(api_mod, "resolve_xq_cookie", lambda: "xq_a_token=stale")
        monkeypatch.setattr(api_mod, "_token_usable", lambda session: False)
        sess = self._FakeSession([], handshake_token=True)
        assert api_mod._refresh_session(sess) is True
        assert sess.cookies.jar.get("xq_a_token") == "fake-token"  # 来自握手，不是 stale
        assert sess.calls.count(api_mod.XUEQIU_HANDSHAKE_URL) == 1

    def test_token_probe_rejects_expired_session(self):
        """验活只认「200 + data 非空」：400016 / 空体 / 非 200 一律判不可用。"""
        from scanner.api import _token_usable

        ok = self._FakeSession([self._FakeResp(200, body={"data": {"items": []}})])
        assert _token_usable(ok) is True
        expired = self._FakeSession([self._FakeResp(400, body={"error_code": "400016"})])
        assert _token_usable(expired) is False
        empty = self._FakeSession([self._FakeResp(200, body={})])
        assert _token_usable(empty) is False

    def test_failed_handshake_sets_exponential_cooldown(self, monkeypatch):
        """防封：全通道失败后进入冷却，冷却期内不再发握手请求；连续失败时长翻倍。

        没有这条退避，60s 一轮的扫描在最坏情况下每轮连打 4 次 /hq（curl + 3 档 UA），
        等于持续给 WAF 送流量，被封时间只会变长。
        """
        import time as _time

        import scanner.api as api_mod

        sess = self._FakeSession([], handshake_token=False)
        assert api_mod._refresh_session(sess) is False
        assert sess.calls.count(api_mod.XUEQIU_HANDSHAKE_URL) == len(api_mod._XUEQIU_HANDSHAKE_PROFILES)
        assert api_mod._handshake_blocked_until > _time.time()
        first_wait = api_mod._handshake_blocked_until - _time.time()

        calls_before = len(sess.calls)
        assert api_mod._refresh_session(sess) is False  # 冷却期内直接失败
        assert len(sess.calls) == calls_before, "冷却期内不得再发握手请求"

        assert api_mod._handshake_fail_streak == 2
        second_wait = api_mod._handshake_blocked_until - _time.time()
        assert second_wait > first_wait

    def test_successful_handshake_clears_cooldown(self, monkeypatch):
        """握手成功后冷却状态归零 —— 否则一次历史失败会让后续恢复期被莫名跳过。"""
        import scanner.api as api_mod

        sess = self._FakeSession([], handshake_token=True)
        assert api_mod._refresh_session(sess) is True
        assert api_mod._handshake_fail_streak == 0
        assert api_mod._handshake_blocked_until == 0.0
