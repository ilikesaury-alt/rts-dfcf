"""主板「涨停池」候选源（2026-12-14）—— 把主板连扳观察层的样本域从飙升榜换成涨停池。

为什么换（用户的原始抱怨：「主板连扳启动靠飙升榜抓获太滞后」）：

  · 飙升榜按**排名跃升**上榜；而判据①要的是「洗盘后企稳、今日**未拉升**」——
    那种票排名还没动，**不可能**上榜。等它出现在飙升榜，通常已经拉升 1~2 天。
    滞后不是调参能解决的，是样本域选错了。
  · 本模块的实证样本本来就取「首板池」（见 `config_mainboard_launch` 的洗盘判据注释），
    即口径一直是「涨停池」，只有生产样本走的是飙升榜 —— 长期错配。

新口径：近 `MBL_UNIVERSE_DAYS` 个交易日的**主板首板**票（`lianban <= MBL_UNIVERSE_MAX_LIANBAN`）。
语义 = 「近期有涨停基因、且尚未连板」，再叠判据①（这两天被洗 + 今日企稳）就是拉升前的
启动点。连板票不进池：它们已经启动了，本层找的是启动**之前**。

取数：`ths_api.fetch_limit_up_pool(date_ms=...)`（同花顺官方，支持历史日期，1 次/日 ≈ 1.8s）。
**后台预热**（daemon 线程 + 进程内缓存）而不是同步拉：
  · 盘中首轮白等 5×2s 与「延迟闸」相悖；60s 一轮的节拍也扛不住。
  · 未就绪时 `universe()` 返回 None，观察层退回飙升榜来源并**在块头标出来源域**——
    「池还没到」不能被读成「没有启动点」（与 K 线缺口同一条纪律）。

失败纪律：取数失败返回 None（下次再试，退避 `MBL_UNIVERSE_RETRY_SEC`）；空池（非交易日）
返回 `{}`（合法结果）—— 二者不可混同。

依赖方向：本模块不 import `mainboard_launch_watch`（否则循环导入）。股票过滤默认
惰性取 `_is_mainboard`（ST/退市/ETF/前缀都在那一处），调用方也可注入替身（测试用）。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from scanner.config import (
    MBL_ENABLED,
    MBL_UNIVERSE_DAYS,
    MBL_UNIVERSE_MAX_LIANBAN,
    MBL_UNIVERSE_RETRY_SEC,
    now_beijing,
)
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_pool_lock = threading.Lock()
#: 当日池缓存：`date` 命中即就绪；`items` 为 None 表示「取过但失败」（不当作就绪）。
_pool_cache: dict[str, Any] = {"date": "", "items": None, "stamp": 0.0}
_warmup_thread: threading.Thread | None = None


def _symbol_of(code: str) -> str:
    """6 位代码 → 带交易所前缀的 symbol（沪市 6 开头，其余深市）。"""
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        return c
    return ("SH" if c[0] == "6" else "SZ") + c


def recent_trade_days(days: int, end: date | None = None) -> list[str]:
    """最近 `days` 个交易日（含 `end`，新→旧）—— 周末/节假日由 `is_trading_day` 单源判定。"""
    from scanner.trading_session import is_trading_day

    d = end or now_beijing().date()
    out: list[str] = []
    guard = 0
    limit = days * 4 + 20  # 长假兜底：最多回翻这么多自然日
    while len(out) < days and guard < limit:
        if is_trading_day(d):
            out.append(d.isoformat())
        d -= timedelta(days=1)
        guard += 1
    return out


def _default_mainboard_filter() -> Callable[..., bool]:
    """默认主板过滤（ST/退市/ETF/前缀都在 `_is_mainboard` 一处）。

    惰性导入：`mainboard_launch_watch` 顶层 import 本模块，反向 import 会成环。
    """
    from scanner.mainboard_launch_watch import _is_mainboard

    return _is_mainboard


def build_universe(
    days: int | None = None,
    is_mainboard: Callable[..., bool] | None = None,
    end: date | None = None,
) -> dict[str, dict[str, Any]] | None:
    """近 N 交易日主板首板票池：`{symbol: {zt_date, lianban, zt_stat, fengban_amt, industry}}`。

    同一票多日涨停 ⇒ 取**最近**一日（池语义是「最近一次涨停基因」）。
    返回 None = 全失败（下次再试）；`{}` = 合法空池。
    """
    from scanner import ths_api

    if not ths_api.get_api_key():
        return None
    matcher: Callable[..., bool] = is_mainboard or _default_mainboard_filter()
    days = MBL_UNIVERSE_DAYS if days is None else days

    pool: dict[str, dict[str, Any]] = {}
    any_ok = False
    for key in recent_trade_days(days, end=end):
        try:
            table = ths_api.fetch_limit_up_pool(date_ms=ths_api.date_str_to_ms(key), include_break=False)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板涨停池取数失败 %s: %s: %s", key, type(e).__name__, e)
            continue
        if table is None:
            continue
        any_ok = True
        for code, info in table.items():
            symbol = _symbol_of(code)
            if not symbol or not matcher(symbol):
                continue
            lianban = int(info.get("lianban") or 0)
            if lianban > MBL_UNIVERSE_MAX_LIANBAN:
                continue
            prev = pool.get(symbol)
            if prev is not None and str(prev["zt_date"]) >= key:
                continue  # 已有更近的涨停日
            pool[symbol] = {
                "symbol": symbol,
                "zt_date": key,
                "lianban": lianban,
                "zt_stat": str(info.get("zt_stat") or ""),
                "fengban_amt": float(info.get("fengban_amt") or 0.0),
                "industry": str(info.get("industry") or ""),
            }
    return pool if any_ok else None


def universe() -> dict[str, dict[str, Any]] | None:
    """当日池（进程内缓存）。None = 尚未就绪（预热中/取数失败）。"""
    with _pool_lock:
        if _pool_cache["date"] == now_beijing().date().isoformat():
            return _pool_cache["items"]
    return None


def _warmup() -> None:
    today_key = now_beijing().date().isoformat()
    t0 = time.time()
    try:
        items = build_universe()
    except EXTERNAL_FAILURES as e:  # 取数是增强，绝不冒泡到主循环
        logger.warning("主板涨停池预热失败: %s: %s", type(e).__name__, e)
        items = None
    with _pool_lock:
        _pool_cache["stamp"] = time.time()
        if items is not None and today_key == now_beijing().date().isoformat():
            _pool_cache["date"] = today_key
            _pool_cache["items"] = items
    if items is None:
        logger.warning("主板涨停池预热未取到数据，%.0fs 后重试", MBL_UNIVERSE_RETRY_SEC)
    else:
        logger.info("主板涨停池就绪：主板首板 %d 只（%.1fs）", len(items), time.time() - t0)


def request_warmup() -> None:
    """确保当日池在后台拉取（daemon）。已就绪 / 退避中 / 已有线程在跑时直接返回。"""
    if not MBL_ENABLED:
        return
    global _warmup_thread
    today_key = now_beijing().date().isoformat()
    with _pool_lock:
        if _pool_cache["date"] == today_key:
            return
        if time.time() - float(_pool_cache.get("stamp") or 0.0) < MBL_UNIVERSE_RETRY_SEC:
            return
        if _warmup_thread is not None and _warmup_thread.is_alive():
            return
        _pool_cache["stamp"] = time.time()  # 占位：避免并发多起线程
        _warmup_thread = threading.Thread(target=_warmup, name="mbl-universe", daemon=True)
        _warmup_thread.start()


def reset_for_tests() -> None:
    """清空缓存与线程引用（测试用；生产不需要）。"""
    global _warmup_thread
    with _pool_lock:
        _pool_cache.update({"date": "", "items": None, "stamp": 0.0})
        _warmup_thread = None


__all__ = [
    "build_universe",
    "universe",
    "request_warmup",
    "recent_trade_days",
    "reset_for_tests",
]
