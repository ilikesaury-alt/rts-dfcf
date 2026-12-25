"""主板「连板启动 + 主力异动」合并观察区（纯展示层；不进推荐/飞书/排序）。

口径（2026-12-24 重适配；证据见 `docs` 摘要与 `scripts/launch_double_profile.py`）：
  · 候选池：本地 daily_kline 全主板非 ST 的 T-1 启动画像（`mbl_launch_pool`）：
    前 20 日涨幅 > 0 ∧ 收盘 > MA20 ∧ 形态 ∈ {A 间隔式, B 涨停回调, E 假破位反包}；
  · 盘中阶段（实时/快照报价）：今日 ≥9.8% 且 T-1 <9.8% ⇒ 首板；今日 ≥9.8% 且
    T-1 ≥9.8% ⇒ 连板N；5%~9.8% ⇒ 拉升；<5% ⇒ 待启动；无报价 ⇒ 行情未就绪；
  · 首板/连板用批量报价 low 判一字（low 在涨停价 ⇒ 一字·不可买，否则换手·可买）；
  · 画像池股票全部注册进东财 f62 取数域；每轮读当日快照判阶段并侦测相邻快照
    增量 ≥ MBL_FLOW_SURGE_MIN 的资金异动，仅对快照涨幅 ≥5% 的票（按涨幅截断）
    用雪球批量报价实时覆盖；其余票依赖 5 分钟快照（存在 ≤5 分钟延迟）；
  · 展示只取可买候选（首板/连板已涨停仅计数、不占展示位），并通过展示硬过滤
    （涨幅<8.5% ∧ 前20日≤30% ∧ MA20偏差≤10% ∧ 主力净额>0 ∧ 近20日涨停≤2
    ∧ 近5日≤10% ∧ T-1未涨停 ∧ 量比≤10 ∧ 换手≤20%）；画像附带 20日振幅、
    20日换手、T-1上影线、流通市值 标签供人工判断（不设准入门槛）；
    排序：近时效异动优先 → 阶段（拉升→待启动→未就绪）→ 异动增量↓ → 主力净额↓
    → 代码↑，展示前 MBL_TOP_N 只；超过 MBL_FLOW_SURGE_FRESH_SEC 的历史异动只留在
    画像文本（保留「异动」标签）供参考，不占展示前排与异动段；未展示的近时效异动
    在异动段下方给出计数与归因；
  · 2026-12-25 起退出终端/主循环（主区改为 `main_force_watch` 事件触发）；本模块画像/阶段/旧块保留研究测试。

三出口同源：`format_terminal_block()`（终端）、`snapshot_payload()`（面板）与
`mainboard_launch_hit` 存档（AI / 离线）都投影自同一个 `_state`；面板列真源 `COLS_MBL`。

存档（m033，`MBL_PERSIST`）：每轮把展示集（前 `MBL_TOP_N`）写进
`mainboard_launch_hit`（首写冻结 + `last_*` 覆盖），`load_hits` / AI `--source mbl`
仍按 `last_seen` 最大一批复现终端最近一轮。

旧券商洗盘判据（T-2≤-7% ∧ B/C）与四源（洗盘池/飙升榜/涨停池/横截面）已停用；
`mbl_rules.wash_signal/setup_evidence` 与 `mbl_wash_pool.py` 仅保留给研究脚本/旧测试。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from datetime import datetime
from typing import Any, Mapping

from scanner import mbl_launch_pool
from scanner.config import (
    MBL_ACTIVE_PER_LIST,
    MBL_DISPLAY_MAX_MA20_DEV,
    MBL_DISPLAY_MAX_PCT,
    MBL_DISPLAY_MAX_PREV_LIANBAN,
    MBL_DISPLAY_MAX_RET5,
    MBL_DISPLAY_MAX_RET20,
    MBL_DISPLAY_MAX_TURNOVER,
    MBL_DISPLAY_MAX_VOL_RATIO,
    MBL_DISPLAY_MAX_ZT20,
    MBL_DISPLAY_MIN_MAIN_NET,
    MBL_ENABLED,
    MBL_FLOW_SURGE_FRESH_SEC,
    MBL_FLOW_SURGE_MIN,
    MBL_HEAT_DAYS,
    MBL_HEAT_LIMIT_UP_PCT,
    MBL_KEEP_DAYS,
    MBL_LIMIT_PCT,
    MBL_LIVE_QUOTE_MAX,
    MBL_PERSIST,
    MBL_PROFILE_FORMS,
    MBL_PROFILE_MA20_DEV_MIN,
    MBL_PROFILE_RET20_MIN,
    MBL_STAGE_FIRST_BOARD,
    MBL_STAGE_LIANBAN,
    MBL_STAGE_PENDING,
    MBL_STAGE_RISING,
    MBL_STAGE_UNREADY,
    MBL_STARTED_MIN_PCT,
    MBL_TOP_N,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot
from scanner.market_extra import register_fund_flow_codes
from scanner.mbl_rules import (  # 单源在 mbl_rules；此处 re-export 供既有调用方
    MBL_FORM_LABELS,
    classify_form,
    form_label,
    stage_from_prev,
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

SOURCE_LAUNCH = "启动画像池"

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

_STAGE_ORDER = {
    MBL_STAGE_RISING: 0,
    MBL_STAGE_PENDING: 1,
    MBL_STAGE_UNREADY: 2,
    MBL_STAGE_FIRST_BOARD: 3,
    MBL_STAGE_LIANBAN: 4,
}

#: 已涨停阶段不占展示位（只能观察、无法买入）；块头仍保留计数。
_LIMIT_UP_STAGES = (MBL_STAGE_FIRST_BOARD, MBL_STAGE_LIANBAN)

_STAGE_SECTIONS: tuple[tuple[str, str], ...] = (
    (MBL_STAGE_RISING, "已拉升（今日≥5%·未封板）"),
    (MBL_STAGE_PENDING, "待启动（画像匹配·今日未拉升）"),
    (MBL_STAGE_UNREADY, "行情未就绪（报价未覆盖，不判阶段）"),
)


def _empty_state() -> dict[str, Any]:
    """每次重置都新建容器（共享引用型容器曾让资金异动基准跨日残留）。"""
    return {
        "date": "",
        "time": "",
        "rows": [],
        "pool_total": 0,
        "stale": False,
        "flow_prev": {},
        "flow_alerts": {},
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
    """近 `MBL_HEAT_DAYS` 日人气画像，零新增请求：上榜天数 / 涨停天数 / 当日量比换手。"""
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


def _alert_is_fresh(at: Any, now: datetime, today: str) -> bool:
    """异动时刻是否在「近 N 秒」时效内。"""
    text = str(at or "").strip()
    if not text:
        return False
    try:
        dt = datetime.strptime(f"{today} {text}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=now.tzinfo)
    except ValueError:
        return False
    age = (now - dt).total_seconds()
    return 0 <= age <= MBL_FLOW_SURGE_FRESH_SEC


def _update_flow_surges(rows: list[dict[str, Any]], stamp: str) -> None:
    """相邻 f62 快照的净额增量 ≥ 阈值即记一次资金异动（告警，不剔除候选）。"""
    prev: dict[str, float] = _state["flow_prev"]
    alerts: dict[str, dict[str, Any]] = _state["flow_alerts"]
    for r in rows:
        symbol = str(r.get("symbol") or "")
        net = _num(r.get("main_net"))
        if not symbol or net is None:
            continue
        base = prev.get(symbol)
        if base is not None and net > 0 and net - base >= MBL_FLOW_SURGE_MIN:
            alert = {
                "symbol": symbol,
                "name": str(r.get("name") or symbol),
                "delta": net - base,
                "net": net,
                "at": stamp,
                "fresh": True,
                "source": SOURCE_LAUNCH,
            }
            alerts[symbol] = alert
            r["flow_surge"] = alert["delta"]
            r["flow_surge_at"] = stamp
            r["flow_surge_fresh"] = True
        prev[symbol] = net


def _fmt_flow_alert(a: Mapping[str, Any]) -> str:
    delta = _fmt_money_bare(_num(a.get("delta")))
    net = _fmt_money_bare(_num(a.get("net")))
    return f"{a.get('symbol')} {a.get('name')} 增量{delta} ({a.get('at') or '—'}，累计{net})"


def _display_sort_key(r: Mapping[str, Any]) -> tuple[int, int, float, float, str]:
    """展示排序键：近时效异动优先 → 阶段 → 异动增量↓ → 主力净额↓ → 代码↑。"""
    fresh = bool(r.get("flow_surge_fresh"))
    return (
        0 if fresh else 1,
        _STAGE_ORDER.get(str(r.get("stage") or ""), len(_STAGE_ORDER)),
        -(_num(r.get("flow_surge")) or 0.0) if fresh else 0.0,
        -(_num(r.get("main_net")) or 0.0),
        str(r.get("symbol") or ""),
    )


def _passes_display_filter(r: Mapping[str, Any]) -> bool:
    """展示硬过滤：未涨停 ∧ 涨幅/位置/资金/量能门槛（未就绪行情保留）。"""
    if r.get("stage") in _LIMIT_UP_STAGES:
        return False
    if r.get("unready"):
        return True
    if r.get("stage") not in (MBL_STAGE_RISING, MBL_STAGE_PENDING):
        return False
    pct = _num(r.get("percent"))
    ret20 = _num(r.get("ret20"))
    ma20 = _num(r.get("ma20_dev"))
    zt20 = _num(r.get("zt20"))
    ret5 = _num(r.get("ret5"))
    prev_lianban = _num(r.get("prev_lianban"))
    net = _num(r.get("main_net"))
    if pct is None or pct >= MBL_DISPLAY_MAX_PCT:
        return False
    if ret20 is None or ret20 > MBL_DISPLAY_MAX_RET20:
        return False
    if ma20 is None or ma20 > MBL_DISPLAY_MAX_MA20_DEV:
        return False
    if zt20 is None or zt20 > MBL_DISPLAY_MAX_ZT20:
        return False
    if ret5 is None or ret5 > MBL_DISPLAY_MAX_RET5:
        return False
    if prev_lianban is None or prev_lianban > MBL_DISPLAY_MAX_PREV_LIANBAN:
        return False
    if net is None or net <= MBL_DISPLAY_MIN_MAIN_NET:
        return False
    vr = _num(r.get("vol_ratio"))
    turnover = _num(r.get("turnover_live"))
    if turnover is None:
        turnover = _num(r.get("turnover"))
    if vr is not None and vr > MBL_DISPLAY_MAX_VOL_RATIO:
        return False
    return not (turnover is not None and turnover > MBL_DISPLAY_MAX_TURNOVER)


def _actionable_sorted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """可买候选（剔除已涨停 + 硬过滤）按展示键排序。"""
    return sorted(
        (r for r in rows if _passes_display_filter(r)),
        key=_display_sort_key,
    )


def _display_alerts(display: list[dict[str, Any]], *, fresh_only: bool = False) -> list[dict[str, Any]]:
    """当前展示候选里的资金异动记录（告警与候选名单同源）。"""
    out: list[dict[str, Any]] = []
    for r in display:
        delta = _num(r.get("flow_surge"))
        if delta is None:
            continue
        fresh = bool(r.get("flow_surge_fresh"))
        if fresh_only and not fresh:
            continue
        out.append(
            {
                "symbol": r.get("symbol"),
                "name": r.get("name") or r.get("symbol"),
                "delta": delta,
                "net": _num(r.get("main_net")),
                "at": str(r.get("flow_surge_at") or ""),
                "fresh": fresh,
                "source": r.get("source") or SOURCE_LAUNCH,
            }
        )
    out.sort(key=lambda a: (0 if a.get("fresh") else 1, -(_num(a.get("delta")) or 0.0), str(a.get("symbol") or "")))
    return out


def _hidden_alert_counts(display: list[dict[str, Any]]) -> dict[str, int]:
    """未展示的近时效异动计数（按涨停/未过硬过滤/超出前 N 归因）。"""
    display_syms = {str(r.get("symbol") or "") for r in display}
    row_by = {str(r.get("symbol") or ""): r for r in _state["rows"]}
    counts = {"limit_up": 0, "filtered": 0, "beyond": 0, "other": 0}
    for sym, alert in _state["flow_alerts"].items():
        if not alert.get("fresh") or sym in display_syms:
            continue
        row = row_by.get(sym)
        if row is None:
            counts["other"] += 1
        elif row.get("stage") in _LIMIT_UP_STAGES:
            counts["limit_up"] += 1
        elif not _passes_display_filter(row):
            counts["filtered"] += 1
        else:
            counts["beyond"] += 1
    return counts


def _display_rows() -> list[dict[str, Any]]:
    return _actionable_sorted(_state["rows"])[:MBL_TOP_N]


def _form_histogram() -> str:
    counts: Counter[str] = Counter(str(r.get("form_letter") or "?") for r in _state["rows"])
    if not counts:
        return ""
    return "形态分布 " + " ".join(f"{k}×{counts[k]}" for k in sorted(counts))


def _row_from(symbol: str, prof: Mapping[str, Any], quote: Mapping[str, Any]) -> dict[str, Any]:
    name = str(quote.get("name") or symbol)
    price = _num(quote.get("price"))
    percent = _num(quote.get("percent"))
    form = str(prof.get("form") or "?")
    float_cap = _num(quote.get("float_cap"))
    quote_price = price if price is not None else _num(quote.get("prev_close"))
    float_shares = float_cap / quote_price if float_cap is not None and quote_price and quote_price > 0 else None
    avg_volume20 = _num(prof.get("avg_volume20"))
    turn20 = (
        avg_volume20 / float_shares * 100
        if avg_volume20 is not None and float_shares is not None and float_shares > 0
        else None
    )
    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "percent": percent,
        "main_net": _num(quote.get("main_net")),
        "vol_ratio": _num(quote.get("vol_ratio")),
        "turnover": _num(quote.get("turnover")),
        "float_cap": float_cap,
        "turn20": turn20,
        "flow_surge": None,
        "flow_surge_at": "",
        "flow_surge_fresh": False,
        "source": SOURCE_LAUNCH,
        "form_letter": form,
        "form": form_label(form),
        "form_note": str(prof.get("form_note") or ""),
        "ret20": _num(prof.get("ret20")),
        "ret5": _num(prof.get("ret5")),
        "ma20_dev": _num(prof.get("ma20_dev")),
        "range20": _num(prof.get("range20")),
        "upper_shadow": _num(prof.get("upper_shadow")),
        "zt10": int(prof.get("zt10") or 0),
        "zt20": int(prof.get("zt20") or 0),
        "prev_pct": _num(prof.get("prev_pct")),
        "prev_lianban": int(prof.get("prev_lianban") or 0),
        "stage": MBL_STAGE_UNREADY,
        "lianban": None,
        "one_word": None,
        "t0_low": None,
        "t0_prev_close": None,
        "turnover_live": None,
        "heat": "",
        "profile": "",
        "unready": True,
    }


def _apply_stage(r: dict[str, Any]) -> None:
    stage, lianban = stage_from_prev(
        _num(r.get("percent")),
        _num(r.get("prev_pct")),
        r.get("prev_lianban"),
    )
    r["stage"] = stage
    r["lianban"] = lianban
    r["unready"] = r.get("price") is None or r.get("percent") is None


def _apply_one_word(r: dict[str, Any]) -> None:
    low = _num(r.get("t0_low"))
    prev_close = _num(r.get("t0_prev_close"))
    if low is None or prev_close is None or prev_close <= 0:
        r["one_word"] = None
        return
    r["one_word"] = (low / prev_close - 1) * 100 >= MBL_LIMIT_PCT - 0.1


def _buyability_text(r: Mapping[str, Any]) -> str:
    if r.get("stage") not in (MBL_STAGE_FIRST_BOARD, MBL_STAGE_LIANBAN):
        return ""
    if r.get("one_word") is None:
        return "·板型未测"
    return "·一字·不可买" if r.get("one_word") else "·换手板·可买"


def _compose_profile(r: Mapping[str, Any]) -> str:
    ret20 = _num(r.get("ret20"))
    ma20 = _num(r.get("ma20_dev"))
    range20 = _num(r.get("range20"))
    turn20 = _num(r.get("turn20"))
    upper_shadow = _num(r.get("upper_shadow"))
    float_cap = _num(r.get("float_cap"))
    stage_txt = str(r.get("stage") or MBL_STAGE_UNREADY)
    if stage_txt == MBL_STAGE_LIANBAN and r.get("lianban"):
        stage_txt = f"{stage_txt}{int(r['lianban'])}"
    parts = [
        f"{stage_txt}{_buyability_text(r)}",
        f"前20日{ret20 * 100:+.1f}%" if ret20 is not None else "前20日—",
        f"MA20{ma20 * 100:+.1f}%" if ma20 is not None else "MA20—",
        f"涨停{int(r.get('zt10') or 0)}日",
        f"20日振幅{range20 * 100:.1f}%" if range20 is not None else "20日振幅—",
        f"20日换手{turn20:.1f}%" if turn20 is not None else "20日换手—",
        f"上影{upper_shadow * 100:.1f}%" if upper_shadow is not None else "上影—",
        f"流通{float_cap / 1e8:.0f}亿" if float_cap is not None else "流通—",
        _fmt_money(_num(r.get("main_net"))),
    ]
    if r.get("flow_surge") is not None:
        parts.append(f"异动{_fmt_money_bare(_num(r.get('flow_surge')))}")
    return "·".join(parts)


def _fill_live_quotes(rows: list[dict[str, Any]], adapter: Any) -> None:
    """雪球批量报价覆盖短名单的现价/涨幅/开高低，供判首板与一字板。"""
    if not rows or adapter is None:
        return
    fetch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch is None:
        return
    targets = sorted({str(r.get("symbol") or "") for r in rows} - {""})
    if not targets:
        return
    try:
        quotes = fetch(targets)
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
        low = _num(q.get("low"))
        last_close = _num(q.get("last_close"))
        if low is not None:
            r["t0_low"] = low
        if last_close is not None:
            r["t0_prev_close"] = last_close
        turnover = _num(q.get("turnover_rate"))
        if turnover is not None:
            r["turnover_live"] = turnover
            r["turnover"] = turnover
        _apply_one_word(r)
        _apply_stage(r)


def _persist_hits(conn: Any, date: str, rows: list[dict[str, Any]], stamp: str) -> None:
    """当轮展示集 → `mainboard_launch_hit`（观察存档，m033）。失败由调用方 fail-open。"""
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
                str(r.get("source") or SOURCE_LAUNCH),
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
    """当日累计进入过展示集的票（AI / 离线读侧，只读；无记录返回 []）。"""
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
    return [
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
            "source": r[15] or SOURCE_LAUNCH,
            "flow_surge": r[16],
            "flow_surge_at": r[17] or "",
        }
        for r in rows
    ]


def _roll_state(today: str) -> None:
    if _state["date"] == today:
        return
    _state.clear()
    _state.update(_empty_state())
    _state["date"] = today


def _refresh_profiles(rows: list[dict[str, Any]]) -> None:
    for r in rows:
        r["profile"] = _compose_profile(r)


def observe(conn: Any, adapter: Any = None, board_items: list[dict] | None = None) -> None:
    """画像池观察一轮：注册 f62 → 读快照 → 实时覆盖强票 → 分阶段 → 排序/存档。"""
    if not MBL_ENABLED or not is_trading_time():
        return
    now = now_beijing()
    today = now.date().isoformat()
    _roll_state(today)
    stamp = now.strftime("%H:%M:%S")

    pool = mbl_launch_pool.launch_pool(conn)
    if pool is None:
        _state.update({"time": stamp, "rows": [], "pool_total": 0, "stale": True})
        return

    symbols = sorted(pool)
    if symbols:
        try:
            register_fund_flow_codes(symbols)
        except EXTERNAL_FAILURES as e:
            logger.warning("启动画像池资金流码注册失败: %s: %s", type(e).__name__, e)
    snapshot = get_market_extra_snapshot(conn, "fund_flow", today, copy=False)
    rows = [_row_from(sym, prof, snapshot.get(sym) or {}) for sym, prof in pool.items()]
    for r in rows:
        _apply_stage(r)

    display = _actionable_sorted(rows)[:MBL_TOP_N]
    live_targets: list[dict[str, Any]] = list(display)
    seen_live = {str(r.get("symbol") or "") for r in live_targets}
    shortlist: list[dict[str, Any]] = []
    for r in rows:
        pct = _num(r.get("percent"))
        if pct is not None and pct >= MBL_STARTED_MIN_PCT:
            shortlist.append(r)
    shortlist.sort(key=lambda r: (-(_num(r.get("percent")) or 0.0), str(r.get("symbol") or "")))
    for r in shortlist:
        sym = str(r.get("symbol") or "")
        if len(live_targets) >= MBL_LIVE_QUOTE_MAX:
            break
        if sym not in seen_live:
            live_targets.append(r)
            seen_live.add(sym)
    _fill_live_quotes(live_targets[:MBL_LIVE_QUOTE_MAX], adapter)

    _update_flow_surges(rows, stamp)
    for r in rows:
        alert = _state["flow_alerts"].get(str(r.get("symbol") or ""))
        if alert:
            fresh = _alert_is_fresh(alert.get("at"), now, today)
            alert["fresh"] = fresh
            r["flow_surge"] = alert["delta"]
            r["flow_surge_at"] = alert["at"]
            r["flow_surge_fresh"] = fresh
        else:
            r["flow_surge_fresh"] = False
    _refresh_profiles(rows)

    display = _actionable_sorted(rows)[:MBL_TOP_N]
    heat = heat_profile(conn, today, [str(r.get("symbol") or "") for r in display])
    for r in display:
        stat = dict(heat.get(str(r.get("symbol") or ""), {}))
        if r.get("turnover_live") is not None:
            stat["turnover"] = r["turnover_live"]
        r["heat"] = _fmt_heat(stat) if stat else ""

    _state.update({"time": stamp, "rows": rows, "pool_total": len(pool), "stale": False})
    if MBL_PERSIST and display:
        try:
            _persist_hits(conn, today, display, stamp)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)


def note() -> str:
    """观察段口径说明（阈值全部从 config 派生，防手抄漂移）。"""
    forms = "/".join(MBL_PROFILE_FORMS)
    return (
        f"首板=今日≥{MBL_LIMIT_PCT:g}%且T-1<{MBL_LIMIT_PCT:g}%；"
        f"连板=今日≥{MBL_LIMIT_PCT:g}%且T-1≥{MBL_LIMIT_PCT:g}%；"
        f"拉升=今日≥{MBL_STARTED_MIN_PCT:g}%；"
        f"画像=T-1前20日>{MBL_PROFILE_RET20_MIN:g}%且MA20偏离>{MBL_PROFILE_MA20_DEV_MIN:g}%且形态{forms}；"
        f"活跃截断=T-1量比前{MBL_ACTIVE_PER_LIST}∪前20日涨幅前{MBL_ACTIVE_PER_LIST}；"
        f"展示过滤=涨幅<{MBL_DISPLAY_MAX_PCT:g}%且前20日≤{MBL_DISPLAY_MAX_RET20:g}且MA20偏差≤{MBL_DISPLAY_MAX_MA20_DEV:g}"
        f"且近20日涨停≤{MBL_DISPLAY_MAX_ZT20}且近5日≤{MBL_DISPLAY_MAX_RET5:g}"
        f"且T-1连板≤{MBL_DISPLAY_MAX_PREV_LIANBAN}"
        f"且主力净额>{MBL_DISPLAY_MIN_MAIN_NET:g}且量比≤{MBL_DISPLAY_MAX_VOL_RATIO:g}且换手≤{MBL_DISPLAY_MAX_TURNOVER:g}%；"
        f"展示前 {MBL_TOP_N} 只(可买候选：拉升→待启动；首板/连板仅计数)；旧洗盘判据已停用"
    )


def _stage_counts() -> Counter[str]:
    return Counter(str(r.get("stage") or MBL_STAGE_UNREADY) for r in _state["rows"])


def _summary_text() -> str:
    if not _state.get("time"):
        return ""
    counts = _stage_counts()
    total = int(_state.get("pool_total") or 0)
    return (
        f"样本 画像池 {total} 只 · 命中 {len(_state['rows'])} 只 · "
        f"首板 {counts.get(MBL_STAGE_FIRST_BOARD, 0)} · "
        f"连板 {counts.get(MBL_STAGE_LIANBAN, 0)} · "
        f"拉升 {counts.get(MBL_STAGE_RISING, 0)} · "
        f"待启动 {counts.get(MBL_STAGE_PENDING, 0)}"
    )


def _row_line(r: Mapping[str, Any]) -> str:
    price = f"{r['price']:.2f}" if r.get("price") is not None else "—"
    pct = f"{r['percent']:+.2f}%" if r.get("percent") is not None else "—%"
    source = str(r.get("source") or SOURCE_LAUNCH)
    symbol = str(r.get("symbol") or "")
    name = str(r.get("name") or "")
    label = name if name and name != symbol else "—"
    heat = f" · 人气 {r['heat']}" if r.get("heat") else ""
    return f"{symbol} {label} {price} {pct} | [{r.get('form') or '?'}] {r['profile']} · {source}{heat}"


def _launch_lines() -> list[str]:
    lines: list[str] = []
    display = _display_rows()
    alerts = _display_alerts(display, fresh_only=True)
    hidden = _hidden_alert_counts(display)
    hidden_total = sum(hidden.values())
    if alerts or hidden_total:
        fresh_min = max(1, MBL_FLOW_SURGE_FRESH_SEC // 60)
        lines.append(
            f"  — 资金异动（相邻快照增量 ≥ {MBL_FLOW_SURGE_MIN / 1e4:g}万；近{fresh_min}分钟内优先，仅展示候选）"
        )
        for i, a in enumerate(alerts[:MBL_TOP_N], 1):
            lines.append(f"    {i}. {_fmt_flow_alert(a)}")
        if hidden_total:
            parts = []
            if hidden.get("limit_up"):
                parts.append(f"涨停 {hidden['limit_up']}")
            if hidden.get("filtered"):
                parts.append(f"未过硬过滤 {hidden['filtered']}")
            if hidden.get("beyond"):
                parts.append(f"超出前{MBL_TOP_N} {hidden['beyond']}")
            if hidden.get("other"):
                parts.append(f"其他 {hidden['other']}")
            lines.append(f"    （另有 {hidden_total} 条异动未展示：{' / '.join(parts)}）")
    if _state.get("stale"):
        lines.append("  ⚠ 启动画像池数据未就绪（主板日线未到 T-1）")
        return lines
    if not display:
        if _state.get("pool_total", 0) == 0:
            lines.append("  命中 0 只 | 画像池为空（主板日线未到/无匹配）")
        else:
            counts = _stage_counts()
            lines.append(
                "  当前无可买候选"
                f"（首板 {counts.get(MBL_STAGE_FIRST_BOARD, 0)} · "
                f"连板 {counts.get(MBL_STAGE_LIANBAN, 0)} · "
                f"拉升 {counts.get(MBL_STAGE_RISING, 0)} · "
                f"待启动 {counts.get(MBL_STAGE_PENDING, 0)}）"
            )
        return lines
    if len(_state["rows"]) > MBL_TOP_N:
        lines.append(f"  （展示前 {MBL_TOP_N}，画像池 {len(_state['rows'])} 只）")
    for stage, label in _STAGE_SECTIONS:
        grouped = [r for r in display if r.get("stage") == stage]
        if not grouped:
            continue
        lines.append(f"  — {label}")
        for i, r in enumerate(grouped, 1):
            lines.append(f"    {i}. {_row_line(r)}")
    return lines


def format_terminal_block() -> str:
    """主板连板启动终端块（单 ◆ 标题；主力异动/次日处置子段不再输出）。"""
    if not MBL_ENABLED or not _state.get("time"):
        return ""
    lines = [f"◆ 主板连板启动 · {_state['time']} | {_summary_text()}"]
    lines.extend(_launch_lines())
    lines.append(f"  {note()}")
    hist = _form_histogram()
    if hist:
        lines.append(f"  {hist}")
    return "\n".join(lines)


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED or not _state.get("time"):
        return {"enabled": False}
    display = _display_rows()
    started = [_signal_row(r) for r in display if not r.get("unready") and r.get("stage") == MBL_STAGE_RISING]
    pending = [_signal_row(r) for r in display if not r.get("unready") and r.get("stage") == MBL_STAGE_PENDING]
    unready = [_signal_row(r) for r in display if r.get("unready")]
    return {
        "enabled": True,
        "time": _state["time"],
        "pool_total": int(_state.get("pool_total") or 0),
        "checked": int(_state.get("pool_total") or 0),
        "hits": len(_state["rows"]),
        "stale": bool(_state.get("stale")),
        "summary": _summary_text(),
        "note": note(),
        "form_histogram": _form_histogram(),
        "flow_surge": _display_alerts(display, fresh_only=True),
        "pending": pending,
        "started": started,
        "unready": unready,
        "rows": [_signal_row(r) for r in display],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板行投影（键与 `COLS_MBL` / 前端 `MBL_CELLS` 对应）。"""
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
    "SOURCE_LAUNCH",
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
