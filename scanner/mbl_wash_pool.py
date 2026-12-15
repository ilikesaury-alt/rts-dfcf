"""主板「洗盘池」候选源（唯一生产候选口径，2026-12-15 定稿）—— 判据① + 形态准入。

口径：本地 `daily_kline` 全主板票中，最近两个已收盘交易日满足
  T-2 涨幅 ≤ MBL_WASH_T2_MAX_PCT(-7%)、T-1 ∈ (MBL_WASH_T1_MIN_PCT(-8%), MBL_WASH_T1_MAX_PCT(+5%)]、
  形态 ∈ MBL_WASH_FORMS (B/C)
的票 = 当日观察集。盘前可得、盘中零网络、与 `mbl_rules.setup_evidence` 同一实现。

数据契约（陈旧闸 = 严格 T-1）：
  · 只取 `date < end` 的 bar（end 缺省为今天 ⇒ 盘中最新历史 bar 必是上一交易日）；
  · T-1 必须严格等于上一交易日 `expected_settle_date(end)` —— 停牌/缺数票剔除；
  · 若全库没有任何主板票拥有 T-1 bar（补数未跑/滞后）⇒ 返回 None（调用方出 stale 告警），
    合法的空池返回 `{}`。二者不可混同。

数据前提：全主板日线由 `scripts/mbl_backfill_pool.py --all` 补齐（盘后 after_hours
自动跑、次日盘前可重试）；主板最新 bar 日期 —— `wash_pool()` 的缓存版本键。

依赖方向：只 import `mbl_rules` 与 `mbl_universe.recent_trade_days`（后者不反向依赖本模块）。
"""

from __future__ import annotations

import logging
import threading
from datetime import date, timedelta
from typing import Any, Callable

from scanner.config import now_beijing
from scanner.db.queries import get_cached_klines
from scanner.mbl_rules import is_mainboard, setup_evidence
from scanner.mbl_universe import recent_trade_days
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_MAINBOARD_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")

_pool_lock = threading.Lock()
#: 当日洗盘池缓存：`(date, version)` 命中即复用；`version` = 库中主板最新 bar 日期。
_pool_cache: dict[str, Any] = {"date": "", "version": "", "items": None}


def expected_settle_date(end: date) -> str:
    """`end` 之前最近一个交易日（预期 T-1）。"""
    return recent_trade_days(1, end=end - timedelta(days=1))[0]


def _default_mainboard_filter() -> Callable[[str], bool]:
    return is_mainboard


def _latest_mainboard_date(conn: Any) -> str:
    """库中主板最新 bar 日期（缓存版本键；无数据/读失败返回 ''）。"""
    sql = "SELECT MAX(date) FROM daily_kline WHERE substr(symbol, 3, 3) IN (?,?,?,?,?,?,?,?)"
    try:
        row = conn.execute(sql, _MAINBOARD_PREFIXES).fetchone()
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池读库版本失败: %s: %s", type(e).__name__, e)
        return ""
    return str(row[0] or "") if row else ""


def build_wash_pool(
    conn: Any,
    is_mainboard_fn: Callable[[str], bool] | None = None,
    end: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """从本地 `daily_kline` 构建洗盘池。

    返回 `{symbol: {wash_date, wash_pct, settle_date, settle_pct, form, form_note}}`。
    `None` = 本地库缺上一交易日数据（补数未跑/滞后）；`{}` = 合法空池。
    """
    matcher = is_mainboard_fn or _default_mainboard_filter()
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    today = end_date.isoformat()
    expected_t1 = expected_settle_date(end_date)

    try:
        symbols = [
            str(r[0]) for r in conn.execute("SELECT DISTINCT symbol FROM daily_kline").fetchall() if matcher(str(r[0]))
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
    have_t1 = False
    for sym in symbols:
        bars = sorted(
            (b for b in (bars_map.get(sym) or []) if str(b.get("date") or "") < today),
            key=lambda b: str(b.get("date") or ""),
        )
        if not bars:
            continue
        if str(bars[-1].get("date") or "") == expected_t1:
            have_t1 = True
        else:
            continue  # 停牌/缺数：最近 bar 非 T-1，不当今日候选
        ev = setup_evidence(bars)
        if ev is None:
            continue
        pool[sym] = {
            "wash_date": ev["wash_date"],
            "wash_pct": ev["wash_pct"],
            "settle_date": ev["settle_date"],
            "settle_pct": ev["settle_pct"],
            "form": ev["form"],
            "form_note": ev["form_note"],
        }
    if not have_t1:
        logger.warning("洗盘池数据未到 T-1（预期 %s，库最新主板日 %s）", expected_t1, _latest_mainboard_date(conn))
        return None
    return pool


def wash_pool(conn: Any) -> dict[str, dict[str, Any]] | None:
    """当日洗盘池（进程内缓存，键 = (日期, 库中主板最新 bar 日期)）。

    盘中补数推进了主板最新日期 ⇒ 版本键变化 ⇒ 自动重建，不把半天前的半套结果
    冻结一整天。`None` 不缓存（每轮重试直到数据就绪）。
    """
    today = now_beijing().date().isoformat()
    version = _latest_mainboard_date(conn)
    with _pool_lock:
        if _pool_cache["date"] == today and _pool_cache["version"] == version and _pool_cache["items"] is not None:
            return _pool_cache["items"]
    items = build_wash_pool(conn)
    with _pool_lock:
        if items is not None:
            _pool_cache.update({"date": today, "version": version, "items": items})
        else:
            _pool_cache.update({"date": "", "version": "", "items": None})
    return items


def reset_for_tests() -> None:
    with _pool_lock:
        _pool_cache.update({"date": "", "version": "", "items": None})


__all__ = ["build_wash_pool", "expected_settle_date", "reset_for_tests", "wash_pool"]
