"""异动追踪观察层（飙升榜前置 60s + f62 资金确认 5min；同票一行、只展示不给结论）。

口径：
  · 前置阶段：雪球飙升榜当日首次入榜的沪深主板/创业板 A 股（剔 ST），涨幅落在
    `[MF_PRE_MIN_PCT, MF_PRE_MAX_PCT)` 且排名跃升 ≥ `MF_PRE_MIN_RANK_CHANGE`；
    60 秒级即时提示，纯展示不落库；
  · 资金阶段：`market_extra_cache` 当日 `fund_flow` 快照中同一 symbol 相邻两次
    `main_net` 差额 ≥ `MF_SURGE_MIN`，且写库间隔 ≤ `MF_MAX_DELTA_GAP_SEC`；
    首次见到某票只立基准不报；每笔异动一行写 `main_force_surge`（m036），
    冻结触发时事实，后续轮次只更新 `last_*` 与 `peak_price`；
  · 准入过滤（资金侧）：触发时接近或达到涨停（涨幅 ≥ 板块涨停幅度 ×
    `MF_LIMIT_UP_NEAR`，主板 9.5% / 创业板 19%）不记事件；同一 symbol 当日
    只留首次资金事件；前置与资金命中同票时合并为一行（资金确认附前置读数）；
  · 跟随读数：`信号后` / `最高` 相对首次异动价；现价/涨幅取横截面当轮快照
    （零新增请求），缺失时回落 `market_extra_cache` 同轮快照；`后续` =
    最新累计主力净额 − 首次异动时累计；
  · 真假观察字段（事实标注，不剔除事件）：`超大单`=超大单净额/主力净额，
    `量比`/`换手` 取触发时快照；`量比 ≥ MF_FAKE_VOL_RATIO`、
    `超大单占比 < MF_FAKE_SUPER_RATIO` 标 ⚠；
  · 展示窗口：终端只显示最近 `MF_DISPLAY_WINDOW_SEC` 内触发的行，过期自动移出、
    实时滚动刷新；存档与跟随读数覆盖当日全量资金事件；
  · 边界：并列观察层，不写 recommendations / offboard_launch_log，不进飞书，
    不参与主线排序或过门；事件存档服务观察与离线验证。

数据纪律：
  · 快照写库 `updated` 即快照时刻；相邻写库间隔超过 `MF_MAX_DELTA_GAP_SEC`
    （东财限频/取数失败恢复后）不判异动，只重设基准，避免把跨时段累计差额
    读成 5 分钟增量；
  · ST/退市票剔除（`utils.is_st`，名称取同快照 `name`）；
  · 异常由接线点按 `EXTERNAL_FAILURES` 兜底；持久化失败不影响终端展示。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from scanner import crosssection
from scanner.config import (
    BEIJING_TZ,
    HOT_LIMIT_PCT_GEM,
    HOT_LIMIT_PCT_MAIN,
    MF_DISPLAY_WINDOW_SEC,
    MF_ENABLED,
    MF_FAKE_SUPER_RATIO,
    MF_FAKE_VOL_RATIO,
    MF_KEEP_DAYS,
    MF_LIMIT_UP_NEAR,
    MF_MAX_DELTA_GAP_SEC,
    MF_PERSIST,
    MF_PRE_MAX_PCT,
    MF_PRE_MIN_PCT,
    MF_PRE_MIN_RANK_CHANGE,
    MF_SURGE_MIN,
    MF_TOP_N,
    now_beijing,
)
from scanner.limit_rules import near_limit_pct
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES, is_st, to_float

logger = logging.getLogger(__name__)

_A_SHARE_RE = re.compile(r"^(SH60\d{4}|SZ00\d{4}|SZ30\d{4})$")

_EVENT_COLUMNS = (
    "symbol",
    "first_time",
    "name",
    "delta",
    "main_net",
    "main_pct",
    "first_price",
    "first_percent",
    "amount",
    "float_cap",
    "vol_ratio",
    "turnover",
    "super_net",
    "last_main_net",
    "peak_price",
    "last_price",
    "last_percent",
    "last_seen",
)

_EVENT_SELECT = (
    "SELECT symbol, first_time, name, delta, main_net, main_pct,"
    " first_price, first_percent, amount, float_cap, vol_ratio,"
    " turnover, super_net, last_main_net, peak_price, last_price, last_percent, last_seen"
    " FROM main_force_surge WHERE date=? ORDER BY first_time, symbol"
)

_UPSERT_EVENT = (
    "INSERT INTO main_force_surge("
    " date, symbol, first_time, name, delta, main_net, main_pct,"
    " first_price, first_percent, amount, float_cap, vol_ratio,"
    " turnover, super_net, last_main_net, peak_price, last_price, last_percent, last_seen, updated_at)"
    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    " ON CONFLICT(date, symbol, first_time) DO UPDATE SET"
    "  name=COALESCE(main_force_surge.name, excluded.name),"
    "  peak_price=excluded.peak_price,"
    "  last_main_net=excluded.last_main_net,"
    "  last_price=excluded.last_price,"
    "  last_percent=excluded.last_percent,"
    "  last_seen=excluded.last_seen,"
    "  updated_at=excluded.updated_at"
)


def _empty_state() -> dict[str, Any]:
    return {
        "date": "",
        "time": "",
        "sample": 0,
        "prev": {},
        "events": {},
        "new_keys": [],
        "prewatched": {},
        "pre_seen": set(),
        "new_pre": set(),
    }


_state: dict[str, Any] = _empty_state()


def _num(v: Any) -> float | None:
    return to_float(v, None)


def _parse_ts(raw: Any) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING_TZ)
    return dt.timestamp()


def _in_window(today: str, stamp: str, now_ts: float) -> bool:
    if not stamp:
        return False
    ts = _parse_ts(f"{today} {stamp}")
    return ts is not None and now_ts - MF_DISPLAY_WINDOW_SEC <= ts <= now_ts + 1.0


def _load_snapshot(conn: Any, date: str) -> dict[str, tuple[dict[str, Any], float]]:
    """当日资金流快照：`{symbol: (payload, updated_ts)}`；读不了返回 {}。"""
    try:
        rows = conn.execute(
            "SELECT symbol, payload_json, updated FROM market_extra_cache WHERE data_type='fund_flow' AND date=?",
            (date,),
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("异动追踪快照读取失败: %s", e)
        return {}
    out: dict[str, tuple[dict[str, Any], float]] = {}
    for sym, payload_json, updated in rows:
        try:
            payload = json.loads(payload_json or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        ts = _parse_ts(updated)
        if ts is None:
            continue
        out[str(sym)] = (payload, ts)
    return out


def load_events(conn: Any, date: str) -> list[dict[str, Any]] | None:
    """当日资金异动事件（只读）；`None` = 读不了（m036 未应用/库异常），`[]` = 无记录。"""
    try:
        rows = conn.execute(_EVENT_SELECT, (date,)).fetchall()
    except sqlite3.Error as e:
        logger.warning("异动追踪存档不可读（m036 未应用？）: %s: %s", type(e).__name__, e)
        return None
    return [dict(zip(_EVENT_COLUMNS, r, strict=True)) for r in rows]


def _persist_events(conn: Any, date: str, events: list[dict[str, Any]], stamp_full: str) -> None:
    """事件 upsert + 按天保留最近 `MF_KEEP_DAYS` 天。"""
    conn.executemany(
        _UPSERT_EVENT,
        [
            (
                date,
                str(e.get("symbol") or ""),
                str(e.get("first_time") or ""),
                e.get("name"),
                _num(e.get("delta")),
                _num(e.get("main_net")),
                _num(e.get("main_pct")),
                _num(e.get("first_price")),
                _num(e.get("first_percent")),
                _num(e.get("amount")),
                _num(e.get("float_cap")),
                _num(e.get("vol_ratio")),
                _num(e.get("turnover")),
                _num(e.get("super_net")),
                _num(e.get("last_main_net")),
                _num(e.get("peak_price")),
                _num(e.get("last_price")),
                _num(e.get("last_percent")),
                str(e.get("last_seen") or ""),
                stamp_full,
            )
            for e in events
            if e.get("symbol") and e.get("first_time")
        ],
    )
    conn.execute(
        "DELETE FROM main_force_surge WHERE date NOT IN ("
        "SELECT DISTINCT date FROM main_force_surge ORDER BY date DESC LIMIT ?)",
        (MF_KEEP_DAYS,),
    )
    conn.commit()


def _is_limit_up(symbol: str, percent: Any) -> bool:
    """触发时接近涨停：板块制度比例线复用 `limit_rules` + `MF_LIMIT_UP_NEAR`。"""
    x = _num(percent)
    return x is not None and x >= near_limit_pct(symbol, MF_LIMIT_UP_NEAR)


def _delete_events(conn: Any, today: str, keys: list[tuple[str, str]]) -> None:
    if not keys:
        return
    conn.executemany(
        "DELETE FROM main_force_surge WHERE date=? AND symbol=? AND first_time=?",
        [(today, sym, stamp) for sym, stamp in keys],
    )
    conn.commit()


def _pre_event_from(item: Mapping[str, Any], stamp: str) -> dict[str, Any] | None:
    sym = str(item.get("symbol") or "")
    if not _A_SHARE_RE.match(sym) or is_st(str(item.get("name") or "")):
        return None
    pct = _num(item.get("percent"))
    rank_change = _num(item.get("rank_change"))
    if pct is None or rank_change is None:
        return None
    if not (MF_PRE_MIN_PCT <= pct < MF_PRE_MAX_PCT and rank_change >= MF_PRE_MIN_RANK_CHANGE):
        return None
    return {
        "symbol": sym,
        "name": str(item.get("name") or sym),
        "first_time": stamp,
        "percent": pct,
        "rank": to_float(item.get("rank"), None),
        "rank_change": rank_change,
    }


def _hydrate_prewatch(conn: Any, today: str, now_ts: float) -> None:
    """同日重启从榜单日志恢复已见集合与窗口内的前置提示。"""
    try:
        rows = conn.execute(
            "SELECT time, symbol_snapshot FROM leaderboard_log WHERE date=? AND source='biaosheng' ORDER BY time",
            (today,),
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("前置提示恢复失败: %s", e)
        return
    seen: set[str] = set()
    prewatched: dict[str, dict[str, Any]] = {}
    for stamp, snapshot in rows:
        try:
            items = json.loads(snapshot or "[]")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "")
            if not sym or sym in seen:
                continue
            seen.add(sym)
            if _in_window(today, str(stamp or ""), now_ts):
                ev = _pre_event_from(item, str(stamp or ""))
                if ev is not None:
                    prewatched[sym] = ev
    _state["pre_seen"] = seen
    _state["prewatched"] = prewatched


def _roll_state(conn: Any, today: str) -> None:
    """跨日重置进程内状态；同日重启从存档恢复当天事件（prev 基准不恢复）。

    恢复时按同一准入口径剔除资金侧的涨停与同票重复事件，并清理对应存档行。
    """
    if _state["date"] == today:
        return
    _state.clear()
    _state.update(_empty_state())
    _state["date"] = today
    now_ts = now_beijing().timestamp()
    loaded = load_events(conn, today)
    if loaded:
        kept: set[tuple[str, str]] = set()
        seen: set[str] = set()
        for e in loaded:
            sym = str(e.get("symbol") or "")
            stamp = str(e.get("first_time") or "")
            if not sym or not stamp or sym in seen or _is_limit_up(sym, e.get("first_percent")):
                continue
            seen.add(sym)
            kept.add((sym, stamp))
            _state["events"][(sym, stamp)] = e
        drop = [
            (str(e["symbol"]), str(e["first_time"]))
            for e in loaded
            if (str(e["symbol"]), str(e["first_time"])) not in kept
        ]
        if drop and MF_PERSIST:
            try:
                _delete_events(conn, today, drop)
            except EXTERNAL_FAILURES as e:
                logger.warning("异动追踪旧事件清理失败（不影响展示）: %s: %s", type(e).__name__, e)
    _hydrate_prewatch(conn, today, now_ts)


def _live_quotes() -> dict[str, dict[str, Any]]:
    """当轮横截面快照（现价/涨幅）；横截面关闭或本轮无快照时返回 {}。"""
    return crosssection.latest_quotes()


def _new_event(
    sym: str,
    payload: Mapping[str, Any],
    delta: float,
    today: str,
    stamp: str,
    quote: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    q = quote or {}
    price = _num(q.get("price"))
    if price is None or price <= 0:
        price = _num(payload.get("price"))
    if price is not None and price <= 0:
        price = None
    percent = _num(q.get("percent"))
    if percent is None:
        percent = _num(payload.get("percent"))
    return {
        "symbol": sym,
        "first_time": stamp,
        "name": str(payload.get("name") or sym),
        "delta": delta,
        "main_net": _num(payload.get("main_net")),
        "main_pct": _num(payload.get("main_pct")),
        "first_price": price,
        "first_percent": percent,
        "amount": _num(payload.get("amount")),
        "float_cap": _num(payload.get("float_cap")),
        "vol_ratio": _num(payload.get("vol_ratio")),
        "turnover": _num(payload.get("turnover")),
        "super_net": _num(payload.get("super_net")),
        "last_main_net": _num(payload.get("main_net")),
        "peak_price": price,
        "last_price": price,
        "last_percent": percent,
        "last_seen": f"{today} {stamp}",
    }


def _refresh_events(
    events: Mapping[tuple[str, str], dict[str, Any]],
    live: Mapping[str, Mapping[str, Any]],
    snap: Mapping[str, tuple[dict[str, Any], float]],
    today: str,
    stamp: str,
) -> None:
    """用当轮报价刷新所有当日事件的现价/最高价/最后可见时刻。"""
    stamp_full = f"{today} {stamp}"
    for ev in events.values():
        sym = str(ev.get("symbol") or "")
        quote = live.get(sym) or {}
        payload = (snap.get(sym) or ({}, 0.0))[0]
        net = _num(payload.get("main_net"))
        if net is not None:
            ev["last_main_net"] = net
        price = _num(quote.get("price"))
        if price is None or price <= 0:
            price = _num(payload.get("price"))
        pct = _num(quote.get("percent"))
        if pct is None:
            pct = _num(payload.get("percent"))
        if price is None or price <= 0:
            continue
        ev["last_price"] = price
        peak = _num(ev.get("peak_price"))
        ev["peak_price"] = price if peak is None else max(peak, price)
        if pct is not None:
            ev["last_percent"] = pct
        ev["last_seen"] = stamp_full


def observe_prewatch(conn: Any, xq_raw: list[dict] | None) -> None:
    """60 秒级飙升榜前置提示：当日首次入榜且满足涨幅/跃升条件即记一笔。"""
    if not MF_ENABLED or not xq_raw or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    stamp = now.strftime("%H:%M:%S")
    _roll_state(conn, today)
    seen: set[str] = _state["pre_seen"]
    prewatched: dict[str, dict[str, Any]] = _state["prewatched"]
    new_pre: set[str] = set()
    for item in xq_raw:
        if not isinstance(item, Mapping):
            continue
        sym = str(item.get("symbol") or "")
        if not _A_SHARE_RE.match(sym) or is_st(str(item.get("name") or "")):
            continue
        if sym in seen:
            continue
        seen.add(sym)
        ev = _pre_event_from(item, stamp)
        if ev is not None:
            prewatched[sym] = ev
            new_pre.add(sym)
    _state.update({"time": stamp, "new_pre": new_pre})


def observe(conn: Any) -> None:
    """逐轮观察：读 f62 快照 → 判相邻增量 → 刷新事件跟踪 → 落库存档。"""
    if not MF_ENABLED or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    stamp = now.strftime("%H:%M:%S")
    _roll_state(conn, today)
    snap = _load_snapshot(conn, today)
    if not snap:
        _state["time"] = stamp
        return
    prev: dict[str, tuple[float, float]] = _state["prev"]
    events: dict[tuple[str, str], dict[str, Any]] = _state["events"]
    seen = {str(e.get("symbol") or "") for e in events.values()}
    live = _live_quotes()
    new_keys: list[tuple[str, str]] = []
    for sym, (payload, updated_ts) in snap.items():
        name = str(payload.get("name") or "")
        if is_st(name):
            continue
        net = _num(payload.get("main_net"))
        if net is None:
            continue
        base = prev.get(sym)
        if base is None:
            prev[sym] = (net, updated_ts)
            continue
        base_net, base_ts = base
        if updated_ts <= base_ts:
            continue
        gap = updated_ts - base_ts
        prev[sym] = (net, updated_ts)
        delta = net - base_net
        if delta < MF_SURGE_MIN or gap > MF_MAX_DELTA_GAP_SEC:
            continue
        if sym in seen:
            continue
        quote = live.get(sym) or {}
        pct = _num(quote.get("percent"))
        if pct is None:
            pct = _num(payload.get("percent"))
        if _is_limit_up(sym, pct):
            continue
        key = (sym, stamp)
        events[key] = _new_event(sym, payload, delta, today, stamp, quote)
        seen.add(sym)
        new_keys.append(key)
    _refresh_events(events, live, snap, today, stamp)
    if MF_PERSIST and events:
        try:
            _persist_events(conn, today, list(events.values()), f"{today} {stamp}")
        except EXTERNAL_FAILURES as e:
            logger.warning("异动追踪存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)
    _state.update({"time": stamp, "sample": len(snap), "new_keys": new_keys})


def _fmt_money_bare(v: float | None) -> str:
    if v is None:
        return "—"
    sign = "+" if v >= 0 else "-"
    mag = abs(v)
    return f"{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"{sign}{mag / 1e4:.0f}万"


def _fmt_pct(v: Any) -> str:
    x = _num(v)
    return f"{x:+.2f}%" if x is not None else "—%"


def _ret_pct(cur: Any, base: Any) -> str:
    c = _num(cur)
    b = _num(base)
    if c is None or b is None or b <= 0 or c <= 0:
        return "—"
    return f"{(c / b - 1.0) * 100.0:+.2f}%"


def _visible_rows(now_ts: float) -> list[dict[str, Any]]:
    """展示窗口内的行：同票优先显示资金确认并附前置读数，否则显示前置行。"""
    today = str(_state.get("date") or "")
    new_keys = {(str(k[0]), str(k[1])) for k in _state["new_keys"]}
    new_pre: set[str] = _state["new_pre"]
    prewatched: dict[str, dict[str, Any]] = _state["prewatched"]
    rows: list[dict[str, Any]] = []
    fund_syms: set[str] = set()
    for ev in _state["events"].values():
        sym = str(ev.get("symbol") or "")
        stamp = str(ev.get("first_time") or "")
        if not _in_window(today, stamp, now_ts):
            continue
        if sym in fund_syms:
            continue
        fund_syms.add(sym)
        ts = _parse_ts(f"{today} {stamp}")
        rows.append(
            {
                "kind": "资金",
                "time": stamp,
                "sort_ts": ts or 0.0,
                "symbol": sym,
                "ev": ev,
                "pre": prewatched.get(sym),
                "new": (sym, stamp) in new_keys or sym in new_pre,
            }
        )
    for sym, pre in prewatched.items():
        if sym in fund_syms:
            continue
        stamp = str(pre.get("first_time") or "")
        if not _in_window(today, stamp, now_ts):
            continue
        ts = _parse_ts(f"{today} {stamp}")
        rows.append(
            {
                "kind": "前置",
                "time": stamp,
                "sort_ts": ts or 0.0,
                "symbol": sym,
                "pre": pre,
                "new": sym in new_pre,
            }
        )
    rows.sort(key=lambda r: (-r["sort_ts"], r["symbol"]))
    return rows


def _super_ratio(ev: Mapping[str, Any]) -> float | None:
    """超大单净额 / 主力净额；主力净额非正或缺字段时返回 None。"""
    main_net = _num(ev.get("main_net"))
    super_net = _num(ev.get("super_net"))
    if main_net is None or main_net <= 0 or super_net is None:
        return None
    return super_net / main_net


def _follow_net_delta(ev: Mapping[str, Any]) -> float | None:
    """首次异动后的累计主力净额变化（正 = 继续流入，负 = 回吐/流出）。"""
    first = _num(ev.get("main_net"))
    last = _num(ev.get("last_main_net"))
    if first is None or last is None:
        return None
    return last - first


def _fake_flags(ev: Mapping[str, Any]) -> list[str]:
    """真假流入的事实标注：高量比、超大单弱。"""
    flags: list[str] = []
    vol_ratio = _num(ev.get("vol_ratio"))
    if vol_ratio is not None and vol_ratio >= MF_FAKE_VOL_RATIO:
        flags.append("⚠高量比")
    ratio = _super_ratio(ev)
    if ratio is not None and ratio < MF_FAKE_SUPER_RATIO:
        flags.append("⚠超大单弱")
    return flags


def _pre_label(pre: Mapping[str, Any] | None) -> str:
    if not pre or not pre.get("first_time"):
        return ""
    rank = pre.get("rank")
    rank_txt = f"榜{int(rank)}" if rank is not None else "榜—"
    return (
        f" | 前置 {pre.get('first_time') or '—'} {_fmt_pct(pre.get('percent'))}"
        f" {rank_txt} 跃升+{_num(pre.get('rank_change')) or 0:.0f}"
    )


def _row_line(idx: int, row: Mapping[str, Any]) -> str:
    mark = "★" if row["new"] else " "
    sym = str(row["symbol"])
    pre: Mapping[str, Any] = row.get("pre") or {}
    if row["kind"] == "前置":
        return (
            f"    {idx}. {mark} 前置 {row['time']} {sym} {str(pre.get('name') or sym)}"
            f" {_fmt_pct(pre.get('percent'))} 榜位{int(pre['rank']) if pre.get('rank') is not None else '—'}"
            f" 跃升+{_num(pre.get('rank_change')) or 0:.0f}"
        )
    ev = row["ev"]
    name = str(ev.get("name") or sym)
    label = name if name and name != sym else "—"
    price = _num(ev.get("last_price"))
    price_txt = f"{price:.2f}" if price is not None and price > 0 else "—"
    main_pct = _num(ev.get("main_pct"))
    amount_ratio = f"{main_pct:.2f}%" if main_pct is not None else "—"
    super_ratio = _super_ratio(ev)
    super_txt = f"{super_ratio * 100:+.0f}%" if super_ratio is not None else "—"
    vol_ratio = _num(ev.get("vol_ratio"))
    vol_txt = f"{vol_ratio:.2f}" if vol_ratio is not None else "—"
    turnover = _num(ev.get("turnover"))
    turnover_txt = f"{turnover:.2f}%" if turnover is not None else "—"
    follow_txt = _fmt_money_bare(_follow_net_delta(ev))
    flags = _fake_flags(ev)
    flag_txt = (" " + " ".join(flags)) if flags else ""
    return (
        f"    {idx}. {mark} 资金 {ev.get('first_time') or '—'} {sym} {label}"
        f" {price_txt} {_fmt_pct(ev.get('last_percent'))}{_pre_label(pre)}"
        f" | 增量{_fmt_money_bare(_num(ev.get('delta')))} 累计{_fmt_money_bare(_num(ev.get('main_net')))}"
        f" 占额{amount_ratio} 超大单{super_txt} 量比{vol_txt} 换手{turnover_txt}"
        f" | 信号后 {_ret_pct(ev.get('last_price'), ev.get('first_price'))}"
        f" 最高 {_ret_pct(ev.get('peak_price'), ev.get('first_price'))}"
        f" 后续{follow_txt}{flag_txt}"
    )


def format_terminal_block() -> str:
    if not MF_ENABLED or not _state.get("time"):
        return ""
    window_min = MF_DISPLAY_WINDOW_SEC / 60.0
    rows = _visible_rows(now_beijing().timestamp())
    new_count = sum(1 for r in rows if r["new"])
    lines = [
        f"◆ 异动追踪 · {_state['time']} | 近{window_min:g}分钟 {len(rows)} 只"
        f" · 本轮新触发 {new_count} 只 · 样本 {int(_state.get('sample') or 0)} 只"
        f" · 前置 飙升榜首入[{MF_PRE_MIN_PCT:g}%,{MF_PRE_MAX_PCT:g}%)∧跃升≥{MF_PRE_MIN_RANK_CHANGE:g}"
        f" · 资金 f62增量≥{MF_SURGE_MIN / 1e4:g}万"
        f" · 剔近涨停(≥{HOT_LIMIT_PCT_MAIN * MF_LIMIT_UP_NEAR:g}%/{HOT_LIMIT_PCT_GEM * MF_LIMIT_UP_NEAR:g}%)"
        f" · 同票一行"
    ]
    if not rows:
        return "\n".join(lines)
    lines.append(
        f"  — ★本轮新触发；信号后/最高 相对首次异动价；超大单=超大单净额/主力净额；"
        f"⚠=量比≥{MF_FAKE_VOL_RATIO:g} 或超大单占比<{MF_FAKE_SUPER_RATIO:.0%}"
    )
    for i, row in enumerate(rows[:MF_TOP_N], 1):
        lines.append(_row_line(i, row))
    if len(rows) > MF_TOP_N:
        lines.append(f"  （展示前 {MF_TOP_N}，共 {len(rows)} 只）")
    return "\n".join(lines)
