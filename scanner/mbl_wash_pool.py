"""主板「洗盘池」候选源（观察区四源之一，2026-12-16 起与飙升榜/涨停池/横截面并列）
—— 判据① + 形态准入。

口径：本地 `daily_kline` 全主板票中，最近两个已收盘交易日满足
  T-2 涨幅 ≤ MBL_WASH_T2_MAX_PCT(-7%)、T-1 ∈ (MBL_WASH_T1_MIN_PCT(-8%), MBL_WASH_T1_MAX_PCT(+5%)]、
  形态 ∈ MBL_WASH_FORMS (B/C)
的票 = 当日观察集。盘前可得、盘中零网络、与 `mbl_rules.setup_evidence` 同一实现。

数据契约（陈旧闸 = 严格 T-1）：
  · 只取 `date < end` 的 bar（end 缺省为今天 ⇒ 盘中最新历史 bar 必是上一交易日）；
  · T-1 必须严格等于上一交易日 `expected_settle_date(end)` —— 停牌/缺数票剔除；
  · 若全库没有任何主板票拥有 T-1 bar（补数未跑/滞后）⇒ 返回 None（调用方出 stale 告警），
    合法的空池返回 `{}`。二者不可混同。

规模：全库主板 ~4500 只，全量读 60 日 K 线实测 ~20s（阻塞主循环首轮）。故
`build_wash_pool` 先用 SQL 预筛判据① 的必要条件（超集，只缩候选不改结果），
再由 `_screen` 用 `mbl_rules.setup_evidence` 复核（形态/ST/停牌/脏 bar 全在那边判）。

数据前提：全主板日线由 `scripts/mbl_backfill_pool.py --all` 补齐（盘后 after_hours
自动跑、次日盘前可重试）；主板最新 bar 日期 —— `wash_pool()` 的缓存版本键。
名称取 `market_extra_cache` 最近一次快照（`appearances` 兜底），交给 `is_mainboard`
过滤 ST/退市；名称缺失时按普通主板票放行（fail-open）。

依赖方向：只 import `mbl_rules` 与 `mbl_universe.recent_trade_days`（后者不反向依赖本模块）。
"""

from __future__ import annotations

import logging
import threading
from datetime import date, timedelta
from typing import Any, Callable, Mapping

from scanner import mbl_rules
from scanner.config import now_beijing
from scanner.db.queries import get_cached_klines, get_symbol_names
from scanner.mbl_rules import MAINBOARD_PREFIXES, is_mainboard, setup_evidence
from scanner.mbl_universe import recent_trade_days
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)


def _usable_bar_sql(alias: str) -> str:
    """`make_kline_bar` 的可用 bar 判据在 SQL 侧的镜像（供预筛剔除停牌/脏行）。"""
    p = f"{alias}." if alias else ""
    return f"{p}date <> '' AND {p}close > 0 AND COALESCE({p}high, 1) != 0 AND COALESCE({p}low, 1) != 0"


_pool_lock = threading.Lock()
#: 当日洗盘池缓存：`(date, version)` 命中即复用；`version` = 库中主板最新 bar 日期。
_pool_cache: dict[str, Any] = {"date": "", "version": "", "items": None}


def expected_settle_date(end: date) -> str:
    """`end` 之前最近一个交易日（预期 T-1）；回翻越界返回 ''。"""
    days = recent_trade_days(1, end=end - timedelta(days=1))
    return days[0] if days else ""


def _default_mainboard_filter() -> Callable[[str, str], bool]:
    return is_mainboard


def _latest_mainboard_date(conn: Any) -> str:
    """库中主板最新 bar 日期（缓存版本键；无数据/读失败返回 ''）。"""
    # `daily_kline.symbol` 恒带交易所前缀（如 `SZ000001`）⇒ substr(symbol,3,3) 即代码前三位。
    sql = "SELECT MAX(date) FROM daily_kline WHERE substr(symbol, 3, 3) IN (?,?,?,?,?,?,?,?)"
    try:
        row = conn.execute(sql, MAINBOARD_PREFIXES).fetchone()
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池读库版本失败: %s: %s", type(e).__name__, e)
        return ""
    return str(row[0] or "") if row else ""


def _has_mainboard_bar(conn: Any, day: str) -> bool:
    """主板域在 `day` 是否有可用 bar（数据就绪判定；`day=''` 恒 False）。"""
    if not day:
        return False
    sql = (
        "SELECT 1 FROM daily_kline WHERE date=? AND substr(symbol, 3, 3) IN (?,?,?,?,?,?,?,?) "  # noqa: S608 - 常量谓词，阈值走参数
        f"AND {_usable_bar_sql('')} LIMIT 1"
    )
    try:
        return conn.execute(sql, (day, *MAINBOARD_PREFIXES)).fetchone() is not None
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池读库就绪失败: %s: %s", type(e).__name__, e)
        return False


