"""横截面 → AI 调研素材（盘中口径，只读视图）。

2026-12-10 用户决策：只留两个入口 —— `cs-terminal`（终端持续组投影）与
`cs-pick`（终端今日优选回放，默认 10 只）；旧的 `crosssection`（单轮 Top10
快照）与 `cs-persist`（跨轮持续组）已删除。

设计要点：
  - 只读 `v_cs_intraday`（SQL 层物理无 `next_day_pct`，前视不可能）；
  - `persist` 2026-12-10 起落库（m032：进程内过滤前计数，与终端同源）：逐行
    优先读落库值，NULL 老行回退原「数行数」口径；`consistency` / `volume_price` /
    `mkt_median` 不落库 ⇒ 按 `crosssection_view` 的**单源函数**当轮派生，
    画像串只调 `profile_text`，不在本模块重拼；
  - `amount` / `main_delta` / 重进次数不落库 ⇒ 画像对应可选段自动省略（fail-open）；
  - 输出 `PanelSnapshot` 交 `agent.build_research_prompt` —— 幻觉巡检基准天然同源。
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from collections import defaultdict
from typing import Any

from scanner.ai_digest.panel import COLS_CROSSSECTION, PanelRegion, PanelSnapshot
from scanner.ai_digest.source import _freshness
from scanner.config_crosssection import (
    CS_PCT_BAND_MID,
    CS_PERSIST_MIN,
    CS_PICK_MAX_N,
    CS_PICK_STICKY_ROUNDS,
    CS_TOP_PERSIST,
)
from scanner.crosssection_daily import pick_note, select_pick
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

#: AI 侧今日优选默认取 10 只（终端只展示 CS_PICK_MAX_N=5）—— 2026-12-10 用户决策。
#: 复用的是终端的准入/排序口径，不是终端展示条数；`--limit` 可覆盖。
CS_PICK_AI_DEFAULT = 10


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


#: 终端持续组投影的列：入组/高分位轮数 + 快照轮次（展示值取自最后一次进组那轮）。
COLS_CS_TERMINAL: tuple[str, ...] = (
    "代码", "名称", "现价", "涨幅", "快照轮次", "入组轮数", "高分位轮数", "分节", "画像",
)


def build_cs_terminal_panel(
    conn: sqlite3.Connection,
    limit: int | None = None,
    *,
    rounds: int = 5,
    date: str | None = None,
) -> PanelSnapshot:
    """**终端展示规则**的跨轮投影：进过终端持续组 ∧ 进过顶部/中部分位。

    2026-12-07 用户决策：「以终端展示的规则获取数据，把我看到的给 AI；
    不是只读面板最后一轮，也不是纯落库派生」。故逐轮**复用终端同一套判定**：

    - 进入终端持续组 = `persist>=CS_PERSIST_MIN` ∧ 过资金闸/涨幅闸/噪音闸 ∧
      按 `signal_sort_key` 排序取前 `CS_TOP_PERSIST`（与终端 `≡` 块同源）；
      `persist` 取落库的进程内过滤前计数（m032），不再离线数落库行数漏票；
    - 进过顶部/中部 = 窗口内某轮 `pct_rank>=CS_PCT_BAND_MID`（`_pct_band` 单源，
      即顶部或中部；边缘不计）；
    - 两条件**跨轮取交集**，不要求同一轮；去重后按入组轮数降序**全量展示**
      （2026-12-11 用户决策「不要截断，最近 5 轮所有进过组且顶部/中部的都展示」；
      `limit=None` 默认不截断，显式给 `limit` 才取前 N）；
      **不要求最新轮仍在榜**（上次误加 latest 过滤砍成 3 只）；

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
    high_band: dict[str, int] = defaultdict(int)  # 窗口内进过顶部/中部的轮数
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
        # 顶部/中部：窗口内任一轮 pct_rank≥CS_PCT_BAND_MID 即记一次（单源 _pct_band）。
        for d in derived:
            if _pct_band(d) in ("顶部", "中部"):
                high_band[str(d["symbol"])] += 1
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
    both = [s for s in entered if s in high_band and s in last_shown]
    both.sort(key=lambda s: (-entered[s], -high_band[s], s))
    # 默认全量展示（limit=None）：用户口径「最近 N 轮所有进组且顶部/中部的都展示，不截断」。
    selected = both if limit is None else both[: max(0, limit)]

    rows: list[dict[str, Any]] = []
    for sym in selected:
        snapshot = last_shown[sym]
        row = _row(snapshot)
        row["快照轮次"] = _hhmm(int(snapshot["round_seq"]))
        row["入组轮数"] = str(entered[sym])
        row["高分位轮数"] = str(high_band[sym])
        rows.append(row)

    hhmm = _hhmm(seq)
    note = (
        f"最近 {len(win)} 轮 · 终端展示规则跨轮投影 · 只读 v_cs_intraday（无次日标签）· "
        f"入组轮数=进终端持续组(persist≥{CS_PERSIST_MIN}+资金/涨幅/噪音闸+排序前{CS_TOP_PERSIST})的轮次 · "
        f"轮次取落库进程内计数（m032 与终端同源，老行回退数行数） · "
        f"高分位轮数=pct≥{CS_PCT_BAND_MID:g}（顶部或中部）的轮次 · 两者跨轮取交集（不必同一轮）· "
        f"去重后按入组轮数降序{'全量展示（不截断）' if limit is None else f'取前 {limit}'}（不要求最新轮仍在榜）· "
        f"展示值=最后一次进组那轮快照，快照轮次如实标注（profile_text 单源）· "
        f"**不是今日优选**（终端口径非优选口径） · "
        f"{_snapshot_caveat(day, hhmm, last_entry=True)}"
    )
    region = PanelRegion(
        title=(
            f"横截面异动 · 终端持续组 ∩ 顶/中分位（最近{len(win)}轮·入组次数降序·"
            f"{'全量' if limit is None else f'Top{limit}'}）"
        ),
        columns=COLS_CS_TERMINAL,
        rows=tuple(rows),
        note=note,
    )
    return PanelSnapshot(date=day, time=hhmm, regions=(region,))


