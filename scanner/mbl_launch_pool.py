"""主板「启动画像池」候选源（观察区唯一候选池，2026-12-24 起）。

口径：本地 `daily_kline` 全主板非 ST 票，T-1 收盘满足 `mbl_rules.launch_profile`：
  前 20 日涨幅 > 0 ∧ 收盘 > MA20 ∧ 形态 ∈ {A 间隔式, B 涨停后回调, E 假破位反包}。
证据见 `config_mainboard_launch.py` 头注（旧洗盘判据只命中 2/84 翻倍事件，
画像门槛覆盖 44/84，翻倍率 5.33% vs 基准 4.30%）。

数据契约与旧 `mbl_wash_pool` 一致：严格 T-1（`expected_settle_date(end)`）、
停牌/缺数票剔除、数据未到 T-1 返回 None、合法空池返回 `{}`、缓存键 =
（日期, 库中主板最新 bar 日期）。

依赖方向：复用 `mbl_wash_pool` 的 T-1/名称/SQL 辅助（其洗盘判据已停用于生产），
只依赖 `mbl_rules` 与 `get_cached_klines`。
"""

from __future__ import annotations

import logging
import threading
from datetime import date
from typing import Any, Callable

from scanner import mbl_wash_pool as _wash
from scanner.config import MBL_ACTIVE_PER_LIST, now_beijing
from scanner.db.queries import get_cached_klines
from scanner.mbl_rules import MAINBOARD_PREFIXES, launch_profile
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)


def _usable_sql() -> str:
    return _wash._usable_bar_sql("daily_kline")


_pool_lock = threading.Lock()
_pool_cache: dict[str, Any] = {"date": "", "version": "", "items": None}


def _prescreen_symbols(conn: Any, expected_t1: str) -> list[str] | None:
    """画像门槛的 SQL 必要条件（窗口函数算 MA20 与 20 日前收盘，超集）。"""
    sql = (
        "WITH base AS ("  # noqa: S608 - 常量谓词 + 占位符参数，_usable_sql 内部为固定常量
        " SELECT symbol, date, close,"
        "  AVG(close) OVER (PARTITION BY symbol ORDER BY date"
        "   ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,"
        "  LAG(close, 20) OVER (PARTITION BY symbol ORDER BY date) AS close20"
        " FROM daily_kline"
        " WHERE date <= ? AND substr(symbol, 3, 3) IN (?,?,?,?,?,?,?,?)"
        f"  AND {_usable_sql()}"
        ")"
        " SELECT symbol FROM base"
        " WHERE date = ? AND ma20 IS NOT NULL AND ma20 > 0 AND close > ma20"
        "  AND close20 IS NOT NULL AND close > close20"
    )
    try:
        rows = conn.execute(sql, (expected_t1, *MAINBOARD_PREFIXES, expected_t1)).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("启动画像池预筛失败: %s: %s", type(e).__name__, e)
        return None
    return [str(r[0]) for r in rows]


def _screen(
    conn: Any,
    symbols: list[str],
    matcher: Callable[[str, str], bool],
    end: str | None = None,
) -> tuple[dict[str, dict[str, Any]] | None, bool]:
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    today = end_date.isoformat()
    expected_t1 = _wash.expected_settle_date(end_date)
    uniq = list(dict.fromkeys(symbols))
    if not uniq:
        return {}, False
    names = _wash._latest_names(conn, uniq)
    candidates = [s for s in uniq if matcher(s, str(names.get(s) or ""))]
    if not candidates:
        return {}, False
    try:
        bars_map = get_cached_klines(conn, candidates)
    except EXTERNAL_FAILURES as e:
        logger.warning("启动画像池 K 线读取失败: %s: %s", type(e).__name__, e)
        return None, False

    out: dict[str, dict[str, Any]] = {}
    have_t1 = False
    for sym in candidates:
        bars = sorted(
            (b for b in (bars_map.get(sym) or []) if str(b.get("date") or "") < today),
            key=lambda b: str(b.get("date") or ""),
        )
        if not bars:
            continue
        if str(bars[-1].get("date") or "") != expected_t1:
            continue
        have_t1 = True
        prof = launch_profile(bars)
        if prof is not None and prof.get("matched"):
            out[sym] = prof
    return out, have_t1


