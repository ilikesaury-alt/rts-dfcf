"""全市场快照（`market_extra_cache`）进程内共享缓存。

一轮扫描里 5~6 个消费方（crosssection / offboard / onboard / hot_watch /
mainboard / main_force）各自全表读当日 `fund_flow` 并逐行 `json.loads`
（实测 1774 行 = 47~70ms/次，合计约 300ms/轮）。本模块按「连接 + data_type + 日期」
缓存**已解析**的结果，命中只需读一次连接内版本号与 PRAGMA（约 0.05~0.3ms）。

失效单源：写这张表的路径不唯一（`save_market_extra_cache` / 测试直接 UPDATE /
离线工具），逐个写点手动清缓存漏一处就会把旧快照当新快照返回。故在连接上装
TEMP 触发器：凡对 `market_extra_cache` 的 INSERT/UPDATE/DELETE 都把连接内 epoch +1；
缓存条目记下构建时的 `(epoch, data_version, signature)`。data_version 变化只说明
**某个**连接提交了事务（生产主循环每轮用独立连接写 view_snapshot，任一连接写任意表
都会让 data_version 变），不能据此直接判目标表变了 ⇒ 复核一次覆盖索引签名
`(COUNT(*), MAX(updated), MAX(rowid))`（走 `idx_mec_type_date_updated`，约 0.3~1ms），
签名一致就只刷新缓存条目的 data_version 并继续命中。EPOCH 只在本连接写目标表时变，
直接失效。建 TEMP 对象失败（只读连接被禁 temp / 缺表等）时静默退回直读，
不改变任何业务语义。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import OrderedDict
from typing import Any, Callable

logger = logging.getLogger(__name__)

_STATE_TABLE = "_rts_mec_state"
_TRIGGERS = (("_rts_mec_ai", "INSERT"), ("_rts_mec_au", "UPDATE"), ("_rts_mec_ad", "DELETE"))
_MAX_ENTRIES = 32
_MAX_TRACKED = 512

_lock = threading.Lock()
_tracked: set[str] = set()
_cache: "OrderedDict[tuple[str, str, str], tuple[int, int, tuple[int, str, int], dict[str, Any]]]" = OrderedDict()


def _install_triggers(conn: sqlite3.Connection) -> None:
    for name, op in _TRIGGERS:
        conn.execute(
            f"CREATE TEMP TRIGGER IF NOT EXISTS {name} AFTER {op} ON market_extra_cache "  # noqa: S608 - 触发器名/表名为模块常量
            f"BEGIN UPDATE {_STATE_TABLE} SET epoch = epoch + 1; END"
        )


def _track_state(conn: sqlite3.Connection) -> tuple[str, int] | None:
    """取该连接的 `(token, epoch)`；首次调用时装 TEMP 状态表 + 三个触发器。

    失败返回 None（调用方退回直读）。
    """
    try:
        row = conn.execute(f"SELECT token, epoch FROM {_STATE_TABLE} LIMIT 1").fetchone()  # noqa: S608 - 常量表名
    except sqlite3.Error:
        row = None
    if row is None:
        try:
            conn.execute(
                f"CREATE TEMP TABLE IF NOT EXISTS {_STATE_TABLE} AS "  # noqa: S608 - 常量表名
                "SELECT lower(hex(randomblob(8))) AS token, 0 AS epoch"
            )
            row = conn.execute(f"SELECT token, epoch FROM {_STATE_TABLE} LIMIT 1").fetchone()  # noqa: S608 - 常量表名
        except sqlite3.Error:
            return None
    if row is None:
        return None
    token = str(row[0])
    with _lock:
        if token not in _tracked:
            try:
                _install_triggers(conn)
            except sqlite3.Error:
                return None
            if len(_tracked) >= _MAX_TRACKED:
                _tracked.clear()
            _tracked.add(token)
    return token, int(row[1])


def _data_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("PRAGMA data_version").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _signature(conn: sqlite3.Connection, data_type: str, day: str) -> tuple[int, str, int]:
    """目标表的覆盖索引签名；任一写路径（含其他连接）都会改变它。"""
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated), ''), COALESCE(MAX(rowid), 0) "
            "FROM market_extra_cache WHERE data_type = ? AND date = ?",
            (data_type, day),
        ).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(
            "SELECT COUNT(*), '', COALESCE(MAX(rowid), 0) FROM market_extra_cache WHERE data_type = ? AND date = ?",
            (data_type, day),
        ).fetchone()
    return (int(row[0] or 0), str(row[1] or ""), int(row[2] or 0))


def load_snapshot(
    conn: sqlite3.Connection,
    data_type: str,
    day: str,
    builder: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """命中缓存返回共享对象（调用方按自身契约决定是否拷贝），未命中调用 builder 并回填。

    builder 抛出的异常原样上抛（本函数不吞业务错误）。
    """
    state = _track_state(conn)
    if state is None:
        return builder()
    token, epoch = state
    dv = _data_version(conn)
    key = (token, data_type, day)
    with _lock:
        hit = _cache.get(key)
    if hit is not None and hit[0] == epoch:
        if hit[1] == dv:
            with _lock:
                _cache.move_to_end(key)
            return hit[3]
        sig = _signature(conn, data_type, day)
        if sig == hit[2]:
            with _lock:
                _cache[key] = (epoch, dv, sig, hit[3])
                _cache.move_to_end(key)
            return hit[3]
    sig_before = _signature(conn, data_type, day)
    entries = builder()
    sig_after = _signature(conn, data_type, day)
    if sig_after != sig_before:
        sig_before = sig_after
        entries = builder()
        sig_after = _signature(conn, data_type, day)
    with _lock:
        _cache[key] = (epoch, dv, sig_after, entries)
        _cache.move_to_end(key)
        while len(_cache) > _MAX_ENTRIES:
            _cache.popitem(last=False)
    return entries
