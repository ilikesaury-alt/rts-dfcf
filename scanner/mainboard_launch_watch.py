"""主板连扳「启动点」观察区（2026-12-04 首版；2026-12-15 定稿：洗盘池单一候选源）。

口径（唯一，实证依据 docs/research/mbl-launch-startup-2026-12.md）：
  · 候选 = 洗盘池（`mbl_wash_pool`）：本地 `daily_kline` 全主板筛
    「T-2 ≤ -7% 且 -8% < T-1 ≤ +5% 且 形态 B/C」的票（判据① + 形态准入同源实现，
    见 `mbl_rules.setup_evidence`）；
  · 阶段：当日涨幅 ≥ 5% ⇒ 已启动（确认）；否则 ⇒ 待启动（结构成立·今日未拉升）；
  · 形态标签 A~G 仅展示（形态已参与准入：仅 B/C 入池）。

为什么只有洗盘池（2026-12-15，本地 40 样本日同口径复核）：
  · 洗盘池 B/C 44 只/天，当日涨停率 8.42%（全主板基准 2.08%），涨停后次日晋级率
    40.94%（基准 24.42%）；
  · 飙升榜主板票当日全部轮次并集 133.8 只/天，晋级率 26.59% ≈ 基准，且洗盘池候选
    仅 7% 当日出现在飙升榜 ⇒ 结构性滞后；
  · 涨停池近 5 日首板 183.8 只/天，晋级率 25.32% ≈ 基准，与判据①交集仅 ~7 只/天。
  ⇒ 后两者退出生产候选路径，数据缺失时输出 stale 告警，不改用其他样本口径。

数据：候选来自本地日线（盘后 `scripts/mbl_backfill_pool.py --all` 补齐，主循环盘后
自动跑）；盘中只读既有资金流快照刷新展示价/阶段（零新增请求，注册候选码以补齐快照）。

本模块只维护进程内状态：`observe()` 写入，`format_terminal_block()` / `snapshot_payload()`
读取。状态存全量命中，`MBL_TOP_N` 只在出口截断。

存档（m033）：`observe()` 把当轮命中写进 `mainboard_launch_hit`（首写冻结 + `last_*` 覆盖；
首写时缺失的 name/percent/price/main_net 后续轮次回填一次），供 `ai_digest --source mbl`
今日累计与离线回看。只服务观察，不写 recommendations / 不进飞书 / 不参与排序过门。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Mapping

from scanner import mbl_universe, mbl_wash_pool
from scanner.config import (
    MBL_CROSSSECTION_MAX,
    MBL_ENABLED,
    MBL_FLOW_SURGE_MIN,
    MBL_HEAT_DAYS,
    MBL_HEAT_LIMIT_UP_PCT,
    MBL_KEEP_DAYS,
    MBL_PERSIST,
    MBL_STAGE_PENDING,
    MBL_STAGE_STARTED,
    MBL_STARTED_MIN_PCT,
    MBL_TOP_N,
    MBL_WASH_FORMS,
    MBL_WASH_POOL_MAX,
    MBL_WASH_T1_MAX_PCT,
    MBL_WASH_T1_MIN_PCT,
    MBL_WASH_T2_MAX_PCT,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot
from scanner.market_extra import register_fund_flow_codes
from scanner.mbl_rules import (  # 单源在 mbl_rules；此处 re-export 供既有调用方
    MBL_FORM_LABELS,
    classify_form,
    form_label,
    stage_of,
)
from scanner.mbl_rules import (
    is_mainboard as _is_mainboard,
)
from scanner.mbl_rules import (
    wash_signal as detect_wash,
)
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

SOURCE_WASH = "洗盘池"
SOURCE_BIAOSHENG = "飙升榜"
SOURCE_LIMITUP = "涨停池"
SOURCE_CROSS = "横截面"
SOURCE_ORDER = (SOURCE_WASH, SOURCE_BIAOSHENG, SOURCE_LIMITUP, SOURCE_CROSS)
SOURCE_STALE = "洗盘池（数据未就绪）"

_STATE_KEYS: dict[str, Any] = {
    "date": "",
    "time": "",
    "rows": [],
    "sources": {},
    "forms": [],
    "candidates": 0,
    "checked": 0,
    "missing": 0,
    "source": "",
    "pool_total": 0,
    "truncated": 0,
    "stale": False,
    "flow_prev": {},
    "flow_alerts": {},
}
_state: dict[str, Any] = dict(_STATE_KEYS)


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def _fmt_money_bare(v: float | None) -> str:
    """金额（元）→ `+1.02亿` / `-753万` / `—`（不带前缀，终端与 AI 素材共用）。"""
    if v is None:
        return "—"
    sign = "+" if v > 0 else "-"
    mag = abs(v)
    return f"{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"{sign}{mag / 1e4:.0f}万"


def _fmt_money(v: float | None) -> str:
    """终端画像用：`主力+1.02亿` / `资金—`。"""
    if v is None:
        return "资金—"
    return f"主力{_fmt_money_bare(v)}"


def heat_profile(conn: Any, date: str, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """近 `MBL_HEAT_DAYS` 日人气画像，零新增请求：上榜天数 / 涨停天数 / 当日量比换手。

    全部读本地库；任一张表缺失或格式异常按空统计返回（fail-open），
    展示层的「—」表示数据不可得，不写 0。
    """
    syms = list(dict.fromkeys(str(s or "") for s in symbols if str(s or "")))
    out: dict[str, dict[str, Any]] = {
        s: {"board_days": set(), "limit_days": set(), "vol_ratio": None, "turnover": None}
        for s in syms
    }
    if not syms:
        return out
    marks = ",".join("?" for _ in syms)
    try:
        dates = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT date FROM daily_kline WHERE date<=? ORDER BY date DESC LIMIT ?",
                (date, MBL_HEAT_DAYS),
            ).fetchall()
        ]
    except sqlite3.Error:
        dates = []
    if dates:
        day_marks = ",".join("?" for _ in dates)
        try:
            snaps = conn.execute(
                f"SELECT date, symbol_snapshot FROM leaderboard_log WHERE date IN ({day_marks})",  # noqa: S608 - 占位符由 join("?") 生成
                dates,
            ).fetchall()
            for day, snap in snaps:
                for item in json.loads(snap or "[]"):
                    sym = str(item.get("symbol") or "") if isinstance(item, dict) else ""
                    if sym in out:
                        out[sym]["board_days"].add(str(day))
        except (sqlite3.Error, json.JSONDecodeError, TypeError):
            pass
        try:
            rows = conn.execute(
                f"SELECT symbol, date FROM daily_kline WHERE date IN ({day_marks}) "  # noqa: S608 - 占位符由 join("?") 生成
                f"AND symbol IN ({marks}) AND percent>=?",
                (*dates, *syms, MBL_HEAT_LIMIT_UP_PCT),
            ).fetchall()
            for sym, day in rows:
                out[str(sym)]["limit_days"].add(str(day))
        except sqlite3.Error:
            pass
    try:
        rows = conn.execute(
            f"SELECT symbol, payload_json FROM market_extra_cache "  # noqa: S608 - 占位符由 join("?") 生成
            f"WHERE data_type='fund_flow' AND date=? AND symbol IN ({marks})",
            (date, *syms),
        ).fetchall()
        for sym, payload in rows:
            stat = out.get(str(sym))
            if stat is None:
                continue
            parsed = json.loads(payload or "{}")
            if isinstance(parsed, dict):
                stat["vol_ratio"] = _num(parsed.get("vol_ratio"))
                stat["turnover"] = _num(parsed.get("turnover"))
    except (sqlite3.Error, json.JSONDecodeError, TypeError):
        pass
    return out


def _fmt_heat(stat: Mapping[str, Any]) -> str:
    """人气画像 → `榜2 涨停1 量比1.89 换手7.67%`（列名由终端/素材各自给出）。"""
    vol_ratio = stat.get("vol_ratio")
    turnover = stat.get("turnover")
    vr = f"{vol_ratio:.2f}" if isinstance(vol_ratio, (int, float)) else "—"
    to = f"{turnover:.2f}%" if isinstance(turnover, (int, float)) else "—"
    return (
        f"榜{len(stat.get('board_days') or ())} "
        f"涨停{len(stat.get('limit_days') or ())} 量比{vr} 换手{to}"
    )


def _update_flow_surges(rows: list[dict[str, Any]], stamp: str) -> None:
    """相邻 f62 快照的净额增量 ≥ 阈值即记一次资金异动（告警，不剔除候选）。

    `main_net` 是当日累计值，首轮没有上一轮基准 ⇒ 不报；同一票当日再达阈值
    覆盖旧告警，保证展示的是最近一次「刚刚有大资金进来」。
    """
    prev: dict[str, float] = _state["flow_prev"]
    alerts: dict[str, dict[str, Any]] = _state["flow_alerts"]
    for r in rows:
        symbol = str(r.get("symbol") or "")
        net = _num(r.get("main_net"))
        if not symbol or net is None:
            continue
        base = prev.get(symbol)
        if base is not None and net - base >= MBL_FLOW_SURGE_MIN:
            alert = {
                "symbol": symbol,
                "name": str(r.get("name") or symbol),
                "delta": net - base,
                "net": net,
                "at": stamp,
                "source": str(r.get("source") or SOURCE_WASH),
            }
            alerts[symbol] = alert
            r["flow_surge"] = alert["delta"]
            r["flow_surge_at"] = stamp
        prev[symbol] = net


def _fmt_flow_alert(a: Mapping[str, Any]) -> str:
    delta = _fmt_money_bare(_num(a.get("delta")))
    net = _fmt_money_bare(_num(a.get("net")))
    return (
        f"{a.get('symbol')} {a.get('name')} 增量{delta} "
        f"({a.get('at') or '—'}，累计{net}) · {a.get('source') or SOURCE_WASH}"
    )


def _form_histogram() -> str:
    rows = _unique_rows()
    counts: dict[str, int] = {}
    for f in list(_state.get("forms") or []) + [{"form": r.get("form")} for r in rows]:
        key = str(f.get("form") or "?")
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    return "形态分布 " + " ".join(f"{k}×{counts[k]}" for k in sorted(counts))


def _unique_rows() -> list[dict[str, Any]]:
    """同一票被多个源命中时只留首源（源顺序 = SOURCE_ORDER）。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in _state["rows"]:
        sym = str(r.get("symbol") or "")
        if sym and sym not in seen:
            seen.add(sym)
            out.append(r)
    return out


