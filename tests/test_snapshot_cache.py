"""全市场快照共享缓存（scanner.db.snapshot_cache）失效 / 拷贝语义测试。"""

from __future__ import annotations

import json
import sqlite3

import scanner.db.snapshot_cache as snapshot_cache
from scanner.db.queries import get_market_extra_snapshot, get_market_extra_snapshot_with_updated


def _make_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE market_extra_cache("
        "symbol TEXT NOT NULL, date TEXT NOT NULL, data_type TEXT NOT NULL, "
        "payload_json TEXT, updated TEXT, PRIMARY KEY(symbol, date, data_type))"
    )
    conn.execute(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?,?)",
        (
            "SZ300001",
            "2026-12-23",
            "fund_flow",
            json.dumps({"price": 10.0, "main_net": 1.0}),
            "2026-12-23T10:00:00+08:00",
        ),
    )
    conn.execute(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?,?)",
        (
            "SZ300002",
            "2026-12-23",
            "fund_flow",
            json.dumps({"price": 20.0, "main_net": 2.0}),
            "2026-12-23T10:00:00+08:00",
        ),
    )
    conn.commit()
    return conn


def test_load_snapshot_reuses_builder_and_invalidates_on_own_write(tmp_path):
    conn = _make_db(tmp_path / "s.db")
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"v": calls["n"]}

    assert snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder) == {"v": 1}
    assert snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder) == {"v": 1}
    assert calls["n"] == 1

    conn.execute(
        "UPDATE market_extra_cache SET payload_json=? WHERE symbol='SZ300001'",
        (json.dumps({"price": 11.0}),),
    )
    conn.commit()
    assert snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder) == {"v": 2}
    assert calls["n"] == 2


def test_load_snapshot_invalidates_on_other_connection_write(tmp_path):
    path = tmp_path / "s.db"
    conn = _make_db(path)
    other = sqlite3.connect(path)
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"v": calls["n"]}

    snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder)
    other.execute(
        "UPDATE market_extra_cache SET payload_json=?, updated=? WHERE symbol='SZ300001'",
        (json.dumps({"price": 11.0}), "2026-12-23T10:01:00+08:00"),
    )
    other.commit()
    assert snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder) == {"v": 2}
    assert calls["n"] == 2


def test_unrelated_other_connection_commit_does_not_rebuild(tmp_path):
    path = tmp_path / "s.db"
    conn = _make_db(path)
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE other(x INTEGER)")
    other.commit()
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"v": calls["n"]}

    snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder)
    other.execute("INSERT INTO other VALUES(1)")
    other.commit()
    assert snapshot_cache.load_snapshot(conn, "fund_flow", "2026-12-23", builder) == {"v": 1}
    assert calls["n"] == 1


def test_snapshot_copy_false_shares_payload_and_copy_true_isolates(tmp_path):
    conn = _make_db(tmp_path / "s.db")
    copied = get_market_extra_snapshot(conn, "fund_flow", "2026-12-23")
    assert copied["SZ300001"]["price"] == 10.0
    copied["SZ300001"]["price"] = 99.0
    assert get_market_extra_snapshot(conn, "fund_flow", "2026-12-23", copy=False)["SZ300001"]["price"] == 10.0

    shared1 = get_market_extra_snapshot(conn, "fund_flow", "2026-12-23", copy=False)
    shared2 = get_market_extra_snapshot(conn, "fund_flow", "2026-12-23", copy=False)
    assert shared1["SZ300001"] is shared2["SZ300001"]

    with_updated = get_market_extra_snapshot_with_updated(conn, "fund_flow", "2026-12-23")
    assert with_updated["SZ300001"][0] is shared1["SZ300001"]
    assert with_updated["SZ300001"][1] == "2026-12-23T10:00:00+08:00"


def test_snapshot_supports_mini_schema_without_updated(tmp_path):
    conn = sqlite3.connect(tmp_path / "mini.db")
    conn.execute("CREATE TABLE market_extra_cache(symbol TEXT, date TEXT, data_type TEXT, payload_json TEXT)")
    conn.execute(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?)",
        ("SZ300001", "2026-12-23", "fund_flow", json.dumps({"price": 10.0})),
    )
    conn.commit()
    assert get_market_extra_snapshot(conn, "fund_flow", "2026-12-23") == {"SZ300001": {"price": 10.0}}
    entries = get_market_extra_snapshot_with_updated(conn, "fund_flow", "2026-12-23")
    assert entries == {"SZ300001": ({"price": 10.0}, None)}


def test_snapshot_skips_unparsable_or_non_dict_payloads(tmp_path):
    conn = sqlite3.connect(tmp_path / "bad.db")
    conn.execute(
        "CREATE TABLE market_extra_cache(symbol TEXT, date TEXT, data_type TEXT, payload_json TEXT, updated TEXT)"
    )
    conn.executemany(
        "INSERT INTO market_extra_cache VALUES(?,?,?,?,?)",
        [
            ("SZ300001", "2026-12-23", "fund_flow", "{bad", "2026-12-23T10:00:00+08:00"),
            ("SZ300002", "2026-12-23", "fund_flow", "[1,2]", "2026-12-23T10:00:00+08:00"),
            ("SZ300003", "2026-12-23", "fund_flow", json.dumps({"price": 3.0}), "2026-12-23T10:00:00+08:00"),
        ],
    )
    conn.commit()
    assert get_market_extra_snapshot(conn, "fund_flow", "2026-12-23") == {"SZ300003": {"price": 3.0}}
