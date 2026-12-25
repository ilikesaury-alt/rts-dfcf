"""CLI 候选源解析 + research 输入准备（2026-12-09 从 `__main__.py` 拆出）。

三件事：
  1. `--source` 八种入口（panel / print / view / log / crosssection / cs-persist /
     cs-terminal / demo）→ 统一的 `info` 字典；
  2. 内置样例 `DEMO_ROWS`（零库零网验证整条链路）；
  3. `_prepare_research_inputs`：`@materials` 与正式 research 共用的唯一 prompt 产物。

`__main__.py` re-export 全部名字，既有 monkeypatch `cli._resolve_rows` 与
`cli.DEMO_ROWS` 的测试入口不变。
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from scanner.ai_digest.source import (
    OffboardSourceError,
    connect_readonly,
    latest_print_snapshot,
    latest_signal_date,
    load_baseline_stats,
    load_latest_view_offboard,
    load_offboard_rows,
    render_baseline_text,
)
from scanner.config import now_beijing, resolve_db_path
from scanner.utils import EXTERNAL_FAILURES

#: 内置样例（`--demo`）：零库、零网，用来验证「素材 → 提示词 → 巡检」整条链路。
#: 刻意含一条缺字段行（`accum_5d` 为 None）与一条未登记层，覆盖两条降级路径。
DEMO_ROWS: tuple[dict[str, Any], ...] = (
    {
        "symbol": "SZ300758",
        "name": "七彩化学",
        "tier": "T2",
        "percent": 4.1,
        "accum_5d": 8.42,
        "vol_ratio": 2.31,
        "main_pct": 3.2,
        "amount": 3.2e8,
        "float_cap": 2.53e9,
        "price": 15.2,
        "first_time": "09:47:12",
        "sector": "化工",
        "ff_pct": 5.6,
        "turnover_rate": 8.31,
        "beauty": "暴跌日/深回调",
        "reasons": "启动首日(累计+8.42% 今日+4.10% 量比2.31)；美感:暴跌日/深回调",
    },
    {
        "symbol": "SZ301171",
        "name": "易点天下",
        "tier": "T1",
        "percent": 1.9,
        "accum_5d": None,
        "vol_ratio": 1.85,
        "main_pct": 1.1,
        "amount": 1.1e8,
        "float_cap": 6.8e9,
        "price": 21.4,
        "first_time": "10:06:55",
        "sector": "传媒",
        "ff_pct": 1.1,
        "turnover_rate": 3.02,
        "beauty": "",
        "reasons": "量先动(量比1.85 今日+1.90%)",
    },
    {
        "symbol": "SZ300999",
        "name": "样例票",
        "tier": "T3",
        "percent": 2.5,
        "accum_5d": 3.0,
        "vol_ratio": 1.6,
        "main_pct": 0.4,
        "amount": 0.9e8,
        "float_cap": 1.2e9,
        "price": 9.8,
        "first_time": "13:21:03",
    },
)

DEMO_MARKET = {"market_idx_pct": 1.24, "weak": False}


def _baseline_text(conn: Any, day: str | None) -> str:
    """该信号日**当时可见**的历史基准率（as-of：只统计信号日早于它的标签）。"""
    return render_baseline_text(
        load_baseline_stats(conn, as_of=day or None),
        label_map={"vol_ratio": "量比", "main_pct": "主力净占比", "accum_5d": "5日累计", "amount": "成交额"},
    )


def _resolve_offboard(args: argparse.Namespace, conn: Any) -> dict[str, Any]:
    """榜外异动段（B 段）的区域解析。

    回退链：panel → print → view → log。横截面区已在 AI 读面板入口剔除，
    本函数不再处理多区域合并。
    基准率按**解析出的信号日**现算（`_baseline_text`），不用「今天」—— 否则回放
    历史日时会拿到后来才产生的标签。
    """
    # ⓪ panel 源（**默认优先**）：终端面板原文 —— 唯一同时含 v1 池选 与 沪深飙升三段、
    #    且保留全部列与各区口径的来源。用户口径 =「分析我屏幕上那份」，故 auto 先试它。
    #    ⚠ 只服务 `research` 模式：analyze/transcribe 按设计就是**榜外异动段转述**，
    #      它们吃的是 B 段素材（冻结信号字段），面板行喂不进 `build_materials`。
    if args.source in ("panel", "auto") and args.mode == "research":
        from scanner.ai_digest.panel import load_panel_md

        panel_snap, panel_path = load_panel_md()
        if panel_snap is not None and panel_snap.total:
            return {
                "date": panel_snap.date,
                "rows": [r for reg in panel_snap.regions for r in reg.rows],
                "source": "panel",
                "time": panel_snap.time,
                "market": None,
                "baseline": _baseline_text(conn, panel_snap.date),
                "panel": panel_snap,
                "panel_path": panel_path,
            }
        if args.source == "panel":
            raise OffboardSourceError(
                f"面板原文不可用（{panel_path}）—— 终端还没跑过一轮，或 RTS_PANEL_MD=0 关了存档。"
                " 可加 --source log 读当日榜外过门账。"
            )

    # ① print 源：终端最后一次打印的那几行（含留存行，顺序即屏幕顺序）
    if args.source in ("print", "auto"):
        snap = latest_print_snapshot(conn)
        if snap is not None:
            date, time_str, rows, seq = snap
            return {
                "date": date,
                "rows": rows,
                "source": "print",
                "time": time_str,
                "seq": seq,
                "market": None,
                "baseline": _baseline_text(conn, date),
            }
        if args.source == "print":
            raise OffboardSourceError(
                "offboard_print_snapshot 里没有数据（终端还没跑过榜外异动段，或库里是未迁移的老库）。"
                " 加 --source log 可直接读当日过门账。"
            )

    # ② view 源（桌面版快照）
    view_snap = load_latest_view_offboard(conn)
    if args.source in ("view", "auto") and view_snap is not None:
        date, time_str, rows, market = view_snap
        return {
            "date": date,
            "rows": rows,
            "source": "view",
            "time": time_str,
            "market": market,
            "baseline": _baseline_text(conn, date),
        }
    if args.source == "view":
        raise OffboardSourceError("view_snapshot 里没有可用的榜外异动行（扫描器一轮都没跑过？）")

    # ③ log 源（launch_log 整日累加）
    log_date = args.date or latest_signal_date(conn)
    if not log_date:
        raise OffboardSourceError("offboard_print_snapshot / view_snapshot / offboard_launch_log 都没有数据")
    rows = load_offboard_rows(conn, log_date)
    if not rows:
        raise OffboardSourceError(f"{log_date} 没有过门行（该日榜外段可能整段为空）")
    return {
        "date": log_date,
        "rows": rows,
        "source": "log",
        "time": "",
        "market": None,
        "baseline": _baseline_text(conn, log_date),
    }


#: 主板块送进提示词的列（与终端行逐项同序：代码 名称 价格 涨幅 | [形态] 画像 · 来源）。
_MBL_COLS: tuple[str, ...] = ("价格", "涨幅", "阶段", "形态", "画像", "来源", "人气")
#: 资金异动区的列（终端独立告警段的同一种事实）。
_MBL_FLOW_COLS: tuple[str, ...] = ("增量", "时间", "累计")


def _resolve_mbl(conn: Any, args: argparse.Namespace) -> dict[str, Any]:
    """`--source mbl`：主板连板启动**最近一轮**（读 `mainboard_launch_hit`，m033）。

    与终端同一批票、同一顺序：`observe()` 每轮把**展示集**写入存档并刷新 `last_seen`，
    按最大 `last_seen` 过滤即重建终端最近一轮；排序键与终端展示键一致：
    阶段（拉升→待启动）→ 异动增量↓ → 主力净额↓ → 代码↑（首板/连板仅计数不占展示位）。
    ⚠ 不取「今日累计」：`first_*` 冻结列是进入那一刻的值，与终端当前展示不同。
    """
    from scanner.mainboard_launch_watch import _fmt_heat, _fmt_money_bare, heat_profile, load_hits
    from scanner.mainboard_launch_watch import note as mbl_note

    day = args.date or now_beijing().date().isoformat()
    hits = load_hits(conn, day)
    if hits is None:
        # 「读不了」≠「今天没有」：表未应用/库异常必须报错，不能静默当成 0 只。
        raise OffboardSourceError(
            "主板启动点存档不可读（mainboard_launch_hit）—— 先跑一轮扫描器应用 m033，"
            "或检查库是否被锁；想看终端最近一轮可加 `--source panel`。"
        )
    # `last_seen` 每轮覆盖为当轮时刻；掉出展示的票停留在上一轮 ⇒ 过滤即终端最近一轮。
    last_seen = max((str(h.get("last_seen") or "") for h in hits), default="")
    hits = [h for h in hits if str(h.get("last_seen") or "") == last_seen]
    if not hits:
        # 存档有历史行但今日无最近一轮：**不是错误**（main 侧 exit 0 + 说明）。
        from scanner.ai_digest.panel import PanelSnapshot

        return {
            "date": day,
            "rows": [],
            "source": "mbl",
            "time": "",
            "panel": PanelSnapshot(date=day, time="", regions=()),
            "regions": [],
        }
    heat = heat_profile(conn, day, [str(h.get("symbol") or "") for h in hits])
    rows: list[dict[str, Any]] = []
    for h in hits:
        rows.append(
            {
                "symbol": h["symbol"],
                "name": h["name"],
                "价格": _fmt_price(h.get("last_price")),
                "涨幅": _fmt_pct(h.get("last_percent")),
                "阶段": str(h.get("last_stage") or "—"),
                "形态": f"[{h.get('form') or '?'}]",
                "画像": _terminal_profile(h),
                "来源": str(h.get("source") or "启动画像池"),
                "人气": _fmt_heat(heat.get(str(h.get("symbol") or ""), {})),
                "_flow_surge": h.get("flow_surge"),
                "_main_net": h.get("last_main_net"),
            }
        )
    stage_order = {"拉升": 0, "待启动": 1, "首板": 2, "连板": 3}
    rows.sort(
        key=lambda r: (
            stage_order.get(str(r["阶段"]), 4),
            -float(r.get("_flow_surge") or 0.0),
            -float(r.get("_main_net") or 0.0),
            str(r["symbol"]),
        )
    )
    for r in rows:
        r.pop("_flow_surge", None)
        r.pop("_main_net", None)
    limit = getattr(args, "limit", None)
    if limit and limit > 0:
        rows = rows[:limit]

    from scanner.ai_digest.panel import PanelRegion, PanelSnapshot

    regions: list[PanelRegion] = [
        PanelRegion(
            title=f"主板连板启动 · 最近一轮（{len(hits)} 只）",
            columns=_MBL_COLS,
            rows=tuple(rows),
            note=mbl_note(),
        ),
    ]
    flow_rows: list[dict[str, Any]] = []
    for h in hits:
        delta = h.get("flow_surge")
        if not isinstance(delta, (int, float)):
            continue
        flow_rows.append(
            {
                "symbol": h["symbol"],
                "name": h["name"],
                "增量": _fmt_money_bare(float(delta)),
                "时间": str(h.get("flow_surge_at") or "—"),
                "累计": _fmt_money_bare(h.get("last_main_net")),
            }
        )
    flow_rows.sort(key=lambda r: str(r["时间"]), reverse=True)
    if flow_rows:
        regions.append(
            PanelRegion(
                title="资金异动（相邻快照增量）",
                columns=_MBL_FLOW_COLS,
                rows=tuple(flow_rows),
                note="本区口径（存档 · 相邻 f62 快照增量）：增量 ≥ 3000万即告警，不设准入闸",
            )
        )
    snap = PanelSnapshot(
        date=day,
        time=last_seen.split(" ")[-1] if last_seen else "",
        regions=tuple(regions),
    )
    return {
        "date": day,
        "rows": rows,
        "source": "mbl",
        "time": snap.time,
        "panel": snap,
        "regions": [(reg.title, reg.rows) for reg in snap.regions],
    }


def _fmt_pct(v: Any) -> str:
    """涨幅 → `+4.98%` / `—`（缺值不写 0.00%，避免把「没记到」读成「平盘」）。"""
    return f"{float(v):+.2f}%" if isinstance(v, (int, float)) else "—"


def _fmt_price(v: Any) -> str:
    """价格 → `9.30` / `—`（与终端行同格式）。"""
    return f"{float(v):.2f}" if isinstance(v, (int, float)) else "—"


def _terminal_profile(h: Any) -> str:
    """画像 = 存档里的启动画像 + 最近一轮主力净额（替换首写冻结的主力值）。"""
    from scanner.mainboard_launch_watch import _fmt_money

    profile = str(h.get("profile") or "")
    latest = _fmt_money(h.get("last_main_net"))
    marker = "·主力"
    idx = profile.find(marker)
    if idx < 0:
        return profile
    tail = profile[idx + len(marker) :]
    sep = tail.find("·")
    if sep >= 0:
        return profile[:idx] + "·" + latest + tail[sep:]
    return profile[:idx] + "·" + latest


def _resolve_rows(args: argparse.Namespace) -> dict[str, Any]:
    """→ {"date", "rows", "source", "time", "market", "regions"}。读库失败/无数据抛 `OffboardSourceError`。

    源优先级（`--source print` 默认）：`print`（终端最后一次打印）→ `view`（桌面版快照）
    → `log`（launch_log 整日累加）。逐级回退是为了「今天没跑扫描器」时仍能出结果，
    但**默认永远优先屏幕上的那几只** —— 用户的口径就是「我看到什么就分析什么」。

    横截面层已于 2026-11-24 从 AI 分析整体剔除 —— `regions` 恒为单项（榜外异动段）；
    唯一例外是显式 `--source cs-terminal`（终端展示规则跨轮投影）/ `cs-pick`（终端
    今日优选回放，准入/排序全走 `select_pick` 单源，默认 10 只）（2026-12-10 用户
    决策：旧的 crosssection/cs-persist 两源已删除），两者并列、各标注口径。
    """
    if args.demo:
        demo_rows = [dict(r) for r in DEMO_ROWS]
        return {
            "date": "（内置样例）",
            "rows": demo_rows,
            "source": "demo",
            "time": "",
            "market": DEMO_MARKET,
            "regions": [("榜外异动段", demo_rows)],
        }

    conn = connect_readonly(resolve_db_path())
    if args.source == "mbl":
        info = _resolve_mbl(conn, args)
        conn.close()
        return info
    if args.source in ("cs-terminal", "cs-pick"):
        from scanner.ai_digest.cs_source import build_cs_pick_panel, build_cs_terminal_panel

        try:
            if args.source == "cs-pick":
                # 默认 None ⇒ 走 cs_source.CS_PICK_AI_DEFAULT=10；--limit 才收窄。
                snap = build_cs_pick_panel(conn, limit=args.limit)
            else:
                # limit=None（默认）⇒ 全量展示最近 N 轮所有进组∩顶部分位的票，不截断。
                snap = build_cs_terminal_panel(conn, limit=args.limit, rounds=args.rounds)
        finally:
            conn.close()
        rows = [dict(r) for reg in snap.regions for r in reg.rows]
        return {
            "date": snap.date,
            "rows": rows,
            "source": args.source,
            "time": snap.time,
            "panel": snap,
            "regions": [(reg.title, reg.rows) for reg in snap.regions],
        }
    try:
        sb = _resolve_offboard(args, conn)
        sb["regions"] = [("榜外异动段", sb["rows"])]
        return sb
    finally:
        conn.close()


#: source → 提示词「口径文案」单源（`@materials` 与正式 research 共用）。
#: 必须与 `agent.build_research_prompt` 的 `_cs_origins` 白名单逐字一致，否则会被
#: 静默改写成「终端面板最近一次打印的原文」—— cs-terminal 曾踩过（2026-12-08）。
_RESEARCH_ORIGIN = {
    "mbl": "主板连板启动 · 最近一轮（存档）",
    "cs-terminal": "横截面终端持续组投影",
    "cs-pick": "横截面今日优选回放",
    "panel": "终端面板原文",
    # print/view/log 是 **B 段快照**，不是股票池.md 面板 —— 文案必须如实，
    # 否则模型会把「榜外异动段几行」当成人看到的整份面板（口径与排序都不同）。
    "print": "榜外异动段 · 终端最后一次打印",
    "view": "榜外异动段 · 桌面版快照",
    "log": "榜外异动段 · 当日过门账",
    "demo": "内置样例",
    "auto": "终端面板原文",
}


def _research_origin(source: str) -> str:
    return _RESEARCH_ORIGIN.get(source, "终端面板原文")


#: 非默认池子的口径追加句（只有 `build_research_prompt` 一处拼装 ⇒ 巡检基准同源）。
_EXTRA_HEAD: dict[str, tuple[str, ...]] = {
    "mbl": (
        "本批候选是**主板连板启动**（000/001/002/003/600/601/603/605）的**最近一轮**："
        "与终端屏幕同一轮、同一批票、同一组字段（价格/涨幅/阶段/形态/画像/来源/人气）。",
        "「阶段」取最近一轮（首板/连板/拉升/待启动）；终端按同一顺序分组展示，这里按同一顺序排列。",
        "画像=T-1 启动画像（前20日>0·站上MA20·形态A/B/E·近10日涨停数）+ 主力净额/异动。",
        "「人气」= 近 5 日上榜次数 / 涨停次数 + 当日量比与换手，只作画像，不设准入闸。",
        "工具里的「市场概览」指数是创业板指 —— 本批候选是主板，只能当参考环境。",
    ),
}


def _extra_head(source: str) -> tuple[str, ...]:
    return _EXTRA_HEAD.get(source, ())


def _prepare_research_inputs(
    conn: Any, info: dict[str, Any], args: argparse.Namespace
) -> tuple[Any, list[dict[str, Any]], dict[str, Any] | None, str]:
    """research 输入的**唯一产物**：``(panel, rows, feats, prompt)``。

    `@materials`（给人看的「模型实际收到的提示词」）与正式 research（发模型 +
    幻觉巡检基准）必须调同一个函数 —— 此前两处各拼一次，漂移两次：

      1. origin：`@materials` 传「横截面终端持续组投影」，正式分支写死
         「终端面板原文」⇒ 经 agent 白名单改写成「终端面板最近一次打印的原文」，
         模型被误导以为数据来自股票池.md，而 region note 又说 v_cs_intraday。
      2. features：`@materials` 无 backfill（陈旧票置空），正式分支 backfill=True
         （联网补取真值）⇒ 自检里看到的「5日累计」和模型收到的不是一回事。

    幻觉巡检仍用正式分支返回的同一份 `prompt` 做基准，保持不变。
    """
    from scanner.ai_digest.agent import build_research_prompt
    from scanner.ai_digest.features import build_features

    panel = info.get("panel")
    rows = [dict(r) for reg in panel.regions for r in reg.rows] if panel else [dict(r) for r in info["rows"]]
    feats = None
    if args.prefetch_features:
        try:
            feats = build_features(
                conn,
                [str(r.get("symbol")) for r in rows if r.get("symbol")],
                backfill=True,
                as_of=info.get("date"),
            )
        except EXTERNAL_FAILURES as _e:  # 预加载失败不拦调研
            print(f"[!] 本地特征预加载跳过: {type(_e).__name__}: {_e}", file=sys.stderr)
    prompt = build_research_prompt(
        rows,
        _research_origin(info["source"]),
        panel=panel,
        brief=args.brief,
        features=feats,
        extra_head=_extra_head(info["source"]),
    )
    return panel, rows, feats, prompt


__all__ = [
    "DEMO_MARKET",
    "DEMO_ROWS",
    "_resolve_mbl",
    "_prepare_research_inputs",
    "_research_origin",
    "_resolve_offboard",
    "_resolve_rows",
]