def _display_rows() -> list[dict[str, Any]]:
    """终端/面板展示用：去重后按资金流排序的前 `MBL_TOP_N` 只（截断只在出口做）。"""
    return _unique_rows()[:MBL_TOP_N]


def _wash_candidates(pool: Mapping[str, Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """洗盘池 → 候选行（按洗盘深度升序 + 代码截断到 MBL_WASH_POOL_MAX）。"""
    ordered = sorted(pool.items(), key=lambda kv: (kv[1].get("wash_pct") or 0.0, kv[0]))
    truncated = max(0, len(ordered) - MBL_WASH_POOL_MAX)
    rows: list[dict[str, Any]] = []
    for sym, info in ordered[:MBL_WASH_POOL_MAX]:
        rows.append({"symbol": sym, **dict(info)})
    return rows, truncated


def _row_from(candidate: Mapping[str, Any], quote: Mapping[str, Any], source: str) -> dict[str, Any]:
    symbol = str(candidate.get("symbol") or "")
    name = str(quote.get("name") or symbol)
    price = _num(quote.get("price"))
    pct = _num(quote.get("percent"))
    main_net = _num(quote.get("main_net"))
    form = str(candidate.get("form") or "?")
    profile = (
        f"洗盘后企稳·{candidate.get('wash_date')} {float(candidate.get('wash_pct') or 0.0):+.2f}% → "
        f"{candidate.get('settle_date')} {float(candidate.get('settle_pct') or 0.0):+.2f}%企稳·"
        f"{_fmt_money(main_net)}"
    )
    return {
        "symbol": symbol,
        "name": name,
        "source": source,
        "price": price,
        "percent": pct,
        "persist": 0,
        "profile": profile,
        "section": "洗盘后企稳",
        "stage": stage_of(pct),
        "form": form_label(form),
        "form_letter": form,
        "form_note": str(candidate.get("form_note") or ""),
        "main_net": main_net,
        "unready": False,
    }


def _fill_live_quotes(rows: list[dict[str, Any]], adapter: Any) -> None:
    """f62 当日快照未落库时，用雪球批量报价补齐展示字段。

    一次请求覆盖全部缺字段的命中票；整批失败保持原值，由 `unready` 标记交给展示层单列。
    """
    if not rows or adapter is None:
        return
    fetch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch is None:
        return
    targets = {
        str(r.get("symbol") or "")
        for r in rows
        if r.get("price") is None
        or r.get("percent") is None
        or not r.get("name")
        or r.get("name") == r.get("symbol")
    }
    targets.discard("")
    if not targets:
        return
    try:
        quotes = fetch(sorted(targets))
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点批量行情补齐失败: %s", e)
        return
    for r in rows:
        q = quotes.get(str(r.get("symbol") or "")) or {}
        if not isinstance(q, Mapping):
            continue
        if not r.get("name") or r.get("name") == r.get("symbol"):
            name = str(q.get("name") or "").strip()
            if name:
                r["name"] = name
        for src, dst in (("current", "price"), ("percent", "percent")):
            if r.get(dst) is None:
                value = _num(q.get(src))
                if value is not None:
                    r[dst] = value
        if r.get("percent") is not None:
            r["stage"] = stage_of(r["percent"])


def _persist_hits(conn: Any, date: str, rows: list[dict[str, Any]], stamp: str) -> None:
    """当轮命中行 → `mainboard_launch_hit`（观察存档，m033）。失败由调用方 fail-open。

    首写冻结 + `last_*` 覆盖；首写时缺失的名称/涨幅/价格/主力净额允许后续轮次补全一次
    （COALESCE，已有值不再改写），避免盘中首轮快照未覆盖洗盘票时冻结列永久为空。
    """
    stamp_full = f"{date} {stamp}"
    conn.executemany(
        "INSERT INTO mainboard_launch_hit("
        "date, symbol, name, round_time, first_stage, first_percent, price,"
        " form, form_note, profile, main_net,"
        " last_stage, last_percent, last_price, last_main_net, last_seen, updated_at, source,"
        " flow_surge, flow_surge_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(date, symbol) DO UPDATE SET"
        "  name=COALESCE(mainboard_launch_hit.name, excluded.name),"
        "  first_percent=COALESCE(mainboard_launch_hit.first_percent, excluded.first_percent),"
        "  price=COALESCE(mainboard_launch_hit.price, excluded.price),"
        "  main_net=COALESCE(mainboard_launch_hit.main_net, excluded.main_net),"
        "  profile=CASE WHEN mainboard_launch_hit.profile LIKE '%资金—%'"
        "   AND excluded.profile NOT LIKE '%资金—%' THEN excluded.profile"
        "   ELSE mainboard_launch_hit.profile END,"
        "  flow_surge=COALESCE(excluded.flow_surge, mainboard_launch_hit.flow_surge),"
        "  flow_surge_at=COALESCE(excluded.flow_surge_at, mainboard_launch_hit.flow_surge_at),"
        "  last_stage=excluded.last_stage, last_percent=excluded.last_percent,"
        "  last_price=excluded.last_price, last_main_net=excluded.last_main_net,"
        "  last_seen=excluded.last_seen, updated_at=excluded.updated_at",
        [
            (
                date,
                str(r.get("symbol") or ""),
                None if str(r.get("name") or "") in ("", str(r.get("symbol") or "")) else str(r.get("name")),
                stamp,
                str(r.get("stage") or ""),
                _num(r.get("percent")),
                _num(r.get("price")),
                str(r.get("form_letter") or ""),
                str(r.get("form_note") or ""),
                str(r.get("profile") or ""),
                _num(r.get("main_net")),
                str(r.get("stage") or ""),
                _num(r.get("percent")),
                _num(r.get("price")),
                _num(r.get("main_net")),
                stamp_full,
                stamp_full,
                str(r.get("source") or SOURCE_WASH),
                _num(r.get("flow_surge")),
                str(r.get("flow_surge_at") or "") or None,
            )
            for r in rows
            if r.get("symbol")
        ],
    )
    conn.execute(
        "DELETE FROM mainboard_launch_hit WHERE date NOT IN ("
        "SELECT DISTINCT date FROM mainboard_launch_hit ORDER BY date DESC LIMIT ?)",
        (MBL_KEEP_DAYS,),
    )
    conn.commit()


def load_hits(conn: Any, date: str) -> list[dict[str, Any]] | None:
    """当日**累计**进入过启动点的票（AI / 离线读侧，只读）。

    返回 `None` = 读不了（表未建/库异常），`[]` = 读了、当天无记录。
    行内形态字母已用 `MBL_FORM_LABELS` 单源还原。
    """
    try:
        rows = conn.execute(
            "SELECT symbol, name, round_time, first_stage, first_percent, price, form,"
            " form_note, profile, main_net, last_stage, last_percent, last_price,"
            " last_main_net, last_seen, source, flow_surge, flow_surge_at"
            " FROM mainboard_launch_hit WHERE date=? ORDER BY round_time, symbol",
            (date,),
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点存档不可读（m033 未应用？）: %s: %s", type(e).__name__, e)
        return None
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "symbol": r[0],
                "name": r[1] or r[0],
                "round_time": r[2] or "",
                "first_stage": r[3] or "",
                "first_percent": r[4],
                "price": r[5],
                "form": form_label(str(r[6] or "")),
                "form_note": r[7] or "",
                "profile": r[8] or "",
                "main_net": r[9],
                "last_stage": r[10] or "",
                "last_percent": r[11],
                "last_price": r[12],
                "last_main_net": r[13],
                "last_seen": r[14] or "",
                "source": r[15] or SOURCE_WASH,
                "flow_surge": r[16],
                "flow_surge_at": r[17] or "",
            }
        )
    return out


def _source_snapshot(
    conn: Any,
    name: str,
    items: Mapping[str, str],
    quotes: Mapping[str, Mapping[str, Any]],
    evidence: Mapping[str, Mapping[str, Any]] | None = None,
    truncated: int = 0,
    stale: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """一个候选源的当轮结果；`evidence=None` 时按同一套判据现筛。"""
    if stale:
        return {
            "source": name,
            "candidates": 0,
            "hits": 0,
            "rows": [],
            "stale": True,
            "truncated": 0,
            "note": note,
        }
    symbols = list(dict.fromkeys(items))
    try:
        register_fund_flow_codes(symbols)
    except EXTERNAL_FAILURES as e:
        logger.warning("%s 资金流码注册失败: %s: %s", name, type(e).__name__, e)
    ev = mbl_wash_pool.screen_candidates(conn, items, end=_state["date"]) if evidence is None else evidence
    rows = [_row_from({"symbol": sym, **dict(info)}, quotes.get(sym) or {}, name) for sym, info in ev.items()]
    rows.sort(key=lambda r: (-(r["main_net"] or 0), r["symbol"]))
    return {
        "source": name,
        "candidates": len(symbols),
        "hits": len(rows),
        "rows": rows,
        "stale": False,
        "truncated": truncated,
        "note": note,
    }


def _board_candidates(board_items: list[dict] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in board_items or []:
        sym = str(item.get("symbol") or "")
        if sym:
            out[sym] = str(item.get("name") or "")
    return out


def _cross_candidates(conn: Any, today: str) -> dict[str, str] | None:
    """横截面当日信号（按 persist 降序截断）；表不可读返回 None。"""
    try:
        rows = conn.execute(
            "SELECT symbol, name, MAX(persist) FROM crosssection_signal WHERE date=? "
            "GROUP BY symbol, name ORDER BY MAX(persist) DESC LIMIT ?",
            (today, MBL_CROSSSECTION_MAX),
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面候选源读取失败: %s: %s", type(e).__name__, e)
        return None
    return {str(r[0]): str(r[1] or "") for r in rows}


def observe(conn: Any, adapter: Any = None, board_items: list[dict] | None = None) -> None:
    """四源候选各过同一套判据，按源分节展示；盘中只刷新展示价/阶段。"""
    if not MBL_ENABLED or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    if _state["date"] != today:
        _state.update(_STATE_KEYS)
        # `_STATE_KEYS` 里的容器是模块级共享对象：按引用更新会让资金异动基准跨日残留。
        _state["flow_prev"] = {}
        _state["flow_alerts"] = {}
        _state["date"] = today
    stamp = now.strftime("%H:%M:%S")
    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    sources: dict[str, dict[str, Any]] = {}

    pool = mbl_wash_pool.wash_pool(conn)
    if pool is None:
        sources[SOURCE_WASH] = _source_snapshot(
            conn, SOURCE_WASH, {}, quotes, stale=True, note="洗盘池数据未就绪（主板日线未到 T-1）"
        )
    else:
        candidates, truncated = _wash_candidates(pool)
        evidence = {c["symbol"]: {k: v for k, v in c.items() if k != "symbol"} for c in candidates}
        sources[SOURCE_WASH] = _source_snapshot(
            conn,
            SOURCE_WASH,
            {c["symbol"]: "" for c in candidates},
            quotes,
            evidence=evidence,
            truncated=truncated,
        )

    sources[SOURCE_BIAOSHENG] = _source_snapshot(conn, SOURCE_BIAOSHENG, _board_candidates(board_items), quotes)

    try:
        mbl_universe.request_warmup()
        upool = mbl_universe.universe()
    except EXTERNAL_FAILURES as e:
        logger.warning("涨停池候选源读取失败: %s: %s", type(e).__name__, e)
        upool = None
    sources[SOURCE_LIMITUP] = (
        _source_snapshot(
            conn,
            SOURCE_LIMITUP,
            {sym: str(info.get("name") or "") for sym, info in upool.items()},
            quotes,
        )
        if upool is not None
        else _source_snapshot(conn, SOURCE_LIMITUP, {}, quotes, stale=True, note="涨停池未就绪（后台预热中/取数失败）")
    )

    cross = _cross_candidates(conn, today)
    sources[SOURCE_CROSS] = (
        _source_snapshot(conn, SOURCE_CROSS, cross, quotes)
        if cross is not None
        else _source_snapshot(conn, SOURCE_CROSS, {}, quotes, stale=True, note="横截面信号表不可读（本轮未核对）")
    )

    rows = [r for name in SOURCE_ORDER for r in sources.get(name, {}).get("rows", [])]
    _fill_live_quotes(rows, adapter)
    heat = heat_profile(conn, today, [str(r.get("symbol") or "") for r in rows])
    for r in rows:
        r["unready"] = r.get("price") is None or r.get("percent") is None
        r["heat"] = _fmt_heat(heat.get(str(r.get("symbol") or ""), {}))
    _update_flow_surges(rows, stamp)
    for r in rows:
        alert = _state["flow_alerts"].get(str(r.get("symbol") or ""))
        if alert:
            r["flow_surge"] = alert["delta"]
            r["flow_surge_at"] = alert["at"]
    rows.sort(
        key=lambda r: (
            -(_num(r.get("flow_surge")) or 0),
            -(_num(r.get("main_net")) or 0),
            str(r.get("symbol") or ""),
        )
    )
    wash = sources[SOURCE_WASH]
    _state.update(
        {
            "time": stamp,
            "rows": rows,
            "sources": sources,
            "forms": [],
            "checked": int(wash["candidates"]),
            "candidates": int(wash["candidates"]),
            "missing": 0,
            "source": wash["note"] or SOURCE_WASH,
            "pool_total": len(pool) if pool is not None else 0,
            "truncated": int(wash["truncated"]),
            "stale": bool(wash["stale"]),
        }
    )
    if MBL_PERSIST and rows:
        try:
            kept: set[str] = set()
            unique: list[dict[str, Any]] = []
            for r in rows:
                sym = str(r.get("symbol") or "")
                if sym and sym not in kept:
                    kept.add(sym)
                    unique.append(r)
            _persist_hits(conn, today, unique, stamp)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)


def note() -> str:
    """观察段口径说明（阈值全部从 config 派生，防手抄漂移）。"""
    forms = "/".join(MBL_WASH_FORMS)
    return (
        f"待启动 = 洗盘后企稳（T-2跌幅≤{MBL_WASH_T2_MAX_PCT:g}%且T-1>{MBL_WASH_T1_MIN_PCT:g}%"
        f"且≤{MBL_WASH_T1_MAX_PCT:g}%，形态仅{forms}，不看当日涨幅）；"
        f"已启动 = 当日涨幅≥{MBL_STARTED_MIN_PCT:g}%（确认）；"
        "形态标签7类仅展示；样本 四源（同一套判据·合并展示·行尾标来源），"
        f"展示前 {MBL_TOP_N} 只（异动增量降序，其次累计净额），观察段"
    )


def format_terminal_block() -> str:
    if not MBL_ENABLED or not _state.get("time"):
        return ""
    sources: dict[str, dict[str, Any]] = _state.get("sources") or {}
    wash = sources.get(SOURCE_WASH) or {}
    hits = len(_state["rows"])
    unique = len(_unique_rows())
    head = (
        f"◆ 主板连扳启动点 · {_state['time']} | 样本 洗盘池 "
        f"{_state.get('pool_total') or _state['candidates']} 只"
        f" · 核对 {_state['candidates']} 只 | 检查 {_state['checked']} 只 | 命中 {unique} 只"
    )
    if hits > unique:
        head += f"（跨源重复 {hits - unique} 次）"
    if _state.get("truncated"):
        head += f"（池超上限，另有 {_state['truncated']} 只未核对）"
    for name in SOURCE_ORDER:
        s = sources.get(name) or {}
        if name == SOURCE_WASH:
            continue
        head += f" · {name} 候选 {int(s.get('candidates') or 0)}/命中 {int(s.get('hits') or 0)}"
    if wash.get("stale"):
        head += " · ⚠ 洗盘池数据未就绪（主板日线未到 T-1）"

    lines = [head]
    unready_sources = [name for name in SOURCE_ORDER if (sources.get(name) or {}).get("stale")]
    if unready_sources:
        lines.append(f"  数据源未就绪：{'/'.join(unready_sources)}（本轮不产出，不换口径）")
    alerts = sorted(_state["flow_alerts"].values(), key=lambda a: str(a.get("at") or ""), reverse=True)
    if alerts:
        lines.append(f"  — 资金异动（相邻快照增量 ≥ {MBL_FLOW_SURGE_MIN / 1e4:g}万）")
        for i, a in enumerate(alerts, 1):
            lines.append(f"    {i}. {_fmt_flow_alert(a)}")
    all_rows = _unique_rows()
    rows = all_rows[:MBL_TOP_N]
    if not rows:
        lines.append("  命中 0 只 | 无符合洗盘后企稳（形态 B/C）的主板票")
    else:
        if len(all_rows) > MBL_TOP_N:
            lines.append(f"  （展示前 {MBL_TOP_N}，共 {len(all_rows)} 只）")
        ready = [r for r in rows if not r.get("unready")]
        for stage, label in (
            (MBL_STAGE_PENDING, "待启动（结构成立·今日未拉升）"),
            (MBL_STAGE_STARTED, "已启动（今日已拉升·确认）"),
        ):
            grouped = [r for r in ready if r.get("stage") == stage]
            if grouped:
                lines.append(f"  — {label}")
                for i, r in enumerate(grouped, 1):
                    lines.append(f"    {i}. {_row_line(r)}")
        unready = [r for r in rows if r.get("unready")]
        if unready:
            lines.append("  — 行情未就绪（批量报价未覆盖，不判阶段）")
            for i, r in enumerate(unready, 1):
                lines.append(f"    {i}. {_row_line(r)}")
    lines.append(f"  {note()}")
    hist = _form_histogram()
    if hist:
        lines.append(f"  {hist}")
    return "\n".join(lines)


def _row_line(r: Mapping[str, Any]) -> str:
    price = f"{r['price']:.2f}" if r.get("price") is not None else "—"
    pct = f"{r['percent']:+.2f}%" if r.get("percent") is not None else "—%"
    source = str(r.get("source") or SOURCE_WASH)
    symbol = str(r.get("symbol") or "")
    name = str(r.get("name") or "")
    label = name if name and name != symbol else "—"
    heat = f" · 人气 {r['heat']}" if r.get("heat") else ""
    return f"{symbol} {label} {price} {pct} | [{r.get('form') or '?'}] {r['profile']} · {source}{heat}"


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED:
        return {"enabled": False}
    rows = _display_rows()
    source_payload: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for name in SOURCE_ORDER:
        s = (_state.get("sources") or {}).get(name, {})
        shown: list[dict[str, Any]] = []
        for r in s.get("rows", []):
            sym = str(r.get("symbol") or "")
            if sym and sym in seen:
                continue
            if sym:
                seen.add(sym)
            shown.append(_signal_row(r))
        source_payload[name] = {
            "candidates": int(s.get("candidates") or 0),
            "hits": int(s.get("hits") or 0),
            "shown": len(shown),
            "rows": shown[:MBL_TOP_N],
            "stale": bool(s.get("stale")),
        }
    return {
        "enabled": True,
        "time": _state["time"],
        "checked": int(_state["checked"]),
        "candidates": int(_state["candidates"]),
        "hits": len(_unique_rows()),
        "source_hits": len(_state["rows"]),
        "missing": int(_state["missing"]),
        "stale": bool(_state.get("stale")),
        "sources": source_payload,
        "flow_surge": [dict(a) for a in _state["flow_alerts"].values()],
        "note": note(),
        "form_histogram": _form_histogram(),
        "pending": [r for r in rows if not r.get("unready") and r.get("stage") == MBL_STAGE_PENDING],
        "started": [r for r in rows if not r.get("unready") and r.get("stage") == MBL_STAGE_STARTED],
        "unready": [_signal_row(r) for r in rows if r.get("unready")],
        "rows": [_signal_row(r) for r in rows],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板复用横截面列（不新增前端 cell 定义），画像/分节由本模块单源给。"""
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "source": r.get("source"),
        "price": r.get("price"),
        "percent": r.get("percent"),
        "persist": r.get("persist") or 0,
        "unready": bool(r.get("unready")),
        "heat": r.get("heat") or "",
        "flow_surge": r.get("flow_surge"),
        "flow_surge_at": r.get("flow_surge_at") or "",
        "profile": r.get("profile"),
        "section": r.get("section"),
        "stage": r.get("stage"),
        "form": r.get("form"),
    }


__all__ = [
    "MBL_FORM_LABELS",
    "_is_mainboard",
    "classify_form",
    "detect_wash",
    "form_label",
    "stage_of",
    "format_terminal_block",
    "load_hits",
    "note",
    "observe",
    "snapshot_payload",
]
