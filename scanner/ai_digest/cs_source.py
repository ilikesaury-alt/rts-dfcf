"""横截面 → AI 调研素材（盘中口径，只读视图）。

用户 2026-12-07 决策：从横截面选 10 条交给 AI 模块分析。
口径：**在榜轮数降序**（日内「此刻买入」口径，与今日优选一致）+ **完整盘中画像**。

设计要点：
  - 只读 `v_cs_intraday`（SQL 层物理无 `next_day_pct`，前视不可能）；
  - 在榜轮数 = 当日累计进 p95+ 的轮次数（m032 起优先读落库的进程内计数，
    与终端同源；NULL 老行回退逐轮数行数，与 `cs_pick_replay.build_rounds` 同款）；
  - `persist` 2026-12-10 起落库（m032：进程内过滤前计数，与终端同源）：逐行
    优先读落库值，NULL 老行回退原「数行数」口径；`consistency` / `volume_price` /
    `mkt_median` 不落库 ⇒ 按 `crosssection_view` 的**单源函数**当轮派生，
    画像串只调 `profile_text`，不在本模块重拼；
  - `amount` / `main_delta` / 重进次数不落库 ⇒ 画像对应可选段自动省略（fail-open）；
  - 输出 `PanelSnapshot` 交 `agent.build_research_prompt` —— 幻觉巡检基准天然同源。

**不是**今日优选：不套 30 轮门槛 / 8% 涨幅闸 / 资金闸。它是「取轮数最高的 10 只
盘中快照给 AI 看」，够不够格由 AI 结合自己查到的数据判断。提示词里会写明这点。
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from collections import defaultdict
from typing import Any

from scanner.ai_digest.panel import COLS_CROSSSECTION, PanelRegion, PanelSnapshot
from scanner.ai_digest.source import _freshness
from scanner.config_crosssection import CS_PCT_BAND_TOP, CS_PERSIST_MIN, CS_TOP_PERSIST
from scanner.crosssection_store import stored_persist
from scanner.crosssection_view import (
    _GROUP_PERSIST,
    _consistency,
    _display_flow_ok,
    _display_group,
    _display_noise_ok,
    _display_pct_ok,
    _pct_band,
    _volume_price,
    profile_text,
    signal_sort_key,
)

#: 与 `cs_pick_replay.INTRADAY_COLS` 同款白名单（v_cs_intraday 物理列）。
#: `act_days_10` = 跨日活跃天数（m030 加列）；历史行为 NULL ⇒ 画像自动省略该段。
INTRADAY_COLS = (
    "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
    "amount_surge, vol_ratio, pct_rank, main_net, act_days_10, persist"
)


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _hhmm(seq: int) -> str:
    return f"{seq // 10000:02d}:{seq // 100 % 100:02d}"


def _snapshot_caveat(day: str, hhmm: str, *, last_entry: bool = False) -> str:
    """快照诚实性尾巴：数据龄期 + 现价/涨幅是当时快照值（三区 note 单源）。

    note 经 `agent._region_lines` **原样进提示词**，是模型能看到的唯一新鲜度信息。
    此前新鲜度只打在 CLI 的 `source_desc`（给人看），隔日快照在模型眼里没有时间戳。
    """
    age = _freshness(hhmm, day).removeprefix(" · ")
    parts = [age] if age else []
    if last_entry:
        parts.append("该快照未必是最新轮")
    parts.append("表内现价/涨幅/画像为快照当时值，非实时报价；实时值请自己调工具查")
    return " · ".join(parts)


def _load_rounds(
    conn: sqlite3.Connection, date: str | None = None
) -> tuple[str, dict[int, list[dict[str, Any]]]]:
    """读最新交易日（或指定日）的全部轮次行 → ``(日期, {轮次: [行]})``。

    只取 `v_cs_intraday` 白名单列；两入口共用，避免各自拼 SQL 漂移。
    """
    sql = f"SELECT {INTRADAY_COLS} FROM v_cs_intraday"  # noqa: S608 - 固定白名单列
    params: list[Any] = []
    if date:
        sql += " WHERE date=?"
        params.append(date)
    sql += " ORDER BY date, round_seq, symbol"
    cols = [c.strip() for c in INTRADAY_COLS.split(",")]
    rows = [dict(zip(cols, r, strict=True)) for r in conn.execute(sql, params).fetchall()]
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if _num(r.get("price")) and _num(r.get("percent")) is not None:
            by_day[str(r["date"])].append(r)
    if not by_day:
        return date or "（无数据）", {}
    day = max(by_day) if date is None else date
    rounds: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in by_day[day]:
        rounds[int(r["round_seq"])].append(r)
    return day, rounds


def _derive(r: dict[str, Any], persist: int, mkt_median: float | None) -> dict[str, Any]:
    """当轮行 + persist + 中位 → 派生字段齐全的候选（画像单源的输入）。"""
    d = dict(r)
    d["persist"] = persist
    d["mkt_median"] = mkt_median
    d["consistency"] = _consistency(
        _num(r.get("speed_1")), _num(r.get("speed_3")), _num(r.get("speed_5"))
    )
    d["volume_price"] = _volume_price(_num(r.get("amount_surge")), _num(r.get("speed_1")))
    return d


def _row(d: dict[str, Any]) -> dict[str, Any]:
    """候选 → 面板行（画像/分节均单源，不在本模块重拼）。"""
    nm = str(d.get("name") or d["symbol"])
    return {
        "symbol": str(d["symbol"]),
        "name": nm,  # agent._region_lines 读英文 name
        "名称": nm,  # panel.py 解析 ≡ 区时写中文键
        "现价": f"{float(d['price']):.2f}",
        "涨幅": f"{float(d['percent']):+.2f}%",
        "轮次": str(int(d["persist"])),
        "分节": _pct_band(d),
        "画像": profile_text(d),
    }


def _median_pct(rows: list[dict[str, Any]]) -> float | None:
    pcts = [float(r["percent"]) for r in rows if _num(r.get("percent")) is not None]
    return statistics.median(pcts) if pcts else None


def build_cs_panel(
    conn: sqlite3.Connection,
    limit: int = 10,
    *,
    date: str | None = None,
) -> PanelSnapshot:
    """最新一轮的横截面盘中快照 → 按在榜轮数降序取前 `limit` 只的 PanelSnapshot。

    `date` 给定时只取该日；不给则取库里最新交易日、`round_seq` 最大的一轮。
    无数据返回空 regions（调用方照常提示「无信号」，不抛异常）。
    """
    day, rounds = _load_rounds(conn, date)
    if not rounds:
        return PanelSnapshot(date=date or "（无数据）", time="", regions=())
    seq = max(rounds)

    # 当日逐轮累加（每轮每行 = 一次进 p95+），与回放/实盘同口径。
    persist: dict[str, int] = defaultdict(int)
    for s in sorted(rounds):
        for r in rounds[s]:
            persist[str(r["symbol"])] += 1

    current = rounds[seq]
    cands = [
        _derive(r, stored_persist(r, persist[str(r["symbol"])]), _median_pct(current))
        for r in current
    ]
    cands.sort(key=lambda d: (-int(d["persist"]), str(d["symbol"])))
    selected = cands[: max(0, limit)]

    hhmm = _hhmm(seq)
    note = (
        f"盘中快照 {day} {hhmm} · 只读 v_cs_intraday（无次日标签）· "
        f"在榜轮数降序取前 {limit}（m032 起优先读落库进程内计数，老行回退数行数）· "
        f"**不是今日优选**（不套30轮/8%/资金闸）· "
        f"画像单源 profile_text · 数据缺失处画像自动省略 · "
        f"{_snapshot_caveat(day, hhmm)}"
    )
    region = PanelRegion(
        title=f"横截面异动 · 盘中快照（在榜轮数降序 Top{limit}）",
        columns=COLS_CROSSSECTION,
        rows=tuple(_row(d) for d in selected),
        note=note,
    )
    return PanelSnapshot(date=day, time=hhmm, regions=(region,))


#: 跨轮持续区的列：在 COLS_CROSSSECTION 基础上把「轮次」拆成当日累计 + 窗口持续次数。
COLS_CS_PERSIST: tuple[str, ...] = (
    "代码", "名称", "现价", "涨幅", "当日轮次", "跨轮持续", "分节", "画像",
)


def build_cs_persist_panel(
    conn: sqlite3.Connection,
    limit: int = 10,
    *,
    rounds: int = 10,
    top_only: bool = True,
    date: str | None = None,
) -> PanelSnapshot:
    """最近 `rounds` 轮的**持续组**跨轮聚合 → 按持续次数降序取前 `limit` 只。

    与 `build_cs_panel`（单轮快照）并列：本入口回答「最近几轮谁一直在」，
    用**跨轮持续次数**分辨真稳定和单轮噪声（实测 317 只里 144 只只出现 1 轮）。

    - 持续判定单源：`_display_group({"persist": k}) == _GROUP_PERSIST`（k≥CS_PERSIST_MIN）；
    - persist 优先读落库进程内计数（m032，与终端同源），NULL 老行回退逐轮数行数；
    - 「跨轮持续」= 窗口内进入持续组的轮数；「当日轮次」= 最新一轮的累计 persist；
    - 画像取**最新一轮**的当轮快照（profile_text 单源），不拼历史；
    - `top_only=True`（2026-12-07 用户决策）：再要求**最新一轮** pct_rank≥
      `CS_PCT_BAND_TOP`（0.99，用 `_pct_band` 单源判定）—— 与现价/涨幅/画像
      同一时刻。今日实测：进入过持续组 228 只 → 最新轮顶部 39 只。
    """
    day, all_rounds = _load_rounds(conn, date)
    if not all_rounds:
        return PanelSnapshot(date=date or "（无数据）", time="", regions=())
    seqs = sorted(all_rounds)
    seq = seqs[-1]
    win = set(seqs[-max(1, rounds) :])

    persist: dict[str, int] = defaultdict(int)
    cross: dict[str, int] = defaultdict(int)  # 窗口内进入持续组的轮数
    for s in seqs:
        med = _median_pct(all_rounds[s])
        for r in all_rounds[s]:
            sym = str(r["symbol"])
            persist[sym] += 1  # 老行回退用；新行由 stored_persist 直接读落库值
            if s in win and _display_group({"persist": stored_persist(r, persist[sym])}) == _GROUP_PERSIST:
                cross[sym] += 1

    current = all_rounds[seq]
    med = _median_pct(current)
    latest: dict[str, dict[str, Any]] = {
        str(r["symbol"]): _derive(r, stored_persist(r, persist[str(r["symbol"])]), med)
        for r in current
    }
    # 顶部判定用单源 _pct_band（阈值 CS_PCT_BAND_TOP），且只判最新轮 —— 与展示值同一时刻。
    ranked = [
        sym for sym in cross
        if sym in latest and (not top_only or _pct_band(latest[sym]) == "顶部")
    ]
    ranked.sort(key=lambda s: (-cross[s], -int(latest[s]["persist"]), s))
    selected = ranked[: max(0, limit)]

    rows: list[dict[str, Any]] = []
    for sym in selected:
        row = _row(latest[sym])
        # 「轮次」在通用 _row 里是当日累计；这里拆成两列，口径写进列名。
        row["当日轮次"] = row.pop("轮次")
        row["跨轮持续"] = str(cross[sym])
        rows.append(row)

    hhmm = _hhmm(seq)
    _top = f" ∧ 最新轮顶部(pct≥{CS_PCT_BAND_TOP:g})" if top_only else ""
    note = (
        f"最近 {len(win)} 轮持续组跨轮聚合 · 只读 v_cs_intraday（无次日标签）· "
        f"持续判定 persist≥{CS_PERSIST_MIN}（_display_group 单源；轮次取落库进程内计数，老行回退数行数）{_top} · "
        f"跨轮持续=窗口内进入持续组的轮数，降序取前 {limit} · "
        f"当日轮次=最新轮累计 · 画像=最新轮快照（profile_text 单源）· "
        f"**不是今日优选**（不套30轮/8%/资金闸） · "
        f"{_snapshot_caveat(day, hhmm)}"
    )
    region = PanelRegion(
        title=f"横截面异动 · 持续组跨轮（最近{len(win)}轮·持续次数降序{'·顶部' if top_only else ''} Top{limit}）",
        columns=COLS_CS_PERSIST,
        rows=tuple(rows),
        note=note,
    )
    return PanelSnapshot(date=day, time=hhmm, regions=(region,))


#: 终端持续组投影的列：入组/顶部轮数 + 快照轮次（展示值取自最后一次进组那轮）。
COLS_CS_TERMINAL: tuple[str, ...] = (
    "代码", "名称", "现价", "涨幅", "快照轮次", "入组轮数", "顶部轮数", "分节", "画像",
)


def build_cs_terminal_panel(
    conn: sqlite3.Connection,
    limit: int = 10,
    *,
    rounds: int = 10,
    date: str | None = None,
) -> PanelSnapshot:
    """**终端展示规则**的跨轮投影：进过终端持续组 ∧ 出现过顶部分位。

    2026-12-07 用户决策：「以终端展示的规则获取数据，把我看到的给 AI；
    不是只读面板最后一轮，也不是纯落库派生」。故逐轮**复用终端同一套判定**：

    - 进入终端持续组 = `persist>=CS_PERSIST_MIN` ∧ 过资金闸/涨幅闸/噪音闸 ∧
      按 `signal_sort_key` 排序取前 `CS_TOP_PERSIST`（与终端 `≡` 块同源）；
      `persist` 取落库的进程内过滤前计数（m032），不再离线数落库行数漏票；
    - 出现过顶部 = 窗口内某轮 `pct_rank>=CS_PCT_BAND_TOP`（`_pct_band` 单源）；
    - 两条件**跨轮取交集**，不要求同一轮；去重后按入组轮数降序取前 `limit`
      （**不要求最新轮仍在榜**——今日实测 8 只，上次误加 latest 过滤砍成 3 只）；

    展示值取**该票最后一次进入终端持续组那一轮**的快照（现价/涨幅/画像
    profile_text 单源），即「我最后看到它的样子」，并在「快照轮次」列如实标注。
    读的是 `v_cs_intraday`（无 next_day_pct，防前视）。
    """
    day, all_rounds = _load_rounds(conn, date)
    if not all_rounds:
        return PanelSnapshot(date=date or "（无数据）", time="", regions=())
    seqs = sorted(all_rounds)
    seq = seqs[-1]
    win = set(seqs[-max(1, rounds) :])

    persist: dict[str, int] = defaultdict(int)
    entered: dict[str, int] = defaultdict(int)  # 窗口内进入终端持续组的轮数
    topped: dict[str, int] = defaultdict(int)  # 窗口内出现顶部的轮数
    last_shown: dict[str, dict[str, Any]] = {}  # 每票最后一次进组的派生快照
    for s in seqs:
        med = _median_pct(all_rounds[s])
        derived = [
            _derive(r, stored_persist(r, persist[str(r["symbol"])] + 1), med)
            for r in all_rounds[s]
        ]
        for r in all_rounds[s]:
            persist[str(r["symbol"])] += 1  # 老行回退用；新行由 stored_persist 直接读落库值
        if s not in win:
            continue
        # 顶部：窗口内任一轮 pct_rank≥阈值即记一次（单源 _pct_band）。
        for d in derived:
            if _pct_band(d) == "顶部":
                topped[str(d["symbol"])] += 1
        # 进组：与终端相同的准入 + 三闸 + 排序 + top3 截断。
        shown = sorted(
            (
                d for d in derived
                if _display_group(d) == _GROUP_PERSIST
                and _display_flow_ok(d)
                and _display_pct_ok(d)
                and _display_noise_ok(d)
            ),
            key=signal_sort_key,
        )[:CS_TOP_PERSIST]
        for d in shown:
            sym = str(d["symbol"])
            entered[sym] += 1
            # 后轮覆盖前轮 ⇒ 最终留下最后一次进组那轮的快照（含当时的 persist）。
            last_shown[sym] = d

    # 两条件跨轮交集，去重；不要求最新轮仍在榜。展示值 = 最后一次进组快照。
    both = [s for s in entered if s in topped and s in last_shown]
    both.sort(key=lambda s: (-entered[s], -topped[s], s))
    selected = both[: max(0, limit)]

    rows: list[dict[str, Any]] = []
    for sym in selected:
        snapshot = last_shown[sym]
        row = _row(snapshot)
        row["快照轮次"] = _hhmm(int(snapshot["round_seq"]))
        row["入组轮数"] = str(entered[sym])
        row["顶部轮数"] = str(topped[sym])
        rows.append(row)

    hhmm = _hhmm(seq)
    note = (
        f"最近 {len(win)} 轮 · 终端展示规则跨轮投影 · 只读 v_cs_intraday（无次日标签）· "
        f"入组轮数=进终端持续组(persist≥{CS_PERSIST_MIN}+资金/涨幅/噪音闸+排序前{CS_TOP_PERSIST})的轮次 · "
        f"轮次取落库进程内计数（m032 与终端同源，老行回退数行数） · "
        f"顶部轮数=pct≥{CS_PCT_BAND_TOP:g} 的轮次 · 两者跨轮取交集（不必同一轮）· "
        f"去重后按入组轮数降序取前 {limit}（不要求最新轮仍在榜）· "
        f"展示值=最后一次进组那轮快照，快照轮次如实标注（profile_text 单源）· "
        f"**不是今日优选**（终端口径非优选口径） · "
        f"{_snapshot_caveat(day, hhmm, last_entry=True)}"
    )
    region = PanelRegion(
        title=f"横截面异动 · 终端持续组 ∩ 顶部（最近{len(win)}轮·入组次数降序 Top{limit}）",
        columns=COLS_CS_TERMINAL,
        rows=tuple(rows),
        note=note,
    )
    return PanelSnapshot(date=day, time=hhmm, regions=(region,))


__all__ = [
    "build_cs_panel",
    "build_cs_persist_panel",
    "build_cs_terminal_panel",
    "COLS_CS_PERSIST",
    "COLS_CS_TERMINAL",
    "INTRADAY_COLS",
]
