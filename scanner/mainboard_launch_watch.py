"""主板连扳「启动点」观察区（四源并列观察层；不进推荐 / 飞书 / 排序）。

口径（实证依据 docs/research/mbl-launch-startup-2026-12.md）：
  · 四个候选源 —— 洗盘池 / 飙升榜 / 涨停池 / 横截面 —— 各过同一套判据
    （`mbl_rules.setup_evidence`：T-2 ≤ -7% ∧ -8% < T-1 ≤ +5% ∧ 形态 B/C ∧ 主板非 ST）；
  · 跨源去重：同一 symbol 取 `SOURCE_ORDER` 里最靠前的源（`洗盘池` 优先）；
  · 排序：资金异动增量（相邻 f62 快照增量 ≥ `MBL_FLOW_SURGE_MIN`）↓ → 主力净额 ↓ → 代码 ↑；
  · 阶段：当日涨幅 ≥ `MBL_STARTED_MIN_PCT` ⇒ 已启动，否则待启动；
    行情缺失（快照未覆盖且批量报价也未补齐）⇒ `unready`，不判阶段、单列；
  · 展示前 `MBL_TOP_N` 只；状态存全量命中，截断只在出口做。
  · 「当日进入过（已离池）」段：存档 `last_seen` 停更的票只读展示，不重判阶段、不重排。
    入口事实存在存档里，终端补一段让盘中短暂命中后掉出的票不被漏看。

为什么四源并列（2026-12-16 用户决策）：四个候选域各过同一套判据后合并，扩大召回；
互不排名、行尾标来源。洗盘池（`mbl_wash_pool`）是唯一「本地可得、盘中零网络」的源，
其余三源未就绪时它仍照常产出，未就绪的源在块头留痕、不换口径。

数据与失败纪律：
  · 洗盘池：本地 `daily_kline` 全主板筛选（盘后 `scripts/mbl_backfill_pool.py --all`
    自动补齐）；数据未到 T-1 ⇒ stale 告警；
  · 飙升榜：当轮榜单（`board_items`）；
  · 涨停池：`mbl_universe` 后台预热（THS 近 `MBL_UNIVERSE_DAYS` 日首板池）；
  · 横截面：本地 `crosssection_signal` 当日信号（按 persist 降序截断）；
  · 现价/涨幅：每轮用雪球批量报价覆盖，避免 `market_extra_cache` 的 5 分钟
    快照把已涨停票显示成旧涨幅；主力净额/量比/换手取 `market_extra_cache`
    当日 f62 快照（主循环每 5 分钟落库，观察区排在落库之后读新值）。观察区
    不额外请求东财：每轮小批请求会撞上 push2 家族 IP 限频，连主循环的全市场
    落库也一起停更（2026-12-18 九阳股份主力冻结 4.55亿）。主力净额只作画像，
    不设准入闸。

三出口同源：`format_terminal_block()`（终端）、`snapshot_payload()`（面板）与
`mainboard_launch_hit` 存档（AI / 离线）都投影自同一个 `_state`；面板列真源 `COLS_MBL`。

存档（m033，`MBL_PERSIST`）：每轮把**展示集**（`_display_rows()`，即终端屏幕上那几只）
写进 `mainboard_launch_hit`（首写冻结 + `last_*` 覆盖）。掉出展示的票行保留、`last_seen`
停在最后展示轮 ⇒ `last_seen` 最大的一批正是终端最近一轮，`ai_digest --source mbl`
按展示键复现终端顺序（`sources._resolve_mbl`）。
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
_SOURCE_RANK = {name: i for i, name in enumerate(SOURCE_ORDER)}

#: 面板列投影（`panel_serialize.cols_payload()` 下发 `cols.mbl`；前端 `cols.ts` 逐项同序）。
COLS_MBL: tuple[tuple[str, int, str], ...] = (
    ("#", 3, "r"),
    ("代码", 12, "l"),
    ("名称", 10, "l"),
    ("现价", 8, "r"),
    ("涨幅", 8, "r"),
    ("阶段", 8, "l"),
    ("形态", 12, "l"),
    ("画像", 52, "l"),
    ("来源", 8, "l"),
    ("人气", 30, "l"),
)


def _empty_state() -> dict[str, Any]:
    """每次重置都新建容器（共享 `_STATE_KEYS` 的引用型容器曾让资金异动基准跨日残留）。"""
    return {
        "date": "",
        "time": "",
        "rows": [],
        "sources": {},
        "source_hits": 0,
        "candidates": 0,
        "pool_total": 0,
        "truncated": 0,
        "stale": False,
        "source": "",
        "flow_prev": {},
        "flow_alerts": {},
        "departed": [],
    }


_state: dict[str, Any] = _empty_state()


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def _fmt_money_bare(v: float | None) -> str:
    """金额（元）→ `+1.02亿` / `-753万` / `—`（不带前缀，终端与 AI 素材共用）。"""
    if v is None:
        return "—"
    sign = "+" if v >= 0 else "-"
    mag = abs(v)
    return f"{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"{sign}{mag / 1e4:.0f}万"


def _fmt_money(v: float | None) -> str:
    """终端画像用：`主力+1.02亿` / `资金—`。"""
    if v is None:
        return "资金—"
    return f"主力{_fmt_money_bare(v)}"


def _fmt_price(v: Any) -> str:
    x = _num(v)
    return f"{x:.2f}" if x is not None else "—"


def _fmt_pct(v: Any) -> str:
    x = _num(v)
    return f"{x:+.2f}%" if x is not None else "—%"


def heat_profile(conn: Any, date: str, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """近 `MBL_HEAT_DAYS` 日人气画像，零新增请求：上榜天数 / 涨停天数 / 当日量比换手。

    全部读本地库；任一张表缺失或格式异常按空统计返回（fail-open），
    展示层的「—」表示数据不可得，不写 0。
    """
    syms = list(dict.fromkeys(str(s or "") for s in symbols if str(s or "")))
    out: dict[str, dict[str, Any]] = {
        s: {"board_days": set(), "limit_days": set(), "vol_ratio": None, "turnover": None} for s in syms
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
    return f"榜{len(stat.get('board_days') or ())} 涨停{len(stat.get('limit_days') or ())} 量比{vr} 换手{to}"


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


def _display_sort_key(r: Mapping[str, Any]) -> tuple[float, float, str]:
    """展示排序键：资金异动增量 ↓ → 主力净额 ↓ → 代码 ↑（改键须同步终端/面板/存档读侧）。"""
    return (
        -(_num(r.get("flow_surge")) or 0.0),
        -(_num(r.get("main_net")) or 0.0),
        str(r.get("symbol") or ""),
    )


def _dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """跨源去重：同一 symbol 取 `SOURCE_ORDER` 最靠前源的那行，再按展示键排序。"""
    chosen: dict[str, dict[str, Any]] = {}
    for r in rows:
        sym = str(r.get("symbol") or "")
        if not sym:
            continue
        cur = chosen.get(sym)
        if cur is None or _SOURCE_RANK.get(str(r.get("source") or ""), len(SOURCE_ORDER)) < _SOURCE_RANK.get(
            str(cur.get("source") or ""), len(SOURCE_ORDER)
        ):
            chosen[sym] = r
    return sorted(chosen.values(), key=_display_sort_key)


def _unique_rows() -> list[dict[str, Any]]:
    """去重后命中全量（已按展示键排序；`_state["rows"]` 本身即该集合）。"""
    return _dedupe_rows(list(_state["rows"]))


def _display_rows() -> list[dict[str, Any]]:
    """终端/面板/存档展示集：去重后前 `MBL_TOP_N` 只（截断只在出口做）。"""
    return _unique_rows()[:MBL_TOP_N]


def _form_histogram() -> str:
    counts: dict[str, int] = {}
    for r in _state["rows"]:
        key = str(r.get("form") or "?")
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    return "形态分布 " + " ".join(f"{k}×{counts[k]}" for k in sorted(counts))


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
        "profile": profile,
        "stage": stage_of(pct),
        "form": form_label(form),
        "form_letter": form,
        "form_note": str(candidate.get("form_note") or ""),
        "main_net": main_net,
        "unready": False,
        "heat": "",
    }


def _fill_live_quotes(rows: list[dict[str, Any]], adapter: Any) -> None:
    """雪球批量报价覆盖全部命中票的现价/涨幅，并重判阶段（一次请求）。

    f62 快照冻结在 5 分钟前，已涨停票会被读成旧涨幅，报价到即无条件覆盖。
    整批失败保持原值，由 `unready` 标记交给展示层单列。
    """
    if not rows or adapter is None:
        return
    fetch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch is None:
        return
    targets = {str(r.get("symbol") or "") for r in rows}
    targets.discard("")
    if not targets:
        return
    try:
        quotes = fetch(sorted(targets))
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点批量行情覆盖失败: %s", e)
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
            value = _num(q.get(src))
            if value is not None:
                r[dst] = value
        # 换手率随批量报价同返，零新增请求；f62 快照不可用时用它补人气画像。
        turnover = _num(q.get("turnover_rate"))
        if turnover is not None:
            r["turnover_live"] = turnover
        if r.get("percent") is not None:
            r["stage"] = stage_of(r["percent"])


def _fill_live_detail(rows: list[dict[str, Any]], adapter: Any) -> None:
    """仅给展示前 N 票补雪球 detail 量比（1 请求/票），f62 快照不可用时顶上。"""
    fetch = getattr(adapter, "fetch_hot_quote_detail", None)
    if fetch is None:
        return
    for r in _dedupe_rows(rows)[:MBL_TOP_N]:
        symbol = str(r.get("symbol") or "")
        if not symbol:
            continue
        try:
            detail = fetch(symbol)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点 detail 补全失败 %s: %s", symbol, e)
            continue
        if not detail:
            continue
        value = _num(detail.get("volume_ratio"))
        if value is not None:
            r["vol_ratio_live"] = value


def _persist_hits(conn: Any, date: str, rows: list[dict[str, Any]], stamp: str) -> None:
    """当轮展示集 → `mainboard_launch_hit`（观察存档，m033）。失败由调用方 fail-open。

    首写冻结 + `last_*` 覆盖；首写时缺失的名称/涨幅/价格/主力净额允许后续轮次补全一次
    （COALESCE，已有值不再改写）。只写展示集 ⇒ `last_seen` 最大的一批即终端最近一轮。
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
    """当日**累计**进入过展示集的票（AI / 离线读侧，只读）。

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


def _departed_rows(conn: Any, date: str, stamp: str, current_symbols: set[str]) -> list[dict[str, Any]]:
    """当日进入过展示集、当前已离池的票（只读存档，展示层用）。

    存档每轮刷新展示集的 `last_seen`；停更且不在当前展示集的票即「进过又出去」。
    当前展示集整体排除，兼容 `MBL_PERSIST=0` 时存档 last_seen 未刷新的情形。
    """
    hits = load_hits(conn, date)
    if not hits:
        return []
    stamp_full = f"{date} {stamp}"
    out = [
        h
        for h in hits
        if str(h.get("symbol") or "") not in current_symbols
        and str(h.get("last_seen") or "") != stamp_full
    ]
    out.sort(key=lambda h: str(h.get("symbol") or ""))
    out.sort(key=lambda h: str(h.get("last_seen") or ""), reverse=True)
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


def _wash_source(conn: Any, quotes: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, Any], int]:
    """洗盘池源：`(当轮快照, 池总数)`。"""
    pool = mbl_wash_pool.wash_pool(conn)
    if pool is None:
        return (
            _source_snapshot(conn, SOURCE_WASH, {}, quotes, stale=True, note="洗盘池数据未就绪（主板日线未到 T-1）"),
            0,
        )
    candidates, truncated = _wash_candidates(pool)
    evidence = {c["symbol"]: {k: v for k, v in c.items() if k != "symbol"} for c in candidates}
    return (
        _source_snapshot(
            conn,
            SOURCE_WASH,
            {c["symbol"]: "" for c in candidates},
            quotes,
            evidence=evidence,
            truncated=truncated,
        ),
        len(pool),
    )


def _limitup_source(conn: Any, quotes: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """涨停池源：后台预热未就绪返回 stale 快照（留痕，不换口径）。"""
    try:
        mbl_universe.request_warmup()
        upool = mbl_universe.universe()
    except EXTERNAL_FAILURES as e:
        logger.warning("涨停池候选源读取失败: %s: %s", type(e).__name__, e)
        upool = None
    if upool is None:
        return _source_snapshot(
            conn, SOURCE_LIMITUP, {}, quotes, stale=True, note="涨停池未就绪（后台预热中/取数失败）"
        )
    return _source_snapshot(
        conn,
        SOURCE_LIMITUP,
        {sym: str(info.get("name") or "") for sym, info in upool.items()},
        quotes,
    )


def _cross_source(conn: Any, today: str, quotes: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """横截面源：信号表不可读返回 stale 快照（留痕，不换口径）。"""
    cross = _cross_candidates(conn, today)
    if cross is None:
        return _source_snapshot(conn, SOURCE_CROSS, {}, quotes, stale=True, note="横截面信号表不可读（本轮未核对）")
    return _source_snapshot(conn, SOURCE_CROSS, cross, quotes)


def _roll_state(today: str) -> None:
    """跨日清空进程内状态（新容器，不残留昨日资金异动基准）。"""
    if _state["date"] == today:
        return
    _state.clear()
    _state.update(_empty_state())
    _state["date"] = today


def observe(conn: Any, adapter: Any = None, board_items: list[dict] | None = None) -> None:
    """四源并列观察一轮：各源各过同一套判据 → 并集去重排序 → 展示态 + 存档。"""
    if not MBL_ENABLED or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    _roll_state(today)
    stamp = now.strftime("%H:%M:%S")
    quotes = get_market_extra_snapshot(conn, "fund_flow", today)

    wash_src, pool_total = _wash_source(conn, quotes)
    sources: dict[str, dict[str, Any]] = {
        SOURCE_WASH: wash_src,
        SOURCE_BIAOSHENG: _source_snapshot(conn, SOURCE_BIAOSHENG, _board_candidates(board_items), quotes),
        SOURCE_LIMITUP: _limitup_source(conn, quotes),
        SOURCE_CROSS: _cross_source(conn, today, quotes),
    }

    rows = [r for name in SOURCE_ORDER for r in sources[name]["rows"]]
    heat = heat_profile(conn, today, [str(r.get("symbol") or "") for r in rows])
    _fill_live_quotes(rows, adapter)
    _fill_live_detail(rows, adapter)
    for r in rows:
        r["unready"] = r.get("price") is None or r.get("percent") is None
        stat = dict(heat.get(str(r.get("symbol") or ""), {}))
        for key in ("vol_ratio", "turnover"):
            live = r.get(f"{key}_live")
            if live is not None:
                stat[key] = live
        r["heat"] = _fmt_heat(stat)
    _update_flow_surges(rows, stamp)
    for r in rows:
        alert = _state["flow_alerts"].get(str(r.get("symbol") or ""))
        if alert:
            r["flow_surge"] = alert["delta"]
            r["flow_surge_at"] = alert["at"]

    _state.update(
        {
            "time": stamp,
            "rows": _dedupe_rows(rows),
            "sources": sources,
            "source_hits": len(rows),
            "candidates": int(wash_src["candidates"]),
            "pool_total": int(pool_total),
            "truncated": int(wash_src["truncated"]),
            "stale": bool(wash_src["stale"]),
            "source": wash_src["note"] or SOURCE_WASH,
        }
    )
    if MBL_PERSIST and _state["rows"]:
        try:
            _persist_hits(conn, today, _display_rows(), stamp)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)
    _state["departed"] = _departed_rows(
        conn,
        today,
        stamp,
        {str(r.get("symbol") or "") for r in _display_rows()},
    )


def note() -> str:
    """观察段口径说明（阈值全部从 config 派生，防手抄漂移）。"""
    forms = "/".join(MBL_WASH_FORMS)
    return (
        f"待启动 = T-2≤{MBL_WASH_T2_MAX_PCT:g}%,{MBL_WASH_T1_MIN_PCT:g}%<T-1≤{MBL_WASH_T1_MAX_PCT:g}%,形态{forms}；"
        f"已启动 = 当日≥{MBL_STARTED_MIN_PCT:g}%；"
        f"四源去重·展示前 {MBL_TOP_N} 只(异动→净额)"
    )


def _summary_text() -> str:
    """块头摘要（终端首行与面板 `summary` 同源，前端不重拼）。"""
    if not _state.get("time"):
        return ""
    sources = _state.get("sources") or {}
    unique = len(_unique_rows())
    parts = [
        f"样本 洗盘池 {_state['pool_total']} 只",
        f"核对 {_state['candidates']} 只",
        f"命中 {unique} 只",
    ]
    if int(_state["source_hits"]) > unique:
        parts.append(f"跨源重复 {int(_state['source_hits']) - unique} 次")
    if _state.get("truncated"):
        parts.append(f"池超上限，另有 {_state['truncated']} 只未核对")
    for name in SOURCE_ORDER[1:]:
        s = sources.get(name) or {}
        if s.get("stale"):
            parts.append(f"{name} 未就绪")
        else:
            parts.append(f"{name} 候选 {int(s.get('candidates') or 0)}/命中 {int(s.get('hits') or 0)}")
    if (sources.get(SOURCE_WASH) or {}).get("stale"):
        parts.append("⚠ 洗盘池数据未就绪（主板日线未到 T-1）")
    return " · ".join(parts)


def format_terminal_block() -> str:
    if not MBL_ENABLED or not _state.get("time"):
        return ""
    sources: dict[str, dict[str, Any]] = _state.get("sources") or {}
    lines = [f"◆ 主板连扳启动点 · {_state['time']} | {_summary_text()}"]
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
    departed = _state.get("departed") or []
    if departed:
        lines.append(f"  — 当日进入过（已离池，{len(departed)} 只）")
        for h in departed:
            lines.append(f"    · {_departed_line(h)}")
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


def _departed_line(h: Mapping[str, Any]) -> str:
    """离池票用 `·` 前缀，避免被 `ai_digest.panel` 当成当前命中行解析。"""
    symbol = str(h.get("symbol") or "")
    name = str(h.get("name") or symbol)
    label = name if name and name != symbol else "—"
    seen = str(h.get("last_seen") or "")
    seen_time = seen.split(" ", 1)[1] if " " in seen else seen
    source = str(h.get("source") or SOURCE_WASH)
    return (
        f"{symbol} {label} {_fmt_price(h.get('last_price'))} {_fmt_pct(h.get('last_percent'))}"
        f" | [{h.get('form') or '?'}] {h.get('profile') or ''} · {source} · 最后可见 {seen_time}"
    )


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED:
        return {"enabled": False}
    display = _display_rows()
    by_source: dict[str, list[dict[str, Any]]] = {name: [] for name in SOURCE_ORDER}
    for r in display:
        by_source.setdefault(str(r.get("source") or SOURCE_WASH), []).append(r)
    sources: dict[str, dict[str, Any]] = _state.get("sources") or {}
    source_payload: dict[str, dict[str, Any]] = {}
    for name in SOURCE_ORDER:
        s = sources.get(name) or {}
        shown = by_source.get(name, [])
        source_payload[name] = {
            "candidates": int(s.get("candidates") or 0),
            "hits": int(s.get("hits") or 0),
            "shown": len(shown),
            "rows": [_signal_row(r) for r in shown],
            "stale": bool(s.get("stale")),
            "note": str(s.get("note") or ""),
        }
    return {
        "enabled": True,
        "time": _state["time"],
        "pool_total": int(_state["pool_total"]),
        "checked": int(_state["candidates"]),
        "hits": len(_unique_rows()),
        "source_hits": int(_state["source_hits"]),
        "stale": bool(_state.get("stale")),
        "summary": _summary_text(),
        "note": note(),
        "form_histogram": _form_histogram(),
        "sources": source_payload,
        "flow_surge": [dict(a) for a in _state["flow_alerts"].values()],
        "departed": [dict(h) for h in _state.get("departed") or []],
        "pending": [_signal_row(r) for r in display if not r.get("unready") and r.get("stage") == MBL_STAGE_PENDING],
        "started": [_signal_row(r) for r in display if not r.get("unready") and r.get("stage") == MBL_STAGE_STARTED],
        "unready": [_signal_row(r) for r in display if r.get("unready")],
        "rows": [_signal_row(r) for r in display],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板行投影（键与 `COLS_MBL` / 前端 `MBL_CELLS` 对应；画像/形态文案由本模块单源给）。"""
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "source": r.get("source"),
        "price": r.get("price"),
        "percent": r.get("percent"),
        "unready": bool(r.get("unready")),
        "heat": r.get("heat") or "",
        "flow_surge": r.get("flow_surge"),
        "flow_surge_at": r.get("flow_surge_at") or "",
        "profile": r.get("profile"),
        "stage": r.get("stage"),
        "form": r.get("form"),
    }


__all__ = [
    "COLS_MBL",
    "MBL_FORM_LABELS",
    "SOURCE_ORDER",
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
