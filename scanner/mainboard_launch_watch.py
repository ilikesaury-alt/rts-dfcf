"""主板连扳「启动点」观察区（2026-12-04）。

解决的具体问题：常山北明式主板强票在真正连扳前有一段可识别结构——强启动日、
高位分歧换手、假破位不破强日收盘、当日反包站回。本区只从**飙升榜里的主板票**
取样本，抓反包启动日；不扩全市场资金流取数域，不写库，不进飞书，不读次日标签。

数据源：
  · 样本：主循环已抓取的 `fetch_biaosheng()` board_items；
  · 当日快照：`market_extra_cache.fund_flow`（既有 f62 单源，零新增请求）；
  · 日线：`adapter.fetch_kline(symbol, MBL_KLINE_DAYS)`，按 symbol+交易日缓存，
    只用 `date < today` 的历史 bar ⇒ 无前视、不随盘中重复取数。

本模块只维护进程内状态，和 `crosssection` 同款：
  `observe()` 写入，`format_terminal_block()` / `snapshot_payload()` 读取。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping

from scanner.config import (
    MBL_CURRENT_MIN_MAIN_NET,
    MBL_CURRENT_MIN_PCT,
    MBL_ENABLED,
    MBL_HOLD_RATIO,
    MBL_KLINE_DAYS,
    MBL_SHAKEOUT_MAX_PCT,
    MBL_STRONG_MIN_PCT,
    MBL_TOP_N,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_MAINBOARD_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")

_state: dict[str, Any] = {
    "date": "",
    "time": "",
    "rows": [],
    "checked": 0,
}

_kline_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def _bar_get(bar: Any, key: str) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(key)
    return getattr(bar, key, None)


def _is_mainboard(symbol: str, name: str = "") -> bool:
    code = symbol[-6:] if len(symbol) >= 6 else symbol
    if not code.startswith(_MAINBOARD_PREFIXES):
        return False
    return "ST" not in name.upper()


def _kline_bars(adapter: Any, symbol: str, today: str) -> list[dict[str, Any]]:
    key = (symbol, today)
    bars = _kline_cache.get(key)
    if bars is None:
        raw = adapter.fetch_kline(symbol, MBL_KLINE_DAYS + 4) or []
        bars = [
            {
                "date": str(_bar_get(b, "date") or ""),
                "open": _num(_bar_get(b, "open")),
                "high": _num(_bar_get(b, "high")),
                "low": _num(_bar_get(b, "low")),
                "close": _num(_bar_get(b, "close")),
                "percent": _num(_bar_get(b, "percent")),
                "volume": _num(_bar_get(b, "volume")),
            }
            for b in raw
            if str(_bar_get(b, "date") or "") < today
        ]
        bars.sort(key=lambda b: b["date"])
        _kline_cache[key] = bars
    return bars


def detect_start(bars: list[dict[str, Any]], quote: Mapping[str, Any]) -> dict[str, Any] | None:
    """反包启动判定；只用历史日线 + 当日盘中快照，不读未来数据。"""
    hist = bars[-MBL_KLINE_DAYS:]
    if len(hist) < 4:
        return None
    # 已经在连扳中（昨收仍是涨停）不算启动点。
    last_pct = hist[-1]["percent"]
    if last_pct is not None and last_pct >= MBL_STRONG_MIN_PCT:
        return None

    strong = None
    for i in range(len(hist) - 3, -1, -1):
        pct = hist[i]["percent"]
        close = hist[i]["close"]
        if pct is not None and close and pct >= MBL_STRONG_MIN_PCT:
            strong = hist[i]
            break
    if not strong or not strong["close"]:
        return None
    s_close = strong["close"]

    shake = None
    for b in hist[hist.index(strong) + 1 :]:
        pct, low, close = b["percent"], b["low"], b["close"]
        if (
            pct is not None
            and pct <= MBL_SHAKEOUT_MAX_PCT
            and low is not None
            and close is not None
            and low <= s_close * 1.03
            and close >= s_close * MBL_HOLD_RATIO
        ):
            shake = b
            break
    if shake is None:
        return None

    cur_pct = _num(quote.get("percent"))
    cur_price = _num(quote.get("price") or quote.get("current"))
    main_net = _num(quote.get("main_net"))
    if (
        cur_pct is None
        or cur_pct < MBL_CURRENT_MIN_PCT
        or cur_price is None
        or cur_price <= s_close
        or main_net is None
        or main_net <= MBL_CURRENT_MIN_MAIN_NET
    ):
        return None

    return {
        "strong_date": strong["date"],
        "strong_close": s_close,
        "shake_date": shake["date"],
        "shake_close": shake["close"],
        "gap_rounds": len(hist) - hist.index(strong) - 1,
    }


def _fmt_money(v: float | None) -> str:
    if v is None:
        return "资金—"
    sign = "+" if v > 0 else "-"
    mag = abs(v)
    return f"主力{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"主力{sign}{mag / 1e4:.0f}万"


def _row_from(board: Mapping[str, Any], quote: Mapping[str, Any], evidence: Mapping[str, Any]) -> dict[str, Any]:
    symbol = str(board.get("symbol") or "")
    name = str(board.get("name") or quote.get("name") or symbol)
    price = _num(quote.get("price") or quote.get("current"))
    pct = _num(quote.get("percent"))
    main_net = _num(quote.get("main_net"))
    profile = (
        f"反包启动·强日{evidence['strong_date']} {evidence['strong_close']:.2f}·"
        f"回踩{evidence['shake_date']} {evidence['shake_close']:.2f}·{_fmt_money(main_net)}"
    )
    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "percent": pct,
        "persist": int(evidence["gap_rounds"] or 0),
        "profile": profile,
        "section": "反包启动",
        "main_net": main_net,
        "rank_change": _num(board.get("rank_change")) or 0.0,
    }


def observe(conn: Any, adapter: Any, board_items: list[dict] | None) -> None:
    """从本轮飙升榜主板票里筛反包启动点；外部取数失败按空处理。"""
    if not MBL_ENABLED or not board_items or not is_trading_time():
        return
    now: datetime = now_beijing()
    today = now.date().isoformat()
    if _state["date"] != today:
        _state.update({"date": today, "time": "", "rows": [], "checked": 0})
        _kline_cache.clear()

    candidates = [
        b for b in board_items
        if _is_mainboard(str(b.get("symbol") or ""), str(b.get("name") or ""))
    ]
    if not candidates:
        # 本轮没有主板榜票：清空命中并归零检查数（否则会沿用上一轮的 checked，
        # 让「本轮没取到样本」在终端长得像「检查了 N 只」）。
        _state.update({"rows": [], "checked": 0, "time": now.strftime("%H:%M:%S")})
        return

    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    rows: list[dict[str, Any]] = []
    checked = 0
    for b in candidates:
        symbol = str(b.get("symbol") or "")
        quote = dict(quotes.get(symbol) or {})
        quote.setdefault("name", b.get("name"))
        quote.setdefault("current", b.get("current"))
        if quote.get("percent") is None:
            quote["percent"] = b.get("percent")
        try:
            bars = _kline_bars(adapter, symbol, today)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点 K 线跳过 %s: %s: %s", symbol, type(e).__name__, e)
            continue
        checked += 1
        evidence = detect_start(bars, quote)
        if evidence:
            rows.append(_row_from(b, quote, evidence))

    rows.sort(key=lambda r: (-(r["main_net"] or 0), -(r["rank_change"] or 0), r["symbol"]))
    _state.update({"time": now.strftime("%H:%M:%S"), "rows": rows[:MBL_TOP_N], "checked": checked})


def note() -> str:
    return (
        "反包启动 = 强启动日≥9.5% → 高位分歧换手 → 假破位不破强日收盘×0.95 → "
        "当日涨幅≥5%且站回强日收盘、主力净额>0；仅飙升榜主板票，5 只上限，观察段"
    )


def format_terminal_block() -> str:
    if not MBL_ENABLED:
        return ""
    if not _state["rows"]:
        # 命中 0 也要留痕：否则「本轮没跑」与「跑了没命中」在终端长得一模一样
        #（用户为此问过一次「没显示是不是没数据」）。checked=0（非交易时段/
        # 飙升榜无主板票）时不打印，避免空噪音。
        if not _state["checked"]:
            return ""
        return (
            f"◆ 主板连扳启动点 · {_state['time']} | "
            f"检查 {_state['checked']} 只主板榜票 | 命中 0 只（无反包启动点）"
        )
    lines = [
        f"◆ 主板连扳启动点 · {_state['time']} | 检查 {_state['checked']} 只主板榜票 | 命中 {len(_state['rows'])} 只",
        "  — 启动点（反包形态·未连扳）",
        f"  {note()}",
    ]
    for i, r in enumerate(_state["rows"], 1):
        price = f"{r['price']:.2f}" if r["price"] is not None else "—"
        pct = f"{r['percent']:+.2f}%" if r["percent"] is not None else "—%"
        lines.append(f"  {i}. {r['symbol']} {r['name']} {price} {pct} | {r['profile']}")
    return "\n".join(lines)


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED:
        return {"enabled": False}
    return {
        "enabled": True,
        "time": _state["time"],
        "checked": int(_state["checked"]),
        "note": note(),
        "rows": [_signal_row(r) for r in _state["rows"]],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板复用横截面列（不新增前端 cell 定义），画像/分节由本模块单源给。"""
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "price": r.get("price"),
        "percent": r.get("percent"),
        "persist": r.get("persist") or 0,
        "profile": r.get("profile"),
        "section": r.get("section"),
    }


__all__ = ["detect_start", "format_terminal_block", "note", "observe", "snapshot_payload"]