def _prescreen_symbols(conn: Any, expected_t1: str) -> list[str] | None:
    """判据① 必要条件的 SQL 预筛（通过 `setup_evidence` 的票必然落在本集合内）。

    条件：T-1 有可用 bar 且涨幅 ∈ (T1_MIN, T1_MAX]，且 T-1 之前**最近一根**可用 bar
    涨幅 ≤ T2_MAX。形态/停牌/ST/脏 bar 的最终判定仍归 `_screen` ⇒ 预筛只缩规模不改口径。
    """
    sql = (
        "SELECT t1.symbol FROM daily_kline t1 "  # noqa: S608 - 常量谓词，阈值走参数
        "WHERE t1.date = ? AND substr(t1.symbol, 3, 3) IN (?,?,?,?,?,?,?,?) "
        f"AND {_usable_bar_sql('t1')} "
        "AND t1.percent > ? AND t1.percent <= ? "
        "AND (SELECT t2.percent FROM daily_kline t2 "
        "     WHERE t2.symbol = t1.symbol AND t2.date < t1.date "
        f"     AND {_usable_bar_sql('t2')} ORDER BY t2.date DESC LIMIT 1) <= ?"
    )
    params = (
        expected_t1,
        *MAINBOARD_PREFIXES,
        mbl_rules.MBL_WASH_T1_MIN_PCT,
        mbl_rules.MBL_WASH_T1_MAX_PCT,
        mbl_rules.MBL_WASH_T2_MAX_PCT,
    )
    try:
        rows = conn.execute(sql, params).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("洗盘池预筛失败: %s: %s", type(e).__name__, e)
        return None
    return [str(r[0]) for r in rows]


def _latest_names(conn: Any, symbols: list[str]) -> dict[str, str]:
    """symbol → 最新快照名称（market_extra_cache 每票最新一行，appearances 兜底）。

    名称只用于 ST/退市过滤；查不到名称时 `is_mainboard` 按普通主板票放行。
    只取每票最新一行（而非全历史）：json_extract 只跑一行，实测 35 票 1.04s → 0.07s。
    """
    out: dict[str, str] = {}
    uniq = list(dict.fromkeys(symbols))
    for i in range(0, len(uniq), 400):
        chunk = uniq[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        try:
            rows = conn.execute(
                "SELECT symbol, json_extract(payload_json, '$.name') FROM ("  # noqa: S608 - 占位符由 ",".join("?" for _ in chunk) 生成
                " SELECT symbol, payload_json,"
                "  ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) AS rn"
                " FROM market_extra_cache WHERE data_type='fund_flow'"
                f"  AND symbol IN ({placeholders})"
                ") WHERE rn = 1",
                tuple(chunk),
            ).fetchall()
        except EXTERNAL_FAILURES as e:
            logger.warning("洗盘池读名称失败: %s: %s", type(e).__name__, e)
            continue
        for sym, name in rows:
            if name:
                out[str(sym)] = str(name)
    for sym, name in get_symbol_names(conn, uniq).items():
        out.setdefault(sym, name)
    return out


def _screen(
    conn: Any,
    items: Mapping[str, str],
    matcher: Callable[[str, str], bool],
    end: str | None = None,
) -> tuple[dict[str, dict[str, Any]] | None, bool]:
    """候选集过同一套判据：主板域 + ST/退市 + 洗盘判据 + 形态 B/C。

    返回 `(证据集, 是否有票满足严格 T-1)`；取数失败返回 `(None, False)`。
    `items` 的 value 是候选自带名称，空串时回退 `market_extra_cache` 最近名称。
    """
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    today = end_date.isoformat()
    expected_t1 = expected_settle_date(end_date)
    symbols = list(dict.fromkeys(items))
    if not symbols:
        return {}, False
    missing_names = [s for s in symbols if not str(items.get(s) or "")]
    names = _latest_names(conn, missing_names) if missing_names else {}
    candidates = [s for s in symbols if matcher(s, str(items.get(s) or names.get(s) or ""))]
    if not candidates:
        return {}, False
    try:
        bars_map = get_cached_klines(conn, candidates)
    except EXTERNAL_FAILURES as e:
        logger.warning("候选 K 线读取失败: %s: %s", type(e).__name__, e)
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
            continue  # 停牌/缺数：最近 bar 非 T-1，不当今日候选
        have_t1 = True
        ev = setup_evidence(bars)
        if ev is not None:
            out[sym] = ev
    return out, have_t1


def screen_candidates(conn: Any, items: Mapping[str, str], end: str | None = None) -> dict[str, dict[str, Any]]:
    """任意候选集（symbol → 名称）过同一套判据，返回通过者的证据集。

    供飙升榜 / 涨停池 / 横截面等并行源使用；数据不足按空集处理（fail-open）。
    `end` 由调用方传入当日，避免多源各自读时钟产生日期漂移。
    """
    out, _ = _screen(conn, items, _default_mainboard_filter(), end=end)
    return out or {}


def build_wash_pool(
    conn: Any,
    is_mainboard_fn: Callable[[str, str], bool] | None = None,
    end: str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """从本地 `daily_kline` 构建洗盘池（SQL 预筛 → `_screen` 复核）。

    返回 `{symbol: {wash_date, wash_pct, settle_date, settle_pct, form, form_note}}`。
    `None` = 本地库缺上一交易日数据（补数未跑/滞后）；`{}` = 合法空池。
    """
    matcher = is_mainboard_fn or _default_mainboard_filter()
    end_date = date.fromisoformat(end) if end else now_beijing().date()
    expected_t1 = expected_settle_date(end_date)
    if not _has_mainboard_bar(conn, expected_t1):
        logger.warning(
            "洗盘池数据未到 T-1（预期 %s，库最新主板日 %s）",
            expected_t1,
            _latest_mainboard_date(conn),
        )
        return None
    symbols = _prescreen_symbols(conn, expected_t1)
    if symbols is None:
        return None
    if not symbols:
        return {}
    pool, _ = _screen(conn, dict.fromkeys(symbols, ""), matcher, end=end)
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


__all__ = [
    "build_wash_pool",
    "expected_settle_date",
    "reset_for_tests",
    "screen_candidates",
    "wash_pool",
]
