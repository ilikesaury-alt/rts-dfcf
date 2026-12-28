"""主力异动追踪（主板·启动画像内）：终端主区 `◆ 主力异动`（有事件给触发行，无事件给最接近通过的具体票与未通过原因）+ 次日持有/离场提示。

## 目标口径（2026-12-23 重设计，用户决策）

当日盘中买 → 次日看走势强度卖，快进快出。系统只保留一条主链：
观察（飙升榜前置）→ 资金确认（东财 f62 主力净额相邻快照增量，与超大单、
跨日先验同源同口径）→ 入场记录 → 次日 10:00 判定 → 结果回填。

## 信号定义

- 股票池：沪深主板非 ST/退市，且 T-1 满足 `launch_profile.matched`（启动画像前置准入；
  创业板、科创板、北交所、ETF、港股不入池）。2026-12-27 起画像由展示标签改为准入门槛。
- 盘中触发增量 `Δmain_net`（东财 f62 主力净额相邻快照差分，约 5 分钟一笔）。
- 触发量相对化（阈值单源见 `config_main_force`）：
  `Δ ≥ MF_SURGE_MIN` 且 `Δ/float_cap ≥ MF_MIN_DELTA_RATIO_CAP`
  且 `Δ/amount ≥ MF_MIN_DELTA_RATIO_AMOUNT`。
- 累计主力净额必须 `> MF_MIN_CUM_MAIN_NET`，且超大单/主力 `≥ MF_FAKE_SUPER_RATIO`
  （真假流入门，缺值 fail-open）：排除大额流出中的单笔反抽（2026-12-23 实测
  天孚通信 -2.27 亿、常山北明 -1.80 亿却因单次增量触发）。
- 量比 `≥ MF_FAKE_VOL_RATIO` 仅标 ⚠（样本依据弱，不硬剔）。
- 买入可行性：触发时涨幅 `≥ 板块涨停 × MF_LIMIT_UP_NEAR` 不记事件。
- 第二版（2026-12-23）：① 日级连续流入先验——信号日前 `MF_PRIOR_DAYS` 个交易日
  超大单净额均 > 0（`market_extra_cache` 每日快照，零新增请求；历史缺失按不满足处理）；
  ② 连续 `MF_CONFIRM_ROUNDS` 档正增量确认（相邻快照间隔 ≤ `MF_MAX_DELTA_GAP_SEC`）；
  ③ 触发时日内位置 `≥ MF_MAX_INTRADAY_POS` 不记（缺高低价 fail-open）；
  ④ 触发时涨幅 `< MF_MIN_TRIGGER_PCT` 不记（「强势」的明确价格门槛）；
  ⑤ 体量分层（流通市值 50~120 亿 / 3 日超大单 0.5~2 亿）只标注不设门。
- 相邻快照写库间隔 `> MF_MAX_DELTA_GAP_SEC`（取数断档恢复）只重设基准，
  不把跨时段累计差额读成 5 分钟增量；连续档计数同步清零。
- 同一 symbol 当日只留首次资金事件；事件原始读数冻结，后续只更新 `last_*`/`peak_price`。

## 展示与次日处置

- 终端主区 `◆ 主力异动`（2026-12-25 起）：有今日触发或昨日待处置信号给事件行；无事件时输出最接近通过的
  具体票与首个未通过原因（最多 `MF_TOP_N` 只，附 f62 告警），不输出候选；今日触发行保留到收盘，新触发 ★ 置顶，
  最多 `MF_TOP_N`（3）行；每行给 触发时刻/价格→现价涨幅 / Δ（占流通·占额）/ 累计 / 后续 /
  超大单占比 / 量比 / 信号后与最高。前置飙升榜默认只作为同票资金确认行的附注
  （`MF_SHOW_PREWATCH=1` 才单独显示）。
- 「昨日信号·次日处置」：交易时段每轮读上一交易日信号 + 当日实时行情；按用户交易习惯
  在次日 `MF_NEXT_DECISION_TIME`（默认 10:00）判定：仍在涨停价 → 持有，否则 → 离场；
  判定写入 `hint`/`hint_price`/`hint_at`，当日固定不再改变。
- `backfill_outcomes`：次日 bar 定稿后写入次日 OHLC 与涨跌幅（三防呆：
  信号日 < today、nxt 紧邻下一交易日、nxt < today）；10:00 处置结果由盘中实时写入
  `exit_rule`/`exit_price`/`exit_ret_pct`，backfill 不改写这三列。

## 边界

并列观察层：不写 recommendations / offboard_launch_log，不进主线排序或过门，
不推飞书。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Mapping

from scanner import crosssection, mbl_launch_pool
from scanner.config import (
    BEIJING_TZ,
    HOT_LIMIT_PCT_GEM,
    HOT_LIMIT_PCT_MAIN,
    MF_CONFIRM_ROUNDS,
    MF_ENABLED,
    MF_FAKE_SUPER_RATIO,
    MF_FAKE_VOL_RATIO,
    MF_KEEP_DAYS,
    MF_LIMIT_UP_NEAR,
    MF_MAX_DELTA_GAP_SEC,
    MF_MAX_INTRADAY_POS,
    MF_MID_CAP_MAX,
    MF_MID_CAP_MIN,
    MF_MIN_CUM_MAIN_NET,
    MF_MIN_DELTA_RATIO_AMOUNT,
    MF_MIN_DELTA_RATIO_CAP,
    MF_MIN_TRIGGER_PCT,
    MF_NEXT_DECISION_TIME,
    MF_NEXT_STRONG_PCT,
    MF_PERSIST,
    MF_PRE_MAX_PCT,
    MF_PRE_MIN_PCT,
    MF_PRE_MIN_RANK_CHANGE,
    MF_PRIOR_DAYS,
    MF_SHOW_PREWATCH,
    MF_SUPER_SUM_HIGH,
    MF_SUPER_SUM_LOW,
    MF_SURGE_MIN,
    MF_TOP_N,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot_with_updated
from scanner.limit_rules import limit_prices, near_limit_pct
from scanner.mbl_rules import is_mainboard as _is_mainboard
from scanner.trading_session import is_trading_day, is_trading_time, nth_trading_day_after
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
    "intraday_pos",
    "prior_super_sum",
    "super_sum_3d",
    "next_date",
    "next_open",
    "next_high",
    "next_low",
    "next_close",
    "next_open_pct",
    "next_high_pct",
    "next_close_pct",
    "exit_price",
    "exit_ret_pct",
    "exit_rule",
    "hint",
    "hint_price",
    "hint_at",
    "outcome_at",
)

_EVENT_SELECT = (
    "SELECT symbol, first_time, name, delta, main_net, main_pct,"
    " first_price, first_percent, amount, float_cap, vol_ratio,"
    " turnover, super_net, last_main_net,"
    " peak_price, last_price, last_percent, last_seen,"
    " intraday_pos, prior_super_sum, super_sum_3d,"
    " next_date, next_open, next_high, next_low, next_close,"
    " next_open_pct, next_high_pct, next_close_pct,"
    " exit_price, exit_ret_pct, exit_rule, hint, hint_price, hint_at, outcome_at"
    " FROM main_force_surge WHERE date=? ORDER BY first_time, symbol"
)

_UPSERT_EVENT = (
    "INSERT INTO main_force_surge("
    " date, symbol, first_time, name, delta, main_net, main_pct,"
    " first_price, first_percent, amount, float_cap, vol_ratio,"
    " turnover, super_net, last_main_net,"
    " peak_price, last_price, last_percent, last_seen,"
    " intraday_pos, prior_super_sum, super_sum_3d, updated_at)"
    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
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
        "near_misses": [],
        "flow_warning": "",
        "prev": {},
        "streak": {},
        "events": {},
        "new_keys": [],
        "prewatched": {},
        "pre_seen": set(),
        "new_pre": set(),
        "next": {"date": "", "signal_date": "", "time": "", "rows": []},
    }


_state: dict[str, Any] = _empty_state()


def _num(v: Any) -> float | None:
    return to_float(v, None)


def _first_num(*vals: Any) -> float | None:
    for v in vals:
        x = _num(v)
        if x is not None:
            return x
    return None


def _first_pos(*vals: Any) -> float | None:
    for v in vals:
        x = _num(v)
        if x is not None and x > 0:
            return x
    return None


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


def _load_snapshot(conn: Any, date_str: str) -> dict[str, tuple[dict[str, Any], float]]:
    """当日资金流快照：`{symbol: (payload, updated_ts)}`；读不了返回 {}。

    复用 `snapshot_cache` 的共享缓存（只读 payload，不得修改），避免每轮重复
    全表读库 + JSON 解析。
    """
    entries = get_market_extra_snapshot_with_updated(conn, "fund_flow", date_str)
    out: dict[str, tuple[dict[str, Any], float]] = {}
    last_raw: Any = object()
    last_ts: float | None = None
    for sym, (payload, updated) in entries.items():
        if updated != last_raw:
            last_raw = updated
            last_ts = _parse_ts(updated)
        if last_ts is None:
            continue
        out[str(sym)] = (payload, last_ts)
    return out


def load_events(conn: Any, date_str: str) -> list[dict[str, Any]] | None:
    """当日异动事件（只读）；`None` = 读不了（库异常/迁移未应用），`[]` = 无记录。"""
    try:
        rows = conn.execute(_EVENT_SELECT, (date_str,)).fetchall()
    except sqlite3.Error as e:
        logger.warning("主力异动存档不可读: %s: %s", type(e).__name__, e)
        return None
    return [dict(zip(_EVENT_COLUMNS, r, strict=True)) for r in rows]


def _persist_events(conn: Any, date_str: str, events: list[dict[str, Any]], stamp_full: str) -> None:
    """事件 upsert + 按天保留最近 `MF_KEEP_DAYS` 天。"""
    conn.executemany(
        _UPSERT_EVENT,
        [
            (
                date_str,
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
                _num(e.get("intraday_pos")),
                _num(e.get("prior_super_sum")),
                _num(e.get("super_sum_3d")),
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


def _super_weak(payload: Mapping[str, Any]) -> bool:
    """超大单占比门：超大单净额/主力净额 < 阈值；缺值 fail-open（False = 通过）。"""
    main_net = _num(payload.get("main_net"))
    super_net = _num(payload.get("super_net"))
    if main_net is None or main_net <= 0 or super_net is None:
        return False
    return super_net / main_net < MF_FAKE_SUPER_RATIO


def _passes_relative(delta: float, payload: Mapping[str, Any]) -> bool:
    """相对触发下限：占流通市值 / 占当日成交额；缺字段按 fail-open 不拦。"""
    float_cap = _num(payload.get("float_cap"))
    if float_cap is not None and float_cap > 0 and delta / float_cap < MF_MIN_DELTA_RATIO_CAP:
        return False
    amount = _num(payload.get("amount"))
    return not (amount is not None and amount > 0 and delta / amount < MF_MIN_DELTA_RATIO_AMOUNT)


def _launch_profile_for(conn: Any, symbol: str, day: str, name: str = "") -> dict[str, Any] | None:
    """主板票 T-1 启动画像准入门槛：`launch_profile.matched` 才返回画像。

    非主板（含创业板）、画像未匹配、数据未到 T-1 或读取失败一律返回 None（fail-closed）。
    """
    if not _is_mainboard(symbol, name):
        return None
    try:
        prof = mbl_launch_pool.symbol_profile(conn, symbol, end=day)
    except EXTERNAL_FAILURES as e:
        logger.warning("主力异动启动画像读取失败 %s: %s", symbol, e)
        return None
    if not isinstance(prof, Mapping) or not prof.get("matched"):
        return None
    return dict(prof)


def _event_passes(conn: Any, ev: Mapping[str, Any], day: str) -> bool:
    """按现行准入口径复核一条事件（冻结字段 + 历史快照）：用于读回旧口径存量行。"""
    sym = str(ev.get("symbol") or "")
    name = str(ev.get("name") or "")
    if not _A_SHARE_RE.match(sym) or not _is_mainboard(sym, name) or is_st(name):
        return False
    delta = _num(ev.get("delta"))
    if delta is None or delta < MF_SURGE_MIN:
        return False
    if not _passes_relative(delta, {"float_cap": ev.get("float_cap"), "amount": ev.get("amount")}):
        return False
    main_net = _num(ev.get("main_net"))
    if main_net is None or main_net <= MF_MIN_CUM_MAIN_NET:
        return False
    pct = _num(ev.get("first_percent"))
    if pct is not None and pct < MF_MIN_TRIGGER_PCT:
        return False
    if _super_weak({"main_net": main_net, "super_net": ev.get("super_net")}):
        return False
    if MF_PRIOR_DAYS > 0 and ev.get("prior_super_sum") is None:
        ok, _ = _prior_daily_inflow(conn, sym, day)
        if not ok:
            return False
    if _launch_profile_for(conn, sym, day, name) is None:
        return False
    return not _is_limit_up(sym, ev.get("first_percent"))


def _prior_trading_days(today: str, n: int) -> list[str]:
    """today 之前最近 n 个交易日（ISO 字符串，由近到远）。"""
    try:
        cursor = date.fromisoformat(today)
    except ValueError:
        return []
    out: list[str] = []
    guard = 0
    while len(out) < n and guard < 365:
        cursor -= timedelta(days=1)
        guard += 1
        if is_trading_day(cursor):
            out.append(cursor.isoformat())
    return out


def _prior_daily_inflow(conn: Any, symbol: str, today: str) -> tuple[bool, float | None]:
    """日级连续流入先验：前 `MF_PRIOR_DAYS` 个交易日超大单净额均 > 0 且数据齐全。

    返回 `(是否通过, 前 N 日超大单合计)`；`MF_PRIOR_DAYS<=0` 关闭时 `(True, 0.0)`。
    历史缺失按不满足处理，避免单日脉冲绕过先验。
    """
    if MF_PRIOR_DAYS <= 0:
        return True, 0.0
    days = _prior_trading_days(today, MF_PRIOR_DAYS)
    if len(days) < MF_PRIOR_DAYS:
        return False, None
    placeholders = ",".join("?" * len(days))
    try:
        rows = conn.execute(
            f"SELECT date, payload_json FROM market_extra_cache"  # noqa: S608 - 占位符拼装
            f" WHERE data_type='fund_flow' AND symbol=? AND date IN ({placeholders})",
            (symbol, *days),
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("主力异动历史资金流读取失败 %s: %s", symbol, e)
        return False, None
    vals: dict[str, float] = {}
    for day_raw, pj in rows:
        try:
            payload = json.loads(pj or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        sn = _num(payload.get("super_net"))
        if sn is not None:
            vals[str(day_raw)] = sn
    if len(vals) < len(days):
        return False, None
    values = [vals[d] for d in days]
    return all(v > 0 for v in values), sum(values)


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
    name = str(item.get("name") or "")
    if not _A_SHARE_RE.match(sym) or not _is_mainboard(sym, name) or is_st(name):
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


def _hydrate_prewatch(conn: Any, today: str) -> None:
    """同日重启从榜单日志恢复已见集合与当日前置提示。"""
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
            ev = _pre_event_from(item, str(stamp or ""))
            if ev is not None:
                prewatched[sym] = ev
    _state["pre_seen"] = seen
    _state["prewatched"] = prewatched


def _roll_state(conn: Any, today: str) -> None:
    """跨日重置进程内状态；同日重启从存档恢复当天事件（prev 基准不恢复）。"""
    if _state["date"] == today:
        return
    _state.clear()
    _state.update(_empty_state())
    _state["date"] = today
    loaded = load_events(conn, today)
    if loaded:
        kept: set[tuple[str, str]] = set()
        seen: set[str] = set()
        for e in loaded:
            sym = str(e.get("symbol") or "")
            stamp = str(e.get("first_time") or "")
            if not sym or not stamp or sym in seen or not _event_passes(conn, e, today):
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
                logger.warning("主力异动旧事件清理失败（不影响展示）: %s: %s", type(e).__name__, e)
    _attach_profiles(conn, _state["events"], today)
    _hydrate_prewatch(conn, today)


def _live_quotes() -> dict[str, dict[str, Any]]:
    """当轮横截面快照（创业板）；横截面关闭或本轮无快照时返回 {}。"""
    return crosssection.latest_quotes()


def _attach_profiles(conn: Any, events: Mapping[tuple[str, str], dict[str, Any]], today: str) -> None:
    """给当日事件补 T-1 启动画像（展示标注/排序用；不进存档列）。"""
    for ev in events.values():
        if ev.get("_profile_date") == today:
            continue
        sym = str(ev.get("symbol") or "")
        name = str(ev.get("name") or "")
        if not sym:
            continue
        mainboard = _is_mainboard(sym, name)
        limit_pct = None if mainboard else max(HOT_LIMIT_PCT_GEM - 0.2, 0.0)
        try:
            prof = mbl_launch_pool.symbol_profile(conn, sym, end=today, limit_pct=limit_pct)
        except EXTERNAL_FAILURES as e:
            logger.warning("主力异动画像补全失败 %s: %s", sym, e)
            prof = None
        ev["launch_profile"] = prof
        ev["_profile_date"] = today


def _new_event(
    sym: str,
    payload: Mapping[str, Any],
    delta: float,
    today: str,
    stamp: str,
    quote: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    q = quote or {}
    price = _first_pos(q.get("price"), payload.get("price"))
    percent = _first_num(q.get("percent"), payload.get("percent"))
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
        price = _first_pos(quote.get("price"), payload.get("price"))
        pct = _first_num(quote.get("percent"), payload.get("percent"))
        if price is None:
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


def _current_flow_warning() -> str:
    try:
        from scanner.market_extra import fund_flow_warning

        return fund_flow_warning()
    except EXTERNAL_FAILURES as e:
        logger.warning("主力异动读取 f62 健康状态失败: %s: %s", type(e).__name__, e)
        return ""


def _trigger_failure(payload: Mapping[str, Any], info: Mapping[str, Any] | None) -> str:
    diag = info or {}
    phase = str(diag.get("phase") or "")
    if phase == "baseline":
        return "等待下一档增量基准"
    if phase == "unchanged":
        return "本轮快照未更新"
    if phase == "gap":
        gap = _num(diag.get("gap"))
        mins = f"{gap / 60:.1f}分钟" if gap is not None and gap > 0 else "超时"
        return f"快照间隔{mins}，重设基准"
    delta = _num(diag.get("delta"))
    streak = int(diag.get("streak") or 0)
    reasons: list[str] = []
    if delta is None:
        reasons.append("无相邻增量")
    elif delta < MF_SURGE_MIN:
        reasons.append(f"Δ{_fmt_money_bare(delta)}<{MF_SURGE_MIN / 1e4:g}万")
        if streak < MF_CONFIRM_ROUNDS:
            reasons.append(f"连续档{streak}/{MF_CONFIRM_ROUNDS}")
    elif streak < MF_CONFIRM_ROUNDS:
        reasons.append(f"连续档{streak}/{MF_CONFIRM_ROUNDS}")
    else:
        float_cap = _num(payload.get("float_cap"))
        if float_cap is not None and float_cap > 0 and delta / float_cap < MF_MIN_DELTA_RATIO_CAP:
            reasons.append(f"占流通{delta / float_cap * 100:.2f}%<{MF_MIN_DELTA_RATIO_CAP * 100:g}%")
        amount = _num(payload.get("amount"))
        if amount is not None and amount > 0 and delta / amount < MF_MIN_DELTA_RATIO_AMOUNT:
            reasons.append(f"占额{delta / amount * 100:.2f}%<{MF_MIN_DELTA_RATIO_AMOUNT * 100:g}%")
    return "；".join(reasons) if reasons else "触发复核未通过（涨幅/涨停/日内位置）"


def _near_misses(
    conn: Any,
    snap: Mapping[str, tuple[dict[str, Any], float]],
    live: Mapping[str, Mapping[str, Any]],
    today: str,
    diag: Mapping[str, Mapping[str, Any]],
    seen: set[str],
) -> list[dict[str, Any]]:
    """本轮最接近通过的主板票及各自首个未通过原因（最多 MF_TOP_N 只）。"""
    rows: list[dict[str, Any]] = []
    for sym, (payload, _ts) in snap.items():
        name = str(payload.get("name") or sym)
        if is_st(name) or not _A_SHARE_RE.match(sym) or not _is_mainboard(sym, name):
            continue
        if sym in seen:
            continue
        net = _num(payload.get("main_net"))
        pct = _first_num(live.get(sym, {}).get("percent"), payload.get("percent"))
        super_ratio = _super_ratio(payload)
        progress = 0
        profile_matched = False
        if net is None:
            reason = "累计主力净额缺失"
        elif net <= MF_MIN_CUM_MAIN_NET:
            reason = f"累计主力净额≤0（{_fmt_money_bare(net)}）"
        else:
            progress += 1
            if _super_weak(payload):
                reason = (
                    f"超大单/主力{super_ratio * 100:.0f}%<{MF_FAKE_SUPER_RATIO * 100:g}%"
                    if super_ratio is not None
                    else "超大单占比不足"
                )
            else:
                progress += 1
                if pct is None:
                    reason = "涨幅缺失"
                elif pct < MF_MIN_TRIGGER_PCT:
                    reason = f"涨幅{_fmt_pct(pct)}<{MF_MIN_TRIGGER_PCT:g}%"
                else:
                    progress += 1
                    if _is_limit_up(sym, pct):
                        reason = f"涨幅{_fmt_pct(pct)}近涨停"
                    else:
                        progress += 1
                        prior_ok, _ = _prior_daily_inflow(conn, sym, today)
                        if not prior_ok:
                            reason = f"前{MF_PRIOR_DAYS}日超大单先验不足"
                        else:
                            progress += 1
                            if _launch_profile_for(conn, sym, today, name) is None:
                                reason = "启动画像外"
                            else:
                                progress += 1
                                profile_matched = True
                                reason = _trigger_failure(payload, diag.get(sym))
        rows.append(
            {
                "symbol": sym,
                "name": name,
                "pct": pct,
                "net": net,
                "super_ratio": super_ratio,
                "progress": progress,
                "reason": reason,
                "profile_matched": profile_matched,
            }
        )
    rows.sort(key=lambda r: (-int(r["progress"]), -(r["net"] or 0.0), str(r["symbol"])))
    return rows[:MF_TOP_N]


def observe(conn: Any, adapter: Any = None) -> None:
    """逐轮观察：东财 f62 相邻快照增量触发 → 刷新事件/次日处置 → 落库。"""
    if not MF_ENABLED or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    stamp = now.strftime("%H:%M:%S")
    _roll_state(conn, today)
    snap = _load_snapshot(conn, today)
    live = dict(_live_quotes())
    _state.update(
        {
            "time": stamp,
            "sample": len(snap),
            "near_misses": [],
            "flow_warning": _current_flow_warning(),
        }
    )
    _refresh_next_day(conn, adapter, today, stamp, snap, live)
    if not snap:
        return
    prev: dict[str, tuple[float, float]] = _state["prev"]
    streak: dict[str, int] = _state["streak"]
    events: dict[tuple[str, str], dict[str, Any]] = _state["events"]
    seen = {str(e.get("symbol") or "") for e in events.values()}
    diag: dict[str, dict[str, Any]] = {}
    candidates: list[tuple[str, dict[str, Any], float, float | None, dict[str, Any]]] = []
    for sym, (payload, updated_ts) in snap.items():
        name = str(payload.get("name") or "")
        if is_st(name) or not _A_SHARE_RE.match(sym) or not _is_mainboard(sym, name):
            continue
        net = _num(payload.get("main_net"))
        if net is None:
            continue
        base = prev.get(sym)
        if base is None:
            prev[sym] = (net, updated_ts)
            diag[sym] = {"phase": "baseline", "delta": None, "streak": 0}
            continue
        base_net, base_ts = base
        if updated_ts <= base_ts:
            diag[sym] = {"phase": "unchanged", "delta": None, "streak": streak.get(sym, 0)}
            continue
        gap = updated_ts - base_ts
        prev[sym] = (net, updated_ts)
        if gap > MF_MAX_DELTA_GAP_SEC:
            streak[sym] = 0
            diag[sym] = {"phase": "gap", "delta": None, "streak": 0, "gap": gap}
            continue
        delta = net - base_net
        streak[sym] = streak.get(sym, 0) + 1 if delta > 0 else 0
        diag[sym] = {"phase": "ok", "delta": delta, "streak": streak[sym]}
        if delta < MF_SURGE_MIN or streak[sym] < MF_CONFIRM_ROUNDS:
            continue
        if sym in seen:
            continue
        if net <= MF_MIN_CUM_MAIN_NET:
            continue
        if not _passes_relative(delta, payload):
            continue
        if _super_weak(payload):
            continue
        pct = _first_num(live.get(sym, {}).get("percent"), payload.get("percent"))
        if pct is None or pct < MF_MIN_TRIGGER_PCT:
            continue
        if _is_limit_up(sym, pct):
            continue
        prior_ok, prior_sum = _prior_daily_inflow(conn, sym, today)
        if not prior_ok:
            continue
        prof = _launch_profile_for(conn, sym, today, name)
        if prof is None:
            continue
        candidates.append((sym, payload, delta, prior_sum, prof))
    need_quotes = [c[0] for c in candidates if not (_first_pos(c[1].get("high")) and _first_pos(c[1].get("low")))]
    quotes = _fetch_quotes(need_quotes, adapter) if need_quotes else {}
    new_keys: list[tuple[str, str]] = []
    for sym, payload, delta, prior_sum, prof in candidates:
        raw_q = quotes.get(sym) or {}
        lv = live.get(sym) or {}
        price = _first_pos(raw_q.get("current"), lv.get("price"), payload.get("price"))
        pct = _first_num(raw_q.get("percent"), lv.get("percent"), payload.get("percent"))
        if pct is None or pct < MF_MIN_TRIGGER_PCT:
            continue
        if _is_limit_up(sym, pct):
            continue
        high = _first_pos(raw_q.get("high"), payload.get("high"))
        low = _first_pos(raw_q.get("low"), payload.get("low"))
        pos = (price - low) / (high - low) * 100.0 if price and high and low and high > low else None
        if pos is not None and pos >= MF_MAX_INTRADAY_POS:
            continue
        key = (sym, stamp)
        ev = _new_event(sym, payload, delta, today, stamp, {"price": price, "percent": pct})
        ev["intraday_pos"] = round(pos, 2) if pos is not None else None
        ev["prior_super_sum"] = prior_sum
        today_super = _num(payload.get("super_net"))
        ev["super_sum_3d"] = today_super + prior_sum if today_super is not None and prior_sum is not None else None
        ev["launch_profile"] = prof
        ev["_profile_date"] = today
        events[key] = ev
        if price is not None:
            live[sym] = {"price": price, "percent": pct}
        seen.add(sym)
        new_keys.append(key)
    _state["near_misses"] = _near_misses(conn, snap, live, today, diag, seen)
    _refresh_events(events, live, snap, today, stamp)
    _attach_profiles(conn, events, today)
    if MF_PERSIST and events:
        try:
            _persist_events(conn, today, list(events.values()), f"{today} {stamp}")
        except EXTERNAL_FAILURES as e:
            logger.warning("主力异动存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)
    _state.update({"time": stamp, "new_keys": new_keys})


# ── 次日处置 ──


def _prev_trading_day(d: date) -> date:
    cursor = d - timedelta(days=1)
    guard = 0
    while not is_trading_day(cursor) and guard < 365:
        cursor -= timedelta(days=1)
        guard += 1
    return cursor


def _fetch_quotes(symbols: list[str], adapter: Any) -> dict[str, dict]:
    """次日行情：优先批行情接口（含 open/high/last_close）；无 adapter/失败返回 {}。"""
    if adapter is None or not symbols:
        return {}
    fetch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch is None:
        return {}
    try:
        return fetch(sorted(symbols)) or {}
    except EXTERNAL_FAILURES as e:
        logger.warning("昨日信号次日行情补全失败（回落快照）: %s: %s", type(e).__name__, e)
        return {}


def _limit_up_hit(symbol: str, prev_close: float | None, price: float | None) -> bool:
    """判定时刻现价是否在涨停价（强势涨停）。"""
    if prev_close is None or prev_close <= 0 or price is None or price <= 0:
        return False
    up, _ = limit_prices(prev_close, symbol)
    return up > 0 and round(price, 2) >= round(up, 2)


def _next_day_row(
    ev: Mapping[str, Any],
    quote: Mapping[str, Any],
    live_quote: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    today: str,
    stamp: str,
    due: bool,
    decided: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """单条昨日信号的次日处置读数（纯函数）。due=已到判定时刻；decided=当日已固定判定。"""
    sym = str(ev.get("symbol") or "")
    first_price = _num(ev.get("first_price"))
    price = _first_pos(quote.get("current"), live_quote.get("price"), payload.get("price"), ev.get("last_price"))
    pct = _first_num(quote.get("percent"), live_quote.get("percent"), payload.get("percent"))
    open_px = _first_pos(quote.get("open"))
    high = _first_pos(quote.get("high"), live_quote.get("high"))
    prev_close = _first_pos(quote.get("last_close"), payload.get("prev_close"), ev.get("last_price"))
    gap_pct = (open_px / prev_close - 1.0) * 100.0 if open_px and prev_close and prev_close > 0 else None
    since_signal = (price / first_price - 1.0) * 100.0 if price and first_price and first_price > 0 else None
    high_ret = (high / first_price - 1.0) * 100.0 if high and first_price and first_price > 0 else None
    if price is None or pct is None:
        strength = "—"
    elif pct >= MF_NEXT_STRONG_PCT:
        strength = "强"
    elif pct >= 0:
        strength = "中"
    else:
        strength = "弱"
    if decided is not None:
        hint = str(decided.get("hint") or "待判")
        hint_price = _num(decided.get("hint_price"))
        hint_at = str(decided.get("hint_at") or "")
    elif due and price is not None and prev_close is not None and prev_close > 0:
        hint = "持有" if _limit_up_hit(sym, prev_close, price) else "离场"
        hint_price = price
        hint_at = f"{today} {stamp}"
    else:
        hint, hint_price, hint_at = "待判", None, ""
    return {
        "symbol": sym,
        "name": str(ev.get("name") or sym),
        "first_time": str(ev.get("first_time") or ""),
        "first_price": first_price,
        "prev_close": prev_close,
        "gap_pct": gap_pct,
        "price": price,
        "pct": pct,
        "high_ret": high_ret,
        "since_signal": since_signal,
        "strength": strength,
        "hint": hint,
        "hint_price": hint_price,
        "hint_at": hint_at,
    }


def _refresh_next_day(
    conn: Any,
    adapter: Any,
    today: str,
    stamp: str,
    snap: Mapping[str, tuple[dict[str, Any], float]],
    live: Mapping[str, Mapping[str, Any]],
) -> None:
    """读取上一交易日信号，到判定时刻按「涨停持有/否则离场」固定判定并回写。"""
    try:
        prev_date = _prev_trading_day(date.fromisoformat(today)).isoformat()
    except ValueError:
        return
    events = load_events(conn, prev_date) or []
    events = [e for e in events if _event_passes(conn, e, prev_date)]
    if not events:
        _state["next"] = {"date": today, "signal_date": prev_date, "time": stamp, "rows": []}
        return
    symbols = [str(e.get("symbol") or "") for e in events if e.get("symbol")]
    quotes = _fetch_quotes(symbols, adapter)
    due = stamp[:5] >= MF_NEXT_DECISION_TIME
    rows: list[dict[str, Any]] = []
    updates: list[tuple[Any, ...]] = []
    for ev in events:
        sym = str(ev.get("symbol") or "")
        quote = quotes.get(sym) or {}
        live_quote = live.get(sym) or {}
        payload = (snap.get(sym) or ({}, 0.0))[0]
        hint_at_prev = str(ev.get("hint_at") or "")
        decided = None
        if hint_at_prev.startswith(today) and ev.get("hint") in ("持有", "离场"):
            decided = {"hint": ev["hint"], "hint_price": ev.get("hint_price"), "hint_at": hint_at_prev}
        row = _next_day_row(ev, quote, live_quote, payload, today=today, stamp=stamp, due=due, decided=decided)
        rows.append(row)
        if decided is None and row["hint"] in ("持有", "离场"):
            rule = f"{MF_NEXT_DECISION_TIME}涨停持有" if row["hint"] == "持有" else f"{MF_NEXT_DECISION_TIME}未涨停离场"
            exit_price = row["hint_price"] if row["hint"] == "离场" else None
            first_price = _num(ev.get("first_price"))
            exit_ret = (
                round((exit_price / first_price - 1.0) * 100.0, 4)
                if exit_price is not None and first_price and first_price > 0
                else None
            )
            updates.append(
                (
                    row["hint"],
                    row["hint_price"],
                    row["hint_at"],
                    rule,
                    exit_price,
                    exit_ret,
                    prev_date,
                    sym,
                    str(ev.get("first_time") or ""),
                )
            )
            ev["hint"] = row["hint"]
            ev["hint_price"] = row["hint_price"]
            ev["hint_at"] = row["hint_at"]
    if MF_PERSIST and updates:
        try:
            conn.executemany(
                "UPDATE main_force_surge SET hint=?, hint_price=?, hint_at=?, exit_rule=?, exit_price=?, exit_ret_pct=?"
                " WHERE date=? AND symbol=? AND first_time=?",
                updates,
            )
            conn.commit()
        except EXTERNAL_FAILURES as e:
            logger.warning("次日处置提示写回失败（不影响展示）: %s: %s", type(e).__name__, e)
    _state["next"] = {"date": today, "signal_date": prev_date, "time": stamp, "rows": rows}


def backfill_outcomes(conn: Any, today: str | None = None) -> int:
    """次日 bar 定稿后回填次日 OHLC / 涨跌幅，返回更新行数。

    三防呆（与横截面/榜外同源，缺一即错标签永久冻结）：
      ① 信号日必须早于 today；
      ② nxt 必须是信号日紧邻的下一交易日（中间不得夹已登记交易日）；
      ③ nxt 必须早于 today（K 线池末根可能是当日盘中 bar）。
    只写 next_* 与 outcome_at；exit_rule/exit_price/exit_ret_pct 保留盘中 10:00 判定结果。
    """
    today = today or now_beijing().date().isoformat()
    try:
        rows = conn.execute(
            "SELECT date, symbol, first_time, name, delta, main_net, first_percent,"
            " first_price, last_price, float_cap, amount, super_net, prior_super_sum"
            " FROM main_force_surge"
            " WHERE outcome_at IS NULL AND date < ?",
            (today,),
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("主力异动结果回填查询失败: %s", e)
        return 0
    if not rows:
        return 0
    from scanner.offboard_watch import _next_bar_is_next_session  # 惰性导入，避免重量级依赖

    filled = 0
    now_iso = now_beijing().isoformat(timespec="seconds")
    for (
        d,
        sym,
        first_time,
        name,
        delta,
        main_net,
        first_percent,
        _first_price,
        last_price,
        float_cap,
        amount,
        super_net,
        prior_super_sum,
    ) in rows:
        d = str(d)
        sym = str(sym)
        if not _event_passes(
            conn,
            {
                "symbol": sym,
                "name": name,
                "delta": delta,
                "main_net": main_net,
                "first_percent": first_percent,
                "float_cap": float_cap,
                "amount": amount,
                "super_net": super_net,
                "prior_super_sum": prior_super_sum,
            },
            d,
        ):
            continue
        try:
            nxt_dt = nth_trading_day_after(date.fromisoformat(d), 1)
        except ValueError:
            continue
        if nxt_dt is None:
            continue
        nxt = nxt_dt.isoformat()
        if nxt >= today or not _next_bar_is_next_session(d, nxt):
            continue
        try:
            bars = conn.execute(
                "SELECT date, open, high, low, close FROM daily_kline WHERE symbol=? AND date IN (?,?)",
                (sym, d, nxt),
            ).fetchall()
        except sqlite3.Error as e:
            logger.warning("主力异动结果回填读 K 线失败 %s %s: %s", d, sym, e)
            continue
        by_date = {str(b[0]): b for b in bars}
        b1 = by_date.get(nxt)
        if b1 is None:
            continue
        b0 = by_date.get(d)
        prev_close = _num(b0[4]) if b0 is not None else _num(last_price)
        if prev_close is None or prev_close <= 0:
            continue
        o, h, low, c = (_num(b1[1]), _num(b1[2]), _num(b1[3]), _num(b1[4]))
        if not (o and h and low and c and o > 0 and h > 0 and low > 0 and c > 0):
            continue
        open_pct = round((o / prev_close - 1.0) * 100.0, 4)
        high_pct = round((h / prev_close - 1.0) * 100.0, 4)
        close_pct = round((c / prev_close - 1.0) * 100.0, 4)
        try:
            conn.execute(
                "UPDATE main_force_surge SET next_date=?, next_open=?, next_high=?, next_low=?, next_close=?,"
                " next_open_pct=?, next_high_pct=?, next_close_pct=?, outcome_at=?"
                " WHERE date=? AND symbol=? AND first_time=?",
                (
                    nxt,
                    o,
                    h,
                    low,
                    c,
                    open_pct,
                    high_pct,
                    close_pct,
                    now_iso,
                    d,
                    sym,
                    str(first_time),
                ),
            )
            filled += 1
        except EXTERNAL_FAILURES as e:
            logger.warning("主力异动结果回填写入失败 %s %s: %s", d, sym, e)
    if filled:
        try:
            conn.commit()
        except EXTERNAL_FAILURES as e:
            logger.warning("主力异动结果回填提交失败: %s", e)
    return filled


# ── 展示 ──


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


def _ratio_pct(part: Any, whole: Any) -> str:
    p = _num(part)
    w = _num(whole)
    if p is None or w is None or w <= 0:
        return "—"
    return f"{p / w * 100.0:.2f}%"


def _visible_rows() -> list[dict[str, Any]]:
    """当日触发清单：新触发置顶，其次按触发时刻倒序；前置默认仅作附注。"""
    today = str(_state.get("date") or "")
    new_keys = {(str(k[0]), str(k[1])) for k in _state["new_keys"]}
    new_pre: set[str] = _state["new_pre"]
    prewatched: dict[str, dict[str, Any]] = _state["prewatched"]
    rows: list[dict[str, Any]] = []
    fund_syms: set[str] = set()
    for ev in _state["events"].values():
        sym = str(ev.get("symbol") or "")
        stamp = str(ev.get("first_time") or "")
        ts = _parse_ts(f"{today} {stamp}") or 0.0
        fund_syms.add(sym)
        rows.append(
            {
                "kind": "资金",
                "time": stamp,
                "sort_ts": ts,
                "symbol": sym,
                "ev": ev,
                "pre": prewatched.get(sym),
                "new": (sym, stamp) in new_keys,
                "profile_matched": bool(
                    isinstance(ev.get("launch_profile"), Mapping) and ev["launch_profile"].get("matched")
                ),
            }
        )
    if MF_SHOW_PREWATCH:
        for sym, pre in prewatched.items():
            if sym in fund_syms:
                continue
            stamp = str(pre.get("first_time") or "")
            ts = _parse_ts(f"{today} {stamp}") or 0.0
            rows.append(
                {
                    "kind": "前置",
                    "time": stamp,
                    "sort_ts": ts,
                    "symbol": sym,
                    "pre": pre,
                    "new": sym in new_pre,
                    "profile_matched": False,
                }
            )
    rows.sort(
        key=lambda r: (
            0 if r.get("profile_matched") else 1,
            0 if r["new"] else 1,
            -r["sort_ts"],
            r["symbol"],
        )
    )
    return rows


def _super_ratio(ev: Mapping[str, Any]) -> float | None:
    """超大单净额 / 主力净额；主力净额非正或缺字段时返回 None。"""
    main_net = _num(ev.get("main_net"))
    super_net = _num(ev.get("super_net"))
    if main_net is None or main_net <= 0 or super_net is None:
        return None
    return super_net / main_net


def _cum_main_net(ev: Mapping[str, Any]) -> float | None:
    """事件触发时的累计主力净额（东财 f62，与 delta 同源）。"""
    return _num(ev.get("main_net"))


def _follow_net_delta(ev: Mapping[str, Any]) -> float | None:
    """首次异动后的累计主力净额变化（正 = 继续流入，负 = 回吐/流出）。"""
    first = _num(ev.get("main_net"))
    last = _num(ev.get("last_main_net"))
    if first is None or last is None:
        return None
    return last - first


def _cap_text(cap: float | None) -> str:
    if cap is None or cap <= 0:
        return "流通—"
    if MF_MID_CAP_MIN <= cap <= MF_MID_CAP_MAX:
        tier = "50-120亿"
    elif cap < MF_MID_CAP_MIN:
        tier = "<50亿"
    else:
        tier = ">120亿"
    return f"流通{cap / 1e8:.0f}亿·{tier}"


def _super3_text(v: float | None) -> str:
    if v is None:
        return "3日超大单—"
    if MF_SUPER_SUM_LOW <= v <= MF_SUPER_SUM_HIGH:
        tier = "0.5-2亿"
    elif v < MF_SUPER_SUM_LOW:
        tier = "<0.5亿"
    else:
        tier = ">2亿"
    return f"3日超大单{v / 1e8:+.2f}亿·{tier}"


def _pre_label(pre: Mapping[str, Any] | None) -> str:
    if not pre or not pre.get("first_time"):
        return ""
    rank = pre.get("rank")
    rank_txt = f"榜{int(rank)}" if rank is not None else "榜—"
    return (
        f" | 前置 {pre.get('first_time') or '—'} {_fmt_pct(pre.get('percent'))}"
        f" {rank_txt} 跃升+{_num(pre.get('rank_change')) or 0:.0f}"
    )


def _profile_annotation(ev: Mapping[str, Any]) -> str:
    sym = str(ev.get("symbol") or "")
    name = str(ev.get("name") or "")
    if not _is_mainboard(sym, name):
        return " | 创业板·画像参考"
    prof = ev.get("launch_profile")
    if not isinstance(prof, Mapping):
        return " | 画像—"
    matched = "画像内" if prof.get("matched") else "画像外"
    ret20 = _num(prof.get("ret20"))
    ma20 = _num(prof.get("ma20_dev"))
    parts = [matched]
    if ret20 is not None:
        parts.append(f"前20日{ret20 * 100:+.1f}%")
    if ma20 is not None:
        parts.append(f"MA20{ma20 * 100:+.1f}%")
    parts.append(f"形态{prof.get('form') or '?'} 涨停{int(prof.get('zt10') or 0)}日")
    return " | " + " ".join(parts)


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
    super_ratio = _super_ratio(ev)
    super_txt = f"{super_ratio * 100:+.0f}%" if super_ratio is not None else "—"
    vol_ratio = _num(ev.get("vol_ratio"))
    vol_txt = f"{vol_ratio:.2f}" if vol_ratio is not None else "—"
    flag_txt = " ⚠高量比" if vol_ratio is not None and vol_ratio >= MF_FAKE_VOL_RATIO else ""
    pos = _num(ev.get("intraday_pos"))
    pos_txt = f"位置{pos:.0f}%" if pos is not None else "位置—"
    return (
        f"    {idx}. {mark} {ev.get('first_time') or '—'} {sym} {label}"
        f" {price_txt} {_fmt_pct(ev.get('last_percent'))}{_pre_label(pre)}"
        f" | Δ{_fmt_money_bare(_num(ev.get('delta')))}"
        f" 占流通{_ratio_pct(ev.get('delta'), ev.get('float_cap'))}"
        f" 占额{_ratio_pct(ev.get('delta'), ev.get('amount'))}"
        f" 累计{_fmt_money_bare(_cum_main_net(ev))}"
        f" 后续{_fmt_money_bare(_follow_net_delta(ev))}"
        f" 超大单{super_txt} 量比{vol_txt}"
        f" | {_cap_text(_num(ev.get('float_cap')))}"
        f" {_super3_text(_num(ev.get('super_sum_3d')))} {pos_txt}"
        f" | 信号后 {_ret_pct(ev.get('last_price'), ev.get('first_price'))}"
        f" 最高 {_ret_pct(ev.get('peak_price'), ev.get('first_price'))}{flag_txt}"
        f"{_profile_annotation(ev)}"
    )


def state_time() -> str:
    return str(_state.get("time") or "")


def summary_text() -> str:
    if not _state.get("time"):
        return ""
    rows = _visible_rows()
    new_count = sum(1 for r in rows if r["new"])
    return (
        f"主力异动 触发 {len(_state['events'])} 只 · 新触发 {new_count} 只 · 样本 {int(_state.get('sample') or 0)} 只"
    )


def _near_miss_line(idx: int, row: Mapping[str, Any]) -> str:
    sym = str(row.get("symbol") or "")
    name = str(row.get("name") or sym)
    pct = _fmt_pct(row.get("pct"))
    net = _fmt_money_bare(_num(row.get("net")))
    ratio = _num(row.get("super_ratio"))
    super_txt = f" 超大单{ratio * 100:+.0f}%" if ratio is not None else ""
    tag = " 画像内" if row.get("profile_matched") else ""
    return f"    {idx}. {sym} {name} {pct} 累计{net}{super_txt}{tag} | 未通过：{row.get('reason') or '—'}"


def _near_miss_lines() -> list[str]:
    rows = _state.get("near_misses") or []
    if not rows:
        if int(_state.get("sample") or 0) > 0:
            return ["    本轮无主板非ST票"]
        return ["    本轮快照为空（f62 未取到或未刷新）"]
    lines = [f"    本轮未通过（最接近 {len(rows)} 只）："]
    for i, row in enumerate(rows[:MF_TOP_N], 1):
        lines.append(_near_miss_line(i, row))
    return lines


def _flow_warning_line() -> str:
    warning = str(_state.get("flow_warning") or "").strip()
    return f"    [!] {warning}" if warning else ""


def format_terminal_section() -> str:
    """合并区内的主力异动子段（`—` 起头，不含 `◆` 标题）。"""
    if not MF_ENABLED or not _state.get("time"):
        return ""
    rows = _visible_rows()
    new_count = sum(1 for r in rows if r["new"])
    lines = [
        f"  — 主力异动（f62 增量）· {_state['time']} | 今日触发 {len(_state['events'])} 只"
        f" · 本轮新触发 {new_count} 只 · 样本 {int(_state.get('sample') or 0)} 只"
        f" · 主板·启动画像内 · Δ≥{MF_SURGE_MIN / 1e4:g}万"
        f" 且占流通≥{MF_MIN_DELTA_RATIO_CAP * 100:g}% 占额≥{MF_MIN_DELTA_RATIO_AMOUNT * 100:g}%"
        f" · 剔近涨停(≥{HOT_LIMIT_PCT_MAIN * MF_LIMIT_UP_NEAR:g}%/{HOT_LIMIT_PCT_GEM * MF_LIMIT_UP_NEAR:g}%)"
        f" · 涨幅≥{MF_MIN_TRIGGER_PCT:g}% · 累计主力净额>0 · 连续{MF_PRIOR_DAYS}日前超大单>0"
        f" · 连续{MF_CONFIRM_ROUNDS}档正增量 · 位置<{MF_MAX_INTRADAY_POS:g}% · 同票一行"
    ]
    warning = _flow_warning_line()
    if warning:
        lines.append(warning)
    if not rows:
        lines.extend(_near_miss_lines())
        return "\n".join(lines)
    lines.append(
        "    ★本轮新触发；Δ=东财 f62 主力净额相邻快照增量；累计/后续=累计主力净额；"
        "超大单=超大单/主力（仅标注）；信号后/最高相对触发价；画像内/外=T-1启动画像"
    )
    for i, row in enumerate(rows[:MF_TOP_N], 1):
        lines.append(_row_line(i, row))
    if len(rows) > MF_TOP_N:
        lines.append(f"    （展示前 {MF_TOP_N}，共 {len(rows)} 只）")
    return "\n".join(lines)


def format_terminal_block() -> str:
    """兼容旧调用：返回合并区内的主力异动子段（无独立 ◆ 标题）。"""
    return format_terminal_section()


def format_main_block() -> str:
    """终端主区：有事件给触发行，无事件给最接近通过的具体票与原因。"""
    if not MF_ENABLED or not _state.get("time"):
        return ""
    rows = _visible_rows()
    nxt = _state.get("next") or {}
    nxt_rows = nxt.get("rows") or []
    events_n = len(_state.get("events") or {})
    lines: list[str] = []
    if events_n:
        new_count = sum(1 for r in rows if r["new"])
        lines.append(
            f"◆ 主力异动 · {_state['time']} | 今日触发 {events_n} 只"
            f" · 本轮新触发 {new_count} 只 · 样本 {int(_state.get('sample') or 0)} 只"
        )
    else:
        lines.append(f"◆ 主力异动 · {_state['time']} | 今日无触发 · 昨日信号 {len(nxt_rows)} 只")
    warning = _flow_warning_line()
    if warning:
        lines.append(warning)
    if not events_n:
        lines.extend(_near_miss_lines())
    if events_n and rows:
        lines.append(
            "    ★本轮新触发；Δ=东财 f62 主力净额相邻快照增量；累计/后续=累计主力净额；"
            "超大单=超大单/主力（仅标注）；信号后/最高相对触发价；画像内/外=T-1启动画像"
        )
        for i, row in enumerate(rows[:MF_TOP_N], 1):
            lines.append(_row_line(i, row))
        if len(rows) > MF_TOP_N:
            lines.append(f"    （展示前 {MF_TOP_N}，共 {len(rows)} 只）")
    if nxt_rows:
        lines.append(format_next_day_section())
    return "\n".join(lines)


def _fmt_opt_pct(v: Any) -> str:
    x = _num(v)
    return f"{x:+.2f}%" if x is not None else "—"


def format_next_day_section() -> str:
    """合并区内「昨日信号·次日处置」子段；无昨日信号返回空串。"""
    if not MF_ENABLED:
        return ""
    nxt = _state.get("next") or {}
    rows = nxt.get("rows") or []
    if not rows:
        return ""
    hold = sum(1 for r in rows if r["hint"] == "持有")
    exit_n = sum(1 for r in rows if r["hint"] == "离场")
    pending = sum(1 for r in rows if r["hint"] == "待判")
    lines = [
        f"  — 昨日信号·次日处置 · {nxt.get('time') or '—'} | 信号日 {nxt.get('signal_date') or '—'}"
        f" 共 {len(rows)} 只 · 持有 {hold} · 离场 {exit_n} · 待判 {pending}",
        f"    规则：次日 {MF_NEXT_DECISION_TIME} 仍在涨停价 → 持有，否则 → 离场（判定后当日固定）；"
        f"强度=当日涨幅(≥+{MF_NEXT_STRONG_PCT:g}%强 / 0~{MF_NEXT_STRONG_PCT:g}%中 / <0弱)",
    ]
    for i, r in enumerate(rows[:MF_TOP_N], 1):
        entry = _num(r.get("first_price"))
        entry_txt = f"{entry:.2f}" if entry is not None and entry > 0 else "—"
        prev_close = _num(r.get("prev_close"))
        prev_txt = f"{prev_close:.2f}" if prev_close is not None and prev_close > 0 else "—"
        hint = str(r.get("hint") or "待判")
        hint_price = _num(r.get("hint_price"))
        hint_at = str(r.get("hint_at") or "")
        hhmmss = hint_at[-8:] if len(hint_at) >= 8 else ""
        price_txt = f"@{hint_price:.2f}" if hint_price is not None else ""
        if hint == "持有":
            dec_txt = f"{hhmmss or MF_NEXT_DECISION_TIME} 涨停·持有{price_txt}"
        elif hint == "离场":
            dec_txt = f"{hhmmss or MF_NEXT_DECISION_TIME} 未涨停·离场{price_txt}"
        else:
            dec_txt = f"待{MF_NEXT_DECISION_TIME}判定"
        lines.append(
            f"    {i}. {r['symbol']} {r['name']} 昨触发 {r['first_time']}@{entry_txt}"
            f" | 昨收{prev_txt} 今开{_fmt_opt_pct(r.get('gap_pct'))} 现价{_fmt_opt_pct(r.get('pct'))}"
            f" 最高{_fmt_opt_pct(r.get('high_ret'))} | 信号后{_fmt_opt_pct(r.get('since_signal'))}"
            f" | 强度 {r['strength']} · {dec_txt}"
        )
    return "\n".join(lines)


def format_next_day_block() -> str:
    """兼容旧调用：返回合并区内的次日处置子段（无独立 ◆ 标题）。"""
    return format_next_day_section()
