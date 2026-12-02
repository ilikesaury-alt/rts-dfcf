"""横截面「今日候选」日级聚合（实验 R4，2026-12-02 用户决策）。

解决的具体痛点：`≡` 区原本是**逐轮 p95 横截面排名**，板块资金一轮换到另一轮，
整屏候选跟着换。用户可能在某一轮买入，下一轮看到的却是另一个板块 —— 缺一个
**日级稳定锚点**。本模块只做展示聚合：从当天已发生的盘中事实里按 R4 规则提取，
不进信号集合、不进排序、不落库、不进飞书、**不读 `next_day_pct`**。

R4 规则来自 `scripts/cs_daily_candidate_replay.py` 的多因子回放（10:30/11:30 截点
按日 hit 最稳）：当日累计出现 ≥`CS_DAILY_MIN_APPEARANCES` 轮、最高分位 ≥`CS_PCT_BAND_MID`、
末轮全正·配合、涨幅 ≤`CS_DISPLAY_MAX_PERCENT`、主力净流入 >`CS_DISPLAY_MIN_MAIN_NET`。
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from typing import Any, Iterable, Mapping

from scanner.config import (
    CS_DAILY_CUTOFF,
    CS_DAILY_ENABLED,
    CS_DAILY_MIN_APPEARANCES,
    CS_DAILY_TOP_N,
    CS_DISPLAY_MAX_PERCENT,
    CS_DISPLAY_MIN_MAIN_NET,
    CS_NOMINAL_ROUND_SEC,
    CS_PCT_BAND_MID,
    CS_PERSIST_MIN,
    CS_PM_CUTOFF,
    CS_PM_ENABLED,
    CS_PM_START,
)
from scanner.crosssection_view import (
    _consistency,
    _display_flow_ok,
    _display_group,
    _display_pct_ok,
    _fmt_flow_threshold,
    _volume_price,
)

INTRADAY_COLS = (
    "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
    "amount_surge, vol_ratio, pct_rank, main_net"
)


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _seq_seconds(seq: int) -> int:
    return (seq // 10000) * 3600 + (seq // 100 % 100) * 60 + seq % 100


def _new_feature(row: Mapping[str, Any], reentries: int) -> dict[str, Any]:
    pct = _num(row.get("pct_rank"))
    net = _num(row.get("main_net"))
    surge = _num(row.get("amount_surge"))
    return {
        "date": str(row.get("date") or ""),
        "symbol": str(row.get("symbol") or ""),
        "name": str(row.get("name") or row.get("symbol") or ""),
        "price": _num(row.get("price")),
        "appearances": 1,
        "reentries": reentries,
        "max_pct": pct,
        "last_pct": pct,
        "last_percent": _num(row.get("percent")),
        "last_main_net": net,
        "max_main_net": net,
        "max_amount_surge": surge,
        "consistency": _consistency(row.get("speed_1"), row.get("speed_3"), row.get("speed_5")),
        "volume_price": _volume_price(surge, _num(row.get("speed_1"))),
    }


def _update_feature(f: dict[str, Any], row: Mapping[str, Any], reentries: int) -> None:
    f["appearances"] += 1
    f["reentries"] = reentries
    pct = _num(row.get("pct_rank"))
    net = _num(row.get("main_net"))
    surge = _num(row.get("amount_surge"))
    if pct is not None:
        f["max_pct"] = max(f.get("max_pct") or pct, pct)
    f["last_pct"] = pct
    f["last_percent"] = _num(row.get("percent"))
    f["price"] = _num(row.get("price"))
    f["last_main_net"] = net
    if net is not None:
        f["max_main_net"] = max(f.get("max_main_net") or net, net)
    if surge is not None:
        f["max_amount_surge"] = max(f.get("max_amount_surge") or surge, surge)
    f["consistency"] = _consistency(row.get("speed_1"), row.get("speed_3"), row.get("speed_5"))
    f["volume_price"] = _volume_price(surge, _num(row.get("speed_1")))


def update_features(features: dict[str, dict[str, Any]], signal: Mapping[str, Any], reentries: int) -> None:
    """把本轮信号并入日级特征；只吃盘中字段，不接触标签。"""
    symbol = str(signal.get("symbol") or "")
    if not symbol:
        return
    f = features.get(symbol)
    if f is None:
        features[symbol] = _new_feature(signal, reentries)
    else:
        _update_feature(f, signal, reentries)


def features_from_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """把逐轮盘中行聚合成 (date,symbol) 特征；与 `observe` 增量口径同源。"""
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(str(row.get("date") or ""), str(row.get("symbol") or ""))].append(row)

    out: list[dict[str, Any]] = []
    for (day, symbol), rs in grouped.items():
        rs = sorted(rs, key=lambda r: int(r.get("round_seq") or 0))
        cum = 0
        seen = False
        prev = False
        reentries = 0
        last_seq: int | None = None
        for r in rs:
            seq = int(r.get("round_seq") or 0)
            if last_seq is not None and _seq_seconds(seq) - _seq_seconds(last_seq) > CS_NOMINAL_ROUND_SEC * 1.5:
                prev = False
            last_seq = seq
            cum += 1
            shown = (
                cum >= CS_PERSIST_MIN
                and _display_group({"persist": cum}) == 2
                and _display_flow_ok(r)
                and _display_pct_ok(r)
            )
            if shown and not prev:
                if seen:
                    reentries += 1
                seen = True
            prev = shown

        f = _new_feature(rs[-1], reentries)
        f["date"] = day
        f["symbol"] = symbol
        f["appearances"] = cum
        for r in rs[:-1]:
            # 累积最高分位 / 最大净额与增量口径一致（末轮已在 _new_feature 里）。
            pct = _num(r.get("pct_rank"))
            net = _num(r.get("main_net"))
            surge = _num(r.get("amount_surge"))
            if pct is not None:
                f["max_pct"] = max(f.get("max_pct") or pct, pct)
            if net is not None:
                f["max_main_net"] = max(f.get("max_main_net") or net, net)
            if surge is not None:
                f["max_amount_surge"] = max(f.get("max_amount_surge") or surge, surge)
        out.append(f)
    return out


def hydrate_features(
    conn: sqlite3.Connection, date: str, start: int = 0, cutoff: int | None = None
) -> dict[str, dict[str, Any]]:
    """重启/跨日首轮从 `v_cs_intraday` 恢复窗口特征（物理上无次日标签）。"""
    limit = CS_DAILY_CUTOFF if cutoff is None else cutoff
    rows = conn.execute(
        f"SELECT {INTRADAY_COLS} FROM v_cs_intraday "  # noqa: S608 - 固定白名单列
        "WHERE date=? AND round_seq>=? AND round_seq<=? ORDER BY round_seq, symbol",
        (date, start, limit),
    ).fetchall()
    cols = [c.strip() for c in INTRADAY_COLS.split(",")]
    parsed = [dict(zip(cols, row, strict=True)) for row in rows]
    out: dict[str, dict[str, Any]] = {}
    for f in features_from_rows(parsed):
        out[str(f["symbol"])] = f
    return out


def is_r4(f: Mapping[str, Any]) -> bool:
    """R4 全正配合：回放里兼顾候选数与按日 hit 的日级规则。"""
    percent = f.get("last_percent")
    net = f.get("last_main_net")
    return bool(
        (f.get("appearances") or 0) >= CS_DAILY_MIN_APPEARANCES
        and (f.get("max_pct") or 0) >= CS_PCT_BAND_MID
        and f.get("consistency") == "全正"
        and f.get("volume_price") == "配合"
        and percent is not None
        and percent <= CS_DISPLAY_MAX_PERCENT
        and net is not None
        and net > CS_DISPLAY_MIN_MAIN_NET
    )


def display_row(f: Mapping[str, Any]) -> dict[str, Any]:
    """日级特征 → 与 `_signal_row` / `profile_text` 同形的展示行。"""
    return {
        "symbol": f.get("symbol"),
        "name": f.get("name"),
        "price": f.get("price"),
        "percent": f.get("last_percent"),
        "persist": f.get("appearances") or 0,
        "reentries": f.get("reentries") or 0,
        "pct_rank": f.get("max_pct"),
        "main_net": f.get("last_main_net"),
        "consistency": f.get("consistency"),
        "volume_price": f.get("volume_price"),
    }


def select_r4(features: Mapping[str, Mapping[str, Any]], top_n: int | None = None) -> list[dict[str, Any]]:
    """日级候选排序：累计轮次 → 最高分位 → 末轮主力净额 → 代码（稳定锚点）。"""
    rows = [display_row(f) for f in features.values() if is_r4(f)]
    rows.sort(
        key=lambda r: (
            -(r["persist"] or 0),
            -(r["pct_rank"] or 0),
            -(r["main_net"] or 0),
            str(r["symbol"]),
        )
    )
    return rows[: CS_DAILY_TOP_N if top_n is None else top_n]


def _hhmm(seq: int) -> str:
    return f"{seq // 10000:02d}:{seq // 100 % 100:02d}"


def active_session(now_seq: int) -> str:
    """当前该显示哪个日级组：下午时段只显示下午组，其余显示上午组。

    午休/非交易时段主链路本就不产出 ≡ 块，这里不需要第三态。
    """
    return "afternoon" if CS_PM_ENABLED and now_seq >= CS_PM_START else "morning"


def group_note(session: str) -> str:
    """人读口径单源（终端/面板共用，不在前端重拼）。"""
    if session == "afternoon":
        label, window = "下午候选", f"{_hhmm(CS_PM_START)}~{_hhmm(CS_PM_CUTOFF)}"
        cutoff = CS_PM_CUTOFF
    else:
        label, window = "今日候选", f"开盘~{_hhmm(CS_DAILY_CUTOFF)}"
        cutoff = CS_DAILY_CUTOFF
    return (
        f"{label} = {window} 累计≥{CS_DAILY_MIN_APPEARANCES}轮 · 最高分位≥{CS_PCT_BAND_MID:.2f} · "
        f"全正·配合 · 涨幅≤{CS_DISPLAY_MAX_PERCENT:g}% · 主力净流入>{_fmt_flow_threshold(CS_DISPLAY_MIN_MAIN_NET)}；"
        f"最多{CS_DAILY_TOP_N}只 · {_hhmm(cutoff)} 定格 · 日级聚合不随单轮换屏 · 不进飞书"
    )


def daily_note() -> str:
    return group_note("morning")


__all__ = [
    "CS_DAILY_ENABLED",
    "CS_PM_ENABLED",
    "active_session",
    "daily_note",
    "features_from_rows",
    "group_note",
    "hydrate_features",
    "is_r4",
    "select_r4",
    "update_features",
]
