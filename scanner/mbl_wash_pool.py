"""主板「洗盘池」候选源（2026-12-15）—— 让判据①能在涨停前命中。

为什么需要（与 `mbl_universe.py` 涨停池的关系）：
  判据①（洗盘后企稳）的实证样本里，命中日（T-1 企稳日）当日涨幅中位 -1.06%、
  97% < 5%、0% 涨停，涨停全部发生在**次日 T0**。它本就是「涨停前一日」的信号。
  但涨停池（`mbl_universe`）只收「已经涨停过」的票，判据①的目标票在拉升前
  从未涨停、进不了池 ⇒ 「待启动」档被结构性排除（2026-12-15 实测 0 只）。
  本模块直接从本地 `daily_kline` 筛「T-2≤MBL_WASH_T2_MAX_PCT 且
  T-1>MBL_WASH_T1_MIN_PCT」的主板票，作为盘中候选；盘中只查它们的实时快照，
  零新增网络请求、延迟闸可控。

数据链路：本地库需先由 `scripts/mbl_backfill_pool.py --all` 盘后/启动补数
（THS，全主板 ~3193 只，并发 ~9 分钟）。补数缺失时本模块返回 None，
观察层退回涨停池兜底（与 `mbl_universe` 同款 fail-open 纪律）。

依赖方向：本模块不 import `mainboard_launch_watch`（避免循环导入）；主板过滤
惰性取 `_is_mainboard`，与 `mbl_universe` 同款。判据①的窗口逻辑在本模块内
按 config 阈值实现（与 `detect_wash` 同源口径，改动须同步）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from scanner.config import (
    MBL_WASH_POOL_MAX_AGE,
    MBL_WASH_T1_MIN_PCT,
    MBL_WASH_T2_MAX_PCT,
    now_beijing,
)
from scanner.db.queries import get_cached_klines
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_pool_lock = threading.Lock()
#: 当日洗盘池缓存：`date` 命中即就绪；`items` 为 None 表示「算过但本地库不足」。
_pool_cache: dict[str, Any] = {"date": "", "items": None}


def _default_mainboard_filter() -> Callable[..., bool]:
    """默认主板过滤（ST/退市/ETF/前缀都在 `_is_mainboard` 一处）；惰性导入避免成环。"""
    from scanner.mainboard_launch_watch import _is_mainboard

    return _is_mainboard


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def build_wash_pool(
    conn: Any,
    is_mainboard: Callable[..., bool] | None = None,
    end: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """从本地 `daily_kline` 筛洗盘企稳的主板票。

    返回 `{symbol: {wash_date, wash_pct, settle_date, settle_pct}}`，None = 本地库
    当日无足够数据（补数未跑/全失败）⇒ 调用方退回涨停池；`{}` = 合法空池。

    T-1/T-2 取「date < end」的最近两根 bar（end 缺省为今天 ⇒ 无前视，盘中读
    到的最新历史 bar 必是上一交易日）。`MBL_WASH_POOL_MAX_AGE` 限制 T-1 距今的
    交易日数，防止补数滞后把陈旧信号当今日启动点。
    """
    from scanner.mbl_universe import recent_trade_days

    matcher = is_mainboard or _default_mainboard_filter()
    today = end or now_beijing().date().isoformat()
    # 期望的最近交易日序列（含今日）；T-1 距今超过 max_age 个交易日 ⇒ 陈旧，剔除。
    trade_days = recent_trade_days(MBL_WASH_POOL_MAX_AGE + 2)
    if today not in trade_days:
        trade_days = [today, *trade_days]
    earliest_settle = trade_days[min(MBL_WASH_POOL_MAX_AGE + 1, len(trade_days) - 1)]

    try:
        symbols = [
            r[0]
            for r in conn.execute("SELECT DISTINCT symbol FROM daily_kline").fetchall()
            if matcher(str(r[0]))
        ]
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池读库失败: %s: %s", type(e).__name__, e)
        return None
    if not symbols:
        return None
    try:
        bars_map = get_cached_klines(conn, symbols)
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池取 K 线失败: %s: %s", type(e).__name__, e)
        return None

    pool: dict[str, dict[str, Any]] = {}
    any_recent = False
    for sym in symbols:
        bars = [b for b in (bars_map.get(sym) or []) if str(b.get("date") or "") < today]
        if len(bars) < 2:
            continue
        settle, wash = bars[-1], bars[-2]
        settle_date = str(settle.get("date") or "")
        if settle_date < earliest_settle:
            continue  # T-1 太旧：补数没跟上，不把陈旧信号当今日候选
        any_recent = True
        t1 = _num(settle.get("percent"))
        t2 = _num(wash.get("percent"))
        if t1 is None or t2 is None:
            continue
        if t2 > MBL_WASH_T2_MAX_PCT or t1 <= MBL_WASH_T1_MIN_PCT:
            continue
        pool[sym] = {
            "wash_date": str(wash.get("date") or ""),
            "wash_pct": t2,
            "settle_date": settle_date,
            "settle_pct": t1,
        }
    return pool if any_recent else None


def wash_pool(conn: Any) -> dict[str, dict[str, Any]] | None:
    """当日洗盘池（进程内按日缓存，盘中零重复算）。None = 未就绪/本地库不足。"""
    today = now_beijing().date().isoformat()
    with _pool_lock:
        if _pool_cache["date"] == today:
            return _pool_cache["items"]
    items = build_wash_pool(conn)
    with _pool_lock:
        if items is not None:
            _pool_cache.update({"date": today, "items": items})
    return items


def reset_for_tests() -> None:
    with _pool_lock:
        _pool_cache.update({"date": "", "items": None})


__all__ = ["build_wash_pool", "wash_pool", "reset_for_tests"]