def build_cs_pick_panel(
    conn: sqlite3.Connection,
    limit: int | None = None,
    *,
    date: str | None = None,
) -> PanelSnapshot:
    """**终端今日优选**的离线回放 → PanelSnapshot（准入/排序/截断全走生产单源）。

    直接调 `crosssection_daily.select_pick`，阈值/排序/不足不硬凑全部复用，不在此
    重写任何判据。⚠ 默认取 `CS_PICK_AI_DEFAULT`=10 只（终端只展示 `CS_PICK_MAX_N`=5）：
    复用的是**准入与排序口径**，不是终端展示条数 —— AI 看的是同一口径下更长的名单。

    粘性窗口（`CS_PICK_STICKY_ROUNDS=3`）是**进程内状态、未落库** ⇒ 从
    `v_cs_intraday` 最近 N 轮重建：候选 = 当轮 p95+ ∪ 最近 N 轮内曾进 p95+ 的票，
    后者用**最后一次在榜时**的快照并标 `pick_stale_rounds`（画像自动显示「掉榜N轮」）。
    `persist` 走 `stored_persist`（m032 落库的进程内过滤前计数，与终端同源）。

    ⚠ 回放 ≠ 同一对象：终端读的是进程内实时状态，这里读的是 DB 最后一次落库轮次；
    盘中跑两者可能差几轮。收盘后跑逐行一致。
    """
    day, rounds = _load_rounds(conn, date)
    if not rounds:
        return PanelSnapshot(date=date or "（无数据）", time="", regions=())
    seqs = sorted(rounds)
    seq = seqs[-1]

    # 与终端 `_build_pick_candidates` 同款：每轮每票 = 一次进 p95+；粘性记最后一次在榜。
    persist: dict[str, int] = defaultdict(int)
    sticky: dict[str, tuple[dict[str, Any], int]] = {}
    for i, s in enumerate(seqs):
        for r in rounds[s]:
            sym = str(r["symbol"])
            persist[sym] = stored_persist(r, persist[sym] + 1)
            sticky[sym] = (r, i + 1)

    current = rounds[seq]
    cur_syms = {str(r["symbol"]) for r in current}
    universe = set(cur_syms)
    if CS_PICK_STICKY_ROUNDS > 0:
        for j in range(max(0, len(seqs) - 1 - CS_PICK_STICKY_ROUNDS), len(seqs) - 1):
            universe |= {str(r["symbol"]) for r in rounds[seqs[j]]}

    med = _median_pct(current)
    cands: list[dict[str, Any]] = []
    for sym in universe:
        last_row, seen_at = sticky.get(sym, (None, 0))
        if last_row is None:
            continue
        d = _derive(last_row, persist[sym], med)
        d["pick_stale_rounds"] = 0 if sym in cur_syms else (len(seqs) - seen_at)
        cands.append(d)

    # 🔴 准入 / 排序 / 截断 / 不足不硬凑全部复用生产单源，本模块不重写判据。
    cap = limit if limit is not None else CS_PICK_AI_DEFAULT
    selected = select_pick(cands, top_n=cap)

    hhmm = _hhmm(seq)
    note = (
        f"终端今日优选离线回放 {day} {hhmm} · 只读 v_cs_intraday（无次日标签）· "
        f"准入/排序/截断复用 crosssection_daily.select_pick（{pick_note()}）· "
        f"候选=当轮 p95+ ∪ 最近{CS_PICK_STICKY_ROUNDS}轮粘性（掉榜票用最后一次在榜快照，画像标「掉榜N轮」）· "
        f"轮次取落库进程内计数（m032 与终端同源，老行回退数行数）· "
        f"AI 看最多 {cap} 只（终端展示 {CS_PICK_MAX_N} 只，口径同、条数不同）· "
        f"{_snapshot_caveat(day, hhmm, last_entry=True)}"
    )
    region = PanelRegion(
        title=f"横截面异动 · 今日优选回放（当轮 p95+ ∪ 粘性{CS_PICK_STICKY_ROUNDS}轮 · 最多{cap}只）",
        columns=COLS_CROSSSECTION,
        rows=tuple(_row(d) for d in selected),
        note=note,
    )
    return PanelSnapshot(date=day, time=hhmm, regions=(region,))


__all__ = [
    "build_cs_terminal_panel",
    "build_cs_pick_panel",
    "COLS_CS_TERMINAL",
    "CS_PICK_AI_DEFAULT",
    "INTRADAY_COLS",
]