def _cap_by_activity(
    pool: dict[str, dict[str, Any]], per_list: int
) -> dict[str, dict[str, Any]]:
    """活跃截断：T-1 量比前 N ∪ 前20日涨幅前 N（并集 ≤ 2N；0 不截断）。"""
    if per_list <= 0 or len(pool) <= per_list:
        return pool
    by_vr = sorted(
        pool,
        key=lambda s: (pool[s].get("vr20") is None, -(pool[s].get("vr20") or 0.0), s),
    )[:per_list]
    by_ret = sorted(
        pool,
        key=lambda s: (-(pool[s].get("ret20") or 0.0), s),
    )[:per_list]
    kept = set(by_vr) | set(by_ret)
    return {sym: prof for sym, prof in pool.items() if sym in kept}


def build_launch_pool(
    conn: Any,
    is_mainboard_fn: Callable[[str, str], bool] | None = None,
    end: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """从本地 `daily_kline` 构建启动画像池；None=数据未到 T-1，{}=合法空池。"""
    matcher = is_mainboard_fn or _wash._default_mainboard_filter()
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    expected_t1 = _wash.expected_settle_date(end_date)
    if not _wash._has_mainboard_bar(conn, expected_t1):
        logger.warning(
            "启动画像池数据未到 T-1（预期 %s，库最新主板日 %s）",
            expected_t1,
            _wash._latest_mainboard_date(conn),
        )
        return None
    symbols = _prescreen_symbols(conn, expected_t1)
    if symbols is None:
        return None
    if not symbols:
        return {}
    pool, _ = _screen(conn, symbols, matcher, end=end)
    if pool is None:
        return None
    return _cap_by_activity(pool, MBL_ACTIVE_PER_LIST)


def launch_pool(conn: Any) -> dict[str, dict[str, Any]] | None:
    """当日启动画像池（进程内缓存，键 = 日期 + 主板最新 bar 日期）；None 不缓存。"""
    today = now_beijing().date().isoformat()
    version = _wash._latest_mainboard_date(conn)
    with _pool_lock:
        if _pool_cache["date"] == today and _pool_cache["version"] == version and _pool_cache["items"] is not None:
            return _pool_cache["items"]
    items = build_launch_pool(conn)
    with _pool_lock:
        if items is not None:
            _pool_cache.update({"date": today, "version": version, "items": items})
        else:
            _pool_cache.update({"date": "", "version": "", "items": None})
    return items


def symbol_profile(
    conn: Any,
    symbol: str,
    end: str | None = None,
    *,
    limit_pct: float | None = None,
) -> dict[str, Any] | None:
    """单票 T-1 启动画像（主力异动段标注用；数据未到 T-1 返回 None）。"""
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    today = end_date.isoformat()
    expected_t1 = _wash.expected_settle_date(end_date)
    try:
        bars_map = get_cached_klines(conn, [symbol])
    except EXTERNAL_FAILURES as e:
        logger.warning("启动画像单票读取失败 %s: %s", symbol, type(e).__name__, e)
        return None
    bars = sorted(
        (b for b in (bars_map.get(symbol) or []) if str(b.get("date") or "") < today),
        key=lambda b: str(b.get("date") or ""),
    )
    if not bars or str(bars[-1].get("date") or "") != expected_t1:
        return None
    return launch_profile(bars, limit_pct=limit_pct)


def reset_for_tests() -> None:
    with _pool_lock:
        _pool_cache.update({"date": "", "version": "", "items": None})


__all__ = [
    "_cap_by_activity",
    "build_launch_pool",
    "launch_pool",
    "reset_for_tests",
    "symbol_profile",
]
