"""单轮批量报价去重缓存测试（scanner.api begin/end_quote_round）。"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from scanner import api


class _Resp:
    def __init__(self, items):
        self._items = items

    def json(self):
        return {"data": {"items": self._items}}


class _Session:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        syms = parse_qs(urlparse(url).query)["symbol"][0].split(",")
        self.calls.append(list(syms))
        return _Resp([{"quote": {"symbol": s, "current": 10.0}} for s in syms])


def test_quote_round_cache_dedups_across_calls_and_clears(monkeypatch):
    session = _Session()
    monkeypatch.setattr(api, "_request_with_retry", lambda sess, url: sess.get(url))
    api.begin_quote_round()
    try:
        first = api.fetch_hot_quotes_batch(session, ["SZ300001", "SZ300002"], batch_size=10)
        assert set(first) == {"SZ300001", "SZ300002"}
        assert len(session.calls) == 1

        second = api.fetch_hot_quotes_batch(session, ["SZ300002", "SZ300003"], batch_size=10)
        assert set(second) == {"SZ300002", "SZ300003"}
        assert session.calls[-1] == ["SZ300003"]

        third = api.fetch_hot_quotes_batch(session, ["SZ300001", "SZ300002"], batch_size=10)
        assert set(third) == {"SZ300001", "SZ300002"}
        assert len(session.calls) == 2
    finally:
        api.end_quote_round()

    api.fetch_hot_quotes_batch(session, ["SZ300001"], batch_size=10)
    api.fetch_hot_quotes_batch(session, ["SZ300001"], batch_size=10)
    assert len(session.calls) == 4
