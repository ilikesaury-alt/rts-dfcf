"""单轮事务合并连接（scanner.db.batch_conn）行为测试。"""

from __future__ import annotations

import sqlite3

from scanner.db.batch_conn import BatchConnection, begin_round_batch, end_round_batch, round_batch


def _conn(path):
    conn = sqlite3.connect(path, factory=BatchConnection)
    conn.execute("CREATE TABLE t(a INTEGER PRIMARY KEY)")
    conn.commit()
    return conn


def test_normal_commit_unchanged_without_batch(tmp_path):
    path = tmp_path / "b.db"
    conn = _conn(path)
    conn.execute("INSERT INTO t VALUES(1)")
    conn.commit()
    other = sqlite3.connect(path)
    assert other.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_batch_defers_commit_and_flushes_once(tmp_path):
    path = tmp_path / "b.db"
    conn = _conn(path)
    other = sqlite3.connect(path)
    begin_round_batch(conn)
    conn.execute("INSERT INTO t VALUES(1)")
    conn.commit()
    assert other.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    conn.execute("INSERT INTO t VALUES(2)")
    conn.commit()
    assert other.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    end_round_batch(conn, commit=True)
    assert other.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2


def test_rollback_keeps_previous_module_boundary(tmp_path):
    path = tmp_path / "b.db"
    conn = _conn(path)
    begin_round_batch(conn)
    conn.execute("INSERT INTO t VALUES(1)")
    conn.commit()
    conn.execute("INSERT INTO t VALUES(2)")
    conn.rollback()
    conn.execute("INSERT INTO t VALUES(3)")
    end_round_batch(conn, commit=True)
    assert conn.execute("SELECT a FROM t ORDER BY a").fetchall() == [(1,), (3,)]


def test_abort_batch_rolls_back_everything(tmp_path):
    path = tmp_path / "b.db"
    conn = _conn(path)
    begin_round_batch(conn)
    conn.execute("INSERT INTO t VALUES(1)")
    conn.commit()
    conn.execute("INSERT INTO t VALUES(2)")
    end_round_batch(conn, commit=False)
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


def test_round_batch_context_manager(tmp_path):
    path = tmp_path / "b.db"
    conn = _conn(path)
    with round_batch(conn):
        conn.execute("INSERT INTO t VALUES(1)")
        conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    try:
        with round_batch(conn):
            conn.execute("INSERT INTO t VALUES(2)")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
