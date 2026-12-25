"""`python -m scanner.ai_digest` —— AI 调研 / 榜外异动段分析（**手动触发**，2026-11-03）。

三种模式（2026-11-03 建包，后续默认改为 `research`）：

- `research`（**默认**）：吃终端面板原文（或 `--symbols` 清单），模型自己调工具查真实
  市场数据，最后按**行动三分组**（现在能买 / 再等等 / 不要碰）给判断。
  这是有意打破本项目「无第二结论源」纪律的产物（个人使用，决策见 AGENTS.md）：
  红线词表在此模式**不生效**，输出是模型主观判断；唯一确定性闸是**幻觉巡检**。
- `analyze`：只对榜外异动段（B 段）素材，按历史分层命中率算账（不落库）。
- `transcribe`：纯转述（云端 `/api/ai-explain` 同款纪律，过全部红线槽位）。

第三种入口：**自选清单批量调研** —— 不吃榜外异动段，把用户指定的代码（≤20 只）
交给 research 调研员，模型自己查数据后出排序与判断。四种给法（后三种容忍文本里
混着名字/日期，只抽 30/00/60/68 开头的 6 位码）：
- `--symbols 300319,300666`（显式给，严格校验，写错当场报）
- `--symbols`（不带值 = 交互粘贴，空行结束）
- `--clipboard`（读 Windows 剪贴板 —— 配合扫描器终端「一键复制」按 c，一条链路）
- `--symbols-file list.txt`
根目录 `python pick.py` 是同款简写（裸代码/无参=交互）。名字用雪球批量报价解
（fail-open 拿不到就用代码本身）；幻觉巡检比对基准 = 工具输出全文；`--out` 落盘纯文本。

数据源（`--source auto` 默认），research 模式按此优先级逐级回退：
- `panel`（**默认首选，2026-11-11**）：`股票池.md` 面板原文 —— 唯一同时含 `v1 池选` 与
  `沪深飙升` 三段、且**保留全部列与各区口径**的来源（`ai_digest/panel.py` 按渲染侧列规格
  反过来切格）。模型因此看到的是「屏幕上那份列表」，而不是一个扁平代码清单。
  只有 research 模式用它：analyze/transcribe 按设计是**榜外异动段转述**。
- `print`：`offboard_print_snapshot` 终端最后一次打印的榜外行（含留存行、屏幕顺序）；
- `view`：`view_snapshot` 桌面版快照（含留存行、实时值、入选理由、板块）；
- `log`：`offboard_launch_log` 最新信号日（信号值冻结快照，无留存行）。
面板文件还没生成（终端一轮都没跑）⇒ 自动回退 print → view → log，不报错。

为什么是命令而不是「终端每轮自动打」：主循环 60s 一轮、单线程串行渲染 ⇒ 自动出网会让
「刷新频率 = 计费频率」，且一次外呼会把扫描节拍拖慢。本命令只有人敲才出网。

归档（2026-11-13，人工复盘用）：每次跑出报告自动留一份纯文本到
`logs/ai_digest/YYYY-MM-DD/HHMMSS_<mode>_<source>.md`（按发起时刻分目录，同秒加序号，
不覆盖旧档案）；`--no-archive` 关闭、`--archive-dir` 改路径。**只归档不回灌**：
档案不进库/飞书/主循环，也不进任何提示词，更不含次日绩效（防前视）。
`--demo` / `--materials` / 无凭据 / 上游失败不产生档案（那些没有模型报告）。

退出码：0 成功 / 1 未配置凭据 / 2 上游失败 / 3 触红线被拦（仅 transcribe 模式）/
4 读库失败或无数据 / 5 幻觉巡检发现编造数字（结果已打印，但退出码让你能脚本化拦截）。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any

from scanner.ai_digest.archive import DEFAULT_ARCHIVE_DIR
from scanner.ai_digest.cli_input import (  # noqa: F401 - re-export：测试与外部入口沿用 __main__ 路径
    MAX_SYMBOLS,
    _interactive_symbols,
    _read_clipboard_text,
    _read_text_file,
    _resolve_input_symbols,
    _resolve_names,
    _skip_note,
    extract_symbols_from_text,
    normalize_user_symbols,
)
from scanner.ai_digest.decisions import audit_decisions, parse_decisions
from scanner.ai_digest.guard import REFUSAL, is_redlined
from scanner.ai_digest.material import (
    build_materials,
    merge_materials,
    render_material_items,
    render_materials_block,
    unverified_numbers,
)
from scanner.ai_digest.report import (
    _RULE,
    LABELS,
    _archive_report,
    _emit,
    _force_utf8_stdout,
    _save_report,
    _unverified_note,
)
from scanner.ai_digest.source import (
    OffboardSourceError,
    connect_readonly,
    snapshot_age_minutes,
)
from scanner.ai_digest.source import _freshness as _source_freshness
from scanner.ai_digest.sources import (  # noqa: F401 - re-export：测试与 CLI 入口沿用 __main__ 路径
    DEMO_MARKET,
    DEMO_ROWS,
    _prepare_research_inputs,
    _research_origin,
    _resolve_offboard,
    _resolve_rows,
)
from scanner.config import OFFBOARD_DISPLAY_TOP, now_beijing, resolve_db_path
from scanner.utils import EXTERNAL_FAILURES


def _freshness(time_str: str, date_str: str = "") -> str:
    """CLI 入口：注入本模块时钟（既有测试 monkeypatch `cli.now_beijing`）。"""
    return _source_freshness(time_str, date_str, now=now_beijing())


#: 调研循环退出原因 → 终端/stderr 提示（与 `agent._evidence_banner` 同一套口径：
#: 预算有三条出口，每条都要有自己的说法，不能混写成一句「预算用尽」）。
_STOP_NOTES: dict[str, str] = {
    "time": "；⚠ 时间预算用尽",
    "budget_calls": "；⚠ 工具调用预算用尽",
    "budget_rounds": "；⚠ 轮数预算用尽",
    "model_concluded": "",
}


def _stop_note(result: Any) -> str:
    """stderr 一行总结里追加的确定性标记（截断也在这里说）。"""
    note = _STOP_NOTES.get(str(getattr(result, "stop_reason", "model_concluded")), "")
    if getattr(result, "truncated", False):
        note += "；⚠ 输出被截断"
    return note


def _run_symbols(args: argparse.Namespace) -> int:
    """`--symbols` 入口：自选清单批量调研（research 模式专属，不读榜外段）。"""
    from scanner.ai_digest.llm import AIUpstreamError, magpie_config

    if args.mode != "research":
        print("[!] --symbols 只支持 --mode research（默认）；analyze/transcribe 的数据源是榜外异动段。")
        return 3

    try:
        symbols, notes = _resolve_input_symbols(args)
    except (ValueError, OSError) as e:
        print(f"[!] {e}")
        return 3
    if not symbols:
        print("[!] 没解析到任何股票代码。")
        return 3
    if len(symbols) > MAX_SYMBOLS:
        print(f"[!] 一次最多 {MAX_SYMBOLS} 只（当前 {len(symbols)} 只），请分批或加 --limit N。")
        return 3
    # `--limit N` 取面板顺序的前 N 只（面板顺序 = 优先级顺序，先砍后面的）。
    limit = getattr(args, "limit", None)
    if limit and limit > 0 and len(symbols) > limit:
        notes = [*notes, f"清单共 {len(symbols)} 只，按 --limit 只取前 {limit} 只"]
        symbols = symbols[:limit]

    cfg = magpie_config()
    if cfg is None:
        print("[!] 未配置模型服务凭据（MAGPIE_BASE_URL / MAGPIE_API_KEY / MAGPIE_MODEL）。")
        print("    放 .env 后重试。")
        return 1

    from scanner.ai_digest.agent import build_research_prompt, run_research
    from scanner.ai_digest.features import build_features
    from scanner.ai_digest.material import unverified_numbers
    from scanner.ai_digest.research import ResearchContext

    print(f"[i] 自选清单 {len(symbols)} 只（模型 {cfg.model}，最多 {args.max_calls} 次工具调用）…", file=sys.stderr)
    for note in notes:
        print(f"[i] 来源：{note}", file=sys.stderr)
    names = _resolve_names(symbols)
    named = {s: n for s, n in names.items() if n != s}
    if named:
        print("[i] " + "、".join(f"{s} {n}" for s, n in named.items()), file=sys.stderr)

    conn = connect_readonly(resolve_db_path())
    try:
        ctx = ResearchContext(conn=conn)
        rows = [{"symbol": s, "name": names.get(s, s)} for s in symbols]
        # 与主流程同源：同一份 prompt 既发模型又当巡检基准；`prefetch_features=False`
        # 避免 run_research 再算一遍特征导致基准漂移。此前只拿 tool_output_blob 比对，
        # 提示词里的本地特征数字全被误判成编造。
        feats = None
        if getattr(args, "prefetch_features", True):
            try:
                feats = build_features(conn, symbols, backfill=True)
            except EXTERNAL_FAILURES as e:
                print(f"[!] 本地特征预加载跳过: {type(e).__name__}: {e}", file=sys.stderr)
        user_prompt = build_research_prompt(
            rows,
            "用户指定的自选清单",
            brief=getattr(args, "brief", False),
            features=feats,
        )
        try:
            result = run_research(
                cfg,
                rows,
                ctx,
                max_rounds=args.max_rounds,
                max_calls=args.max_calls,
                max_seconds=getattr(args, "max_seconds", None),
                # `_run_symbols` 会被测试直接喂手工构造的 Namespace（没有 brief 字段）；
                # 与上面 `limit = getattr(args, "limit", None)` 同款防御，避免 AttributeError。
                brief=getattr(args, "brief", False),
                origin="用户指定的自选清单",
                summarize_always=getattr(args, "summarize_always", False),
                user_prompt=user_prompt,
                prefetch_features=False,
            )
        except AIUpstreamError as e:
            print(f"[!] {e}")
            return 2
    finally:
        conn.close()

    # 幻觉巡检基准 = 模型实际收到的提示词 + 全部工具输出（与主流程一致）。
    # ⚠ 只核**正文**（`result.body`）：报告头的确定性警示是代码写的，里面的秒数/轮数
    #   本就查无出处，拿整份 `text` 去核会每次误报「编造数字」。
    unverified = unverified_numbers(result.body, user_prompt + "\n" + result.tool_output_blob)

    audit = audit_decisions(parse_decisions(result.body, keep_duplicates=True), symbols)
    if not audit.ok:
        print(f"[!] 结构化检查：{audit.text()}", file=sys.stderr)

    # 与主流程同一个归档点：拿到模型输出就留档，json / 文本两出口只留一份。
    _archive_report(
        args,
        title="自选清单 · AI 调研",
        mode="research",
        source="symbols",
        source_desc="自选清单 " + "、".join(f"{s} {names.get(s, s)}" for s in symbols),
        model=cfg.model,
        total=len(symbols),
        shown=len(symbols),
        text=result.text,
        unverified=unverified,
        tool_summary=result.tool_summary(),
    )

    if args.json:
        _emit(
            {
                "ok": True,
                "mode": "research",
                "source": "symbols",
                "label": LABELS["research"],
                "text": result.text,
                "unverified_numbers": unverified,
                "tool_summary": result.tool_summary(),
                "budget_exhausted": bool(getattr(result, "budget_exhausted", False)),
                "stop_reason": str(getattr(result, "stop_reason", "model_concluded")),
                "truncated": bool(getattr(result, "truncated", False)),
                "time_exhausted": bool(getattr(result, "time_exhausted", False)),
                "tool_failures": list(getattr(result, "tool_failures", ())),
                "skipped_calls": int(getattr(result, "skipped_calls", 0)),
                "decisions": [
                    {"symbol": d.symbol, "name": d.name, "group": d.group} for d in parse_decisions(result.body)
                ],
                "decision_audit": {
                    "out_of_pool": list(audit.out_of_pool),
                    "duplicates": list(audit.duplicates),
                    "unmentioned": list(audit.unmentioned),
                },
                "symbols": [{"symbol": s, "name": names.get(s, s)} for s in symbols],
            }
        )
        return 5 if unverified else 0

    print(_RULE)
    print("自选清单 · AI 调研")
    print(LABELS["research"])
    print(_RULE)
    print(
        f"清单：{'、'.join(f'{s} {names.get(s, s)}' for s in symbols)}"
        f" · {len(result.tool_calls)} 次工具调用 / {result.rounds} 轮"
    )
    print()
    print(result.text)
    if unverified:
        print()
        print(_unverified_note(unverified))
    if result.tool_calls:
        print()
        print(f"模型自己查了这些（{result.tool_summary()}）：")

    out_path = getattr(args, "out", None)
    if out_path:
        _save_report(out_path, symbols, names, result, unverified)
        print(f"\n[i] 报告已存 {out_path}")
    return 5 if unverified else 0


def _load_env() -> None:
    """`.env`（`RTS_ENV_FILE` 可指路径）—— 与 `unified_scanner.py` 同款加载方式。"""
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - 环境相关
        return
    env_file = os.environ.get("RTS_ENV_FILE")
    if env_file:
        load_dotenv(env_file)
    else:
        load_dotenv()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m scanner.ai_digest",
        description=(
            "AI 调研（手动触发）：默认 research=吃终端面板原文(v1 池选+沪深飙升)，"
            "模型自己联网查数据后按行动三分组给判断；--source cs-terminal=终端持续组投影；"
            "--source cs-pick=终端今日优选回放（复用 select_pick，默认 10 只）；"
            "analyze/transcribe=榜外异动（B 段）的算账/纯转述"
        ),
    )
    p.add_argument(
        "--mode",
        choices=("research", "analyze", "transcribe"),
        default="research",
        help="research=模型自己查真实市场数据后给判断（默认）；analyze=按历史基准率算账；transcribe=纯转述",
    )
    p.add_argument(
        "--symbols",
        nargs="?",
        const="",
        help=("自选清单：给代码（--symbols 300319,300666）或直接给剪贴板内容；只写 --symbols 不带值 = 交互粘贴模式"),
    )
    p.add_argument(
        "--clipboard",
        action="store_true",
        help="从 Windows 剪贴板读清单（配合终端「一键复制」按 c 用；文本里的名字/日期会自动跳过）",
    )
    p.add_argument("--symbols-file", help="从文本文件读清单（一行一个代码或名字）")
    p.add_argument("--out", help="额外把报告存到该文件（默认只打印 + 自动归档）")
    p.add_argument(
        "--no-archive",
        dest="no_archive",
        action="store_true",
        help=f"不自动归档（默认每次出报告都存一份到 {DEFAULT_ARCHIVE_DIR}/YYYY-MM-DD/）",
    )
    p.add_argument(
        "--archive-dir",
        default=None,
        help=f"归档根目录（默认 {DEFAULT_ARCHIVE_DIR}）",
    )
    p.add_argument(
        "--brief",
        action="store_true",
        help="简洁报告：每票一行、最多 12 行，不打印查询记录/素材核对表（幻觉巡检与红线照旧）",
    )
    p.add_argument(
        "--summarize-always",
        action="store_true",
        help="research 模式：结论一律由独立的「总结器」重写一遍（更简洁，但多一次调用 ≈ 慢 20~30s）",
    )
    p.add_argument("--max-rounds", type=int, default=8, help="research 模式最多几轮工具调用（默认 8）")
    p.add_argument("--max-calls", type=int, default=30, help="research 模式最多几次工具调用（默认 30）")
    p.add_argument(
        "--max-seconds",
        type=float,
        default=240.0,
        help="research 模式总时长预算（秒，默认 240；<=0 关闭）。到点不再开新一轮，用已有证据收尾"
        "（次数预算拦不住单轮 157s 的抖动）",
    )
    p.add_argument(
        "--max-age-min",
        type=float,
        default=0.0,
        help="数据源硬时效闸（分钟，默认 0=关闭）：快照超过该年龄直接退出 3，"
        "不再给判断。log 整日账没有时刻，不参与判定",
    )
    p.add_argument(
        "--no-prefetch-features",
        dest="prefetch_features",
        action="store_false",
        help="research 模式：不把本地特征（5日/10日累计、距20日高点、量能、最近2条公告）"
        "预加载进提示词，改由模型自己调 get_kline/get_announcements（默认预加载）",
    )
    p.add_argument(
        "--source",
        choices=("auto", "panel", "print", "view", "log", "cs-terminal", "cs-pick", "mbl"),
        default="auto",
        help="auto/panel=终端面板原文（股票池.md：v1 池选 + 沪深飙升三段，保留全部列与各区口径）；"
        "print=终端最后一次打印的榜外行；view=桌面版 view_snapshot；log=launch_log 整日过门账；"
        "cs-terminal=进过终端持续组 ∧ 进过顶部分位的跨轮投影（终端展示规则逐轮筛）；"
        "cs-pick=终端今日优选回放（当轮 p95+ ∪ 粘性3轮，准入/排序/截断全走 select_pick 单源，"
        "默认 10 只；终端只展示 5 只）；"
        "mbl=主板连板启动**最近一轮**（读 mainboard_launch_hit 存档，按 last_seen 取最后一轮，字段与终端相同）。"
        "cs-* 均只读 v_cs_intraday·无次日标签·显式指定才出；面板源 ≡ 区仍剔除（2026-11-24 决策）",
    )
    p.add_argument("--date", help="信号日 YYYY-MM-DD（仅 log 源；默认取最新）")
    p.add_argument(
        "--rounds",
        type=int,
        default=10,
        help="cs-terminal 专属：看最近几轮的持续组（默认 10 轮 ≈ 10 分钟；其他源忽略）",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            f"只分析前 N 只（自选清单模式：取面板顺序的前 N 只；榜外段模式：段内顺序前 N 只，"
            f"默认 {OFFBOARD_DISPLAY_TOP}）"
        ),
    )
    p.add_argument("--materials", action="store_true", help="只打素材（逐项 id|label|value），不出网")
    p.add_argument("--demo", action="store_true", help="用内置样例跑（零库零网）")
    p.add_argument("--json", action="store_true", help="机器可消费输出（含 unverified_numbers 幻觉巡检结果）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    args = _parse_args(argv)
    _load_env()

    if args.symbols is not None or args.clipboard or args.symbols_file:
        return _run_symbols(args)

    # `--source mbl` 的素材是启动点存档行，analyze/transcribe 的素材模板（B 段字段）读不进去，
    # 硬跑只会得到一份全空的分析 —— 与 `--symbols` 同款显式拒绝（exit 3）。
    if args.source == "mbl" and args.mode != "research":
        print("[!] --source mbl 只支持 --mode research（analyze/transcribe 的数据源是榜外异动段）。")
        return 3

    t0 = time.monotonic()
    try:
        info = _resolve_rows(args)
    except OffboardSourceError as e:
        print(f"[!] {e}")
        return 4
    t_resolve = time.monotonic()

    # `--source mbl` 空候选 = 今日没有进入过启动点的票：**不调模型**（没有输入就没有分析）。
    # 这不是错误（面板式输入的「最近一轮」见 `--source panel`），故 exit 0 + 结构化输出。
    if info["source"] == "mbl" and not info["rows"]:
        if args.json:
            _emit(
                {
                    "ok": True,
                    "mode": args.mode,
                    "source": "mbl",
                    "candidates": 0,
                    "text": "",
                    "note": "今日无主板连板启动记录（扫描器没跑 / 当日无首板或待启动 / 存档关闭）",
                }
            )
        else:
            print(f"[i] {info['date']} 没有主板连板启动记录（最近一轮为空）。")
            print("    可能原因：扫描器没跑（本区只在交易时段每轮落库）、当日无首板/待启动、或 RTS_MB_PERSIST=0。")
            print("    想看终端最近一轮（面板原文）可加 `--source panel`。")
        return 0

    # 硬时效闸（研究模式、非 --materials/--demo）：行情已变就别再给「现在」的判断。
    # log 整日账没有时刻（time=""）⇒ 不参与，避免把刻意的历史回放挡掉。
    if args.mode == "research" and not args.materials and not args.demo and args.max_age_min > 0:
        age = snapshot_age_minutes(str(info.get("date") or ""), str(info.get("time") or ""))
        if age is not None and age > args.max_age_min:
            print(
                f"[!] 数据源已过期：{age:.0f} 分钟前（阈值 {args.max_age_min:g} 分钟）—— "
                "行情已变，不据此给判断。可 `--max-age-min 0` 关闭，或先跑一轮扫描器。",
                file=sys.stderr,
            )
            return 3

    # 素材：横截面层已从 AI 分析剔除（2026-11-24），仅剩榜外段单区。
    _lim = args.limit if args.limit and args.limit > 0 else OFFBOARD_DISPLAY_TOP
    _regions = info.get("regions") or [("榜外异动段", info["rows"])]
    _parts: list[tuple[str, Any]] = [
        (
            _label,
            build_materials(
                info["date"],
                _rows,
                limit=_lim,
                mode=args.mode,
                market=info.get("market"),
                baseline=info.get("baseline"),
            ),
        )
        for _label, _rows in _regions
    ]
    mats = merge_materials(_parts)
    # 面板源的「共 N 只 / 本次 M 只」必须与**模型实际收到的**一致（`--limit` 按每区截断）。
    # 不能用 `build_materials` 的 `mats.symbols` —— 那是 B 段素材口径，面板行喂不进它。
    if info["source"] in ("panel", "cs-terminal", "cs-pick", "mbl") and info.get("panel") is not None:
        _panel = info["panel"]
        _lim2 = args.limit if args.limit and args.limit > 0 else None
        total = _panel.total
        shown = sum(min(len(r.rows), _lim2) if _lim2 else len(r.rows) for r in _panel.regions)
        if _lim2:
            from scanner.ai_digest.panel import limit_per_region

            info["panel"] = limit_per_region(_panel, _lim2)
    else:
        shown = sum(len(p.symbols) for _, p in _parts)
        total = sum(len(r) for _, r in _regions)
    source_desc = {
        "panel": f"面板原文 {info['date']} {info['time']}"
        f"（{info.get('panel_path')} · {(len(info['panel'].regions) if info.get('panel') else 0)} 个区 · "
        f"含 v1 池选与沪深飙升三段）{_freshness(info.get('time') or '', info['date'])}",
        "print": f"offboard_print_snapshot {info['date']} {info['time']} seq={info.get('seq') or '—'}"
        f"（终端最后一次打印的行，顺序即屏幕顺序）{_freshness(info.get('time') or '', info['date'])}",
        "view": f"view_snapshot {info['date']} {info['time']}（桌面版快照 · 含留存行/实时值）",
        "log": f"offboard_launch_log {info['date']}（整日过门账 · 信号值冻结快照）",
        "cs-terminal": f"横截面终端持续组∩顶部分位 {info['date']} {info['time']}"
        f"（v_cs_intraday · 最近 {args.rounds} 轮 · 终端展示规则逐轮筛 · 无次日标签）"
        f"{_freshness(info.get('time') or '', info['date'])}",
        "mbl": f"mainboard_launch_hit {info['date']}（最近一轮 {info.get('time') or '—'}）"
        f"（只读存档 · 字段与终端相同）{_freshness(info.get('time') or '', info['date'])}",
        "cs-pick": f"横截面今日优选回放 {info['date']} {info['time']}"
        f"（v_cs_intraday · 当轮 p95+ ∪ 粘性3轮 · 复用 select_pick 准入/排序/截断 · 无次日标签）"
        f"{_freshness(info.get('time') or '', info['date'])}",
        "demo": "内置样例",
    }[info["source"]]
    # ⚠ 默认模式是 research，别把它标成「AI 转述」（那是 transcribe 的标题）。
    # research 模式的输入可以是「面板原文」（v1 池选 + 沪深飙升三段）或自选清单，
    # 都不再只是榜外异动段 ⇒ 标题按实际来源写，别让报告标题与内容对不上。
    # 提前到这里：归档文件与终端报告共用同一个标题（单一来源）。
    _research_title = {
        "panel": "终端面板 · AI 调研（v1 池选 + 沪深飙升）",
        "cs-terminal": f"横截面终端持续组∩顶部分位 · AI 调研（最近{args.rounds}轮·终端展示规则）",
        "mbl": "主板连板启动 · AI 调研（最近一轮 · 读存档）",
        "cs-pick": "横截面今日优选回放 · AI 调研（复用 select_pick）",
    }.get(info["source"], "自选清单 · AI 调研")
    report_title = {
        "analyze": "榜外异动 · AI 综合分析",
        "research": _research_title,
        "transcribe": "榜外异动 · AI 转述",
    }.get(args.mode, "榜外异动 · AI 分析")

    if args.materials:
        print(f"模式 {args.mode} · 数据源 {source_desc} · 共 {total} 行 · 本次 {shown} 只")
        if info["source"] in ("panel", "cs-terminal", "cs-pick", "mbl") and args.mode == "research":
            # 面板/横截面源下 `build_materials` 那套 B 段素材字段（tier/percent/vol_ratio…）是空的 ——
            # 面板列名与 B 段列名不是一套。这里直接打**模型真正会收到的提示词**，
            # 那才是「素材」在 research 模式下的含义。
            # 与正式 research 调同一函数 —— 两处各拼一次正是「自检看着对、
            # 模型实际收到另一份」的漂移入口（细节见 _prepare_research_inputs）。
            _c = connect_readonly(resolve_db_path())
            try:
                _, _, _, _prompt = _prepare_research_inputs(_c, info, args)
            finally:
                _c.close()
            print("")
            print(_prompt)
            return 0
        print(render_material_items(mats))
        return 0

    from scanner.ai_digest.llm import AIUpstreamError, magpie_config, transcribe

    cfg = magpie_config()
    if cfg is None:
        if args.json:
            _emit({"ok": False, "error": {"code": "AI_UNAVAILABLE", "message": "未配置 MAGPIE_* 三个环境变量"}})
        else:
            print("[!] 未配置模型服务凭据（MAGPIE_BASE_URL / MAGPIE_API_KEY / MAGPIE_MODEL）。")
            print("    放 .env 后重试；只想看素材可加 --materials（不出网）。")
            print(f"\n[素材] 模式 {args.mode} · {source_desc} · 共 {total} 行 · 本次 {shown} 只")
            print(render_materials_block(mats))
        return 1

    tool_summary = ""
    # `--json` 出口对 analyze/transcribe 也会读 `result.summarized`；没有 research
    # 分支给它赋值时，仅靠 getattr(result, ...) 仍会 UnboundLocalError。
    result: Any = None
    try:
        if args.mode == "research":
            # research 模式：模型自己调工具查真实数据（agent.run_research）。
            # 提示词由 `agent.build_research_prompt` **单一构造**，同一份文本同时用于
            # ① 发给模型 ② 幻觉巡检的比对基准 —— 两处各自拼一份就会漂移（历史上
            #    CLI 用 analyze 模板当基准，模型从未见过的 ff_pct 数字被判「没编造」）。
            from scanner.ai_digest.agent import run_research
            from scanner.ai_digest.research import ResearchContext

            t_prep0 = time.monotonic()
            print(
                f"[i] 调研模式：模型将自行调用工具查市场数据（模型 {cfg.model}，最多 {args.max_calls} 次调用）…",
                file=sys.stderr,
            )
            # `--limit` 与 rows/features/origin/prompt 全部由 `_prepare_research_inputs`
            # 一次算好，`@materials` 复用同一份产物（漂移入口见该函数 docstring）。
            conn = connect_readonly(resolve_db_path())
            try:
                panel, rows_for_model, _feats, user_prompt_research = _prepare_research_inputs(conn, info, args)
                t_prep1 = time.monotonic()
                # ⚠ 工具自己懒加载雪球 session（`ResearchContext.get_session`）——
                #   适配器没有公开 session 属性，取 `.session` 会 AttributeError。
                # `as_of` = 信号日：回放历史日时，工具/特征只许看到该日收盘前已知的标签。
                ctx = ResearchContext(conn=conn, as_of=info.get("date"))
                result = run_research(
                    cfg,
                    rows_for_model,
                    ctx,
                    max_rounds=args.max_rounds,
                    max_calls=args.max_calls,
                    max_seconds=args.max_seconds,
                    brief=args.brief,
                    panel=panel,
                    user_prompt=user_prompt_research,
                    summarize_always=args.summarize_always,
                    # 已在上面的 `user_prompt_research` 里预加载过；再让 run_research 算一遍
                    # 既浪费一次全表查询，又会因两条路径算出的特征不同而让巡检基准漂移。
                    prefetch_features=False,
                )
                t_done = time.monotonic()
            finally:
                conn.close()
            text = result.text
            tool_summary = result.tool_summary()
            tool_blob = result.tool_output_blob
            print(
                f"[i] 耗时：取数 {t_resolve - t0:.1f}s / 特征·提示词 {t_prep1 - t_prep0:.1f}s / 模型+工具 {t_done - t_prep1:.1f}s",
                file=sys.stderr,
            )
            print(
                f"[i] 调研完成：{len(result.tool_calls)} 次工具调用 / {result.rounds} 轮"
                f"（报告：{'总结器重构' if result.summarized else '调研阶段直出'}"
                f"{_stop_note(result)}）",
                file=sys.stderr,
            )

        else:
            tool_blob = ""
            print(f"[i] 已发出请求（模式 {args.mode} · 模型 {cfg.model}；实测单次 10~90s，请稍等）…", file=sys.stderr)
            text = transcribe(cfg, mats, mode=args.mode, brief=args.brief)
    except AIUpstreamError as e:
        if args.json:
            _emit({"ok": False, "error": {"code": "AI_UPSTREAM", "message": str(e)}})
        else:
            print(f"[!] {e}")
            print(f"\n[素材] 模式 {args.mode} · {source_desc} · 共 {total} 行 · 本次 {shown} 只")
            print(render_materials_block(mats))
        return 2

    redlined = False
    if args.mode == "transcribe":
        redlined = is_redlined(text)
        if redlined:
            # 日志只记「发生过一次拒答」，不记模型原文（避免红线内容进日志/终端回滚缓冲区）。
            print("[!] 转述触及红线，已整段替换为拒答文案（模型原文不展示）。")
            text = REFUSAL

    # 幻觉巡检（两种模式都跑；analyze 模式它是唯一的确定性闸）。
    from scanner.ai_digest.llm import build_messages

    if args.mode == "research":
        # research 的比对基准 = **模型实际收到的提示词**（同一份）+ 全部工具输出。
        # 不再用 `build_messages(mats, ...)` —— 那是 analyze/transcribe 的素材模板，
        # research 模式下模型收不到它 ⇒ 拿它当基准会放过「模型编了它从未见过的字段」
        # （实测 ff_pct=7.77 / price=10.0 / first_time=09:45:00 全被漏判）。
        check_blob = user_prompt_research + chr(10) + tool_blob
    else:
        check_blob = build_messages(mats, args.mode, brief=args.brief)[1]["content"]
    # 同上：research 模式只核正文；analyze/transcribe 没有 banner 概念，逐字不变。
    unverified = unverified_numbers(getattr(result, "body", text), check_blob)

    # 结构校验（research）：池外票 / 重复分组 / 未覆盖 —— 确定性判定，不依赖模型。
    audit = None
    if args.mode == "research":
        _pool = [str(r.get("symbol")) for r in rows_for_model if r.get("symbol")]
        audit = audit_decisions(parse_decisions(getattr(result, "body", text), keep_duplicates=True), _pool)
        if not audit.ok:
            print(f"[!] 结构化检查：{audit.text()}", file=sys.stderr)

    # 归档挂在「拿到模型输出 + 巡检完成」这一个点上，早于 json / brief / 长报告三处出口
    # ⇒ 每次跑完只留一份档案，且三种出口的档案内容同源。
    _archive_report(
        args,
        title=report_title,
        mode=args.mode,
        source=info["source"],
        source_desc=source_desc,
        model=cfg.model,
        total=total,
        shown=shown,
        text=text,
        unverified=unverified,
        tool_summary=tool_summary,
        # ⚠ 归档带素材（2026-11-16）：输入源若是「只保留最近一次快照」的文件
        #   （股票池.md），面板一被下一轮覆盖，报告的输入就再也找不回来
        #   ⇒ 报告成了无法核对的孤本。存进档案即可随时复算。
        materials=check_blob,
        redlined=redlined,
    )

    if args.json:
        _emit(
            {
                "ok": True,
                "mode": args.mode,
                "source": info["source"],
                "label": LABELS[args.mode],
                "text": text,
                "redlined": redlined,
                "cached": False,
                "unverified_numbers": unverified,
                "tool_summary": tool_summary,
                "summarized": bool(getattr(result, "summarized", False)),
                "budget_exhausted": bool(getattr(result, "budget_exhausted", False)),
                "stop_reason": str(getattr(result, "stop_reason", "model_concluded")),
                "truncated": bool(getattr(result, "truncated", False)),
                "time_exhausted": bool(getattr(result, "time_exhausted", False)),
                "tool_failures": list(getattr(result, "tool_failures", ())),
                "skipped_calls": int(getattr(result, "skipped_calls", 0)),
                "decisions": (
                    [
                        {"symbol": d.symbol, "name": d.name, "group": d.group}
                        for d in parse_decisions(getattr(result, "body", text))
                    ]
                    if args.mode == "research"
                    else []
                ),
                "decision_audit": (
                    {
                        "out_of_pool": list(audit.out_of_pool),
                        "duplicates": list(audit.duplicates),
                        "unmentioned": list(audit.unmentioned),
                    }
                    if audit is not None
                    else None
                ),
                "materials": [{"id": i.id, "label": i.label, "value": i.value} for i in mats.items],
                "missing": list(mats.missing),
                "generatedFrom": {
                    "date": info["date"],
                    "time": info.get("time") or None,
                    "print_seq": info.get("seq"),
                    "brief": args.brief,
                    "symbols": list(mats.symbols),
                },
            }
        )
        if redlined:
            return 3
        return 5 if unverified else 0

    # `--brief`：一屏报告（不打印查询记录 / 素材核对表）。幻觉巡检与红线照旧，
    # 只是把「命令侧附加内容」收起来；`--out` 落的是这一份，不是原来的长报告。
    if args.brief:
        brief_lines = [
            _RULE,
            report_title,
            LABELS[args.mode],
            _RULE,
            f"数据源 {source_desc} · 共 {total} 行 · 本次 {shown} 只",
            "",
            text,
        ]
        if unverified:
            brief_lines += ["", _unverified_note(unverified)]
        report = "\n".join(brief_lines) + "\n"
        if args.out:
            if unverified:
                # 巡检失败也落盘，但注记提到首行（自动化转发只取文件不看退出码）
                Path(args.out).write_text(_unverified_note(unverified) + "\n\n" + report, encoding="utf-8")
                print(f"[报告] {args.out}（⚠ 含未核实数字，注记已置于首行）", file=sys.stderr)
            else:
                Path(args.out).write_text(report, encoding="utf-8")
                print(f"[报告] {args.out}", file=sys.stderr)
        print(report, end="")
        if redlined:
            return 3
        return 5 if unverified else 0

    # 长报告的 `--out` 以前引用了只在 brief 分支里定义的 `report` ⇒ 不带 --brief 时
    # NameError（COMMANDS.md 里正好有这条命令）。这里把终端头部单独组装一次，
    # 打印与落盘共用同一份文本；归档全文由 `_archive_report` 独立写盘，两者不混。
    long_lines = [
        _RULE,
        report_title,
        LABELS[args.mode],
        _RULE,
        f"数据源 {source_desc} · 共 {total} 行 · 本次 {shown} 只（按面板/快照顺序，不跨区排名）",
        "",
        text,
    ]
    if unverified:
        long_lines += ["", _unverified_note(unverified)]
    if tool_summary:
        long_lines += ["", f"模型自己查了这些（{tool_summary}）："]
    report = "\n".join(long_lines) + "\n"
    print(report, end="")
    print()
    if args.mode == "research":
        # ⚠ research 模式**不能**打「素材核对表」（2026-11-12 修）。
        #
        # `mats` 是 B 段（榜外异动）的素材：字段是 tier / percent / vol_ratio /
        # main_pct / accum_5d / price / first_time。而 research 的输入是**面板原文**
        # 或自选清单 —— 两套字段根本不是一回事，`render_materials_block` 必然读空。
        #
        # 实测后果：不加 `--brief` 时尾部打 14 只 × 10 个字段的「暂无数据」，再打一行
        # 一百多项的「缺失项」清单 —— **两屏全是空字段**，读者完全无法从中获得信息，
        # 只会以为数据取不到。
        #
        # 改为打**模型真正看到的东西**：本地特征块（与提示词同源）。
        from scanner.ai_digest.features import render_feature_block

        if _feats:
            print("模型看到的本地特征（与提示词同源；逐行可对）：")
            _order: list[str] = []
            if panel is not None and panel.regions:
                for _reg in panel.regions:
                    _order += [str(r.get("symbol")) for r in _reg.rows if r.get("symbol")]
            else:
                _order += [str(r.get("symbol")) for r in info["rows"] if r.get("symbol")]
            _block = render_feature_block(_feats, _order)
            # 首行是说明文字（「本地特征（已替你算好…）」），这里已经打过标题，跳过
            print("\n".join(_block[1:]) if _block else "（无）")
        else:
            print("模型看到的本地特征：未预加载（--no-prefetch-features）")
        if panel is not None:
            if info["source"] in ("cs-terminal", "cs-pick"):
                _kind = {
                    "cs-terminal": "终端持续组∩顶部投影",
                    "cs-pick": "今日优选回放",
                }[info["source"]]
                print(
                    f"\n横截面{_kind}（模型输入，共 {total} 行）："
                    f"v_cs_intraday · {info['date']} {info['time']} · 无次日标签"
                )
            elif info["source"] == "mbl":
                print(
                    f"\n主板连板启动存档（模型输入，共 {total} 行）：mainboard_launch_hit "
                    f"· {info['date']} · 最近一轮（与终端同一批票同一组字段）"
                )
            else:
                print(f"\n面板原文（模型输入，共 {total} 行）：logs/panel_md/股票池.md")
    else:
        print("素材核对（模型看到的初始数据；逐行可对）：")
        print(render_materials_block(mats))
        if mats.missing:
            print(f"\n缺失项（素材里是「暂无数据」，模型不得补）：{'、'.join(mats.missing)}")
    if redlined:
        return 3
    if unverified and args.out:
        # 巡检失败（模型编了数字）也允许落盘，但**必须把注记提到文件首行** ——
        # 自动化转发（cron/飞书）只取文件不看退出码，坏报告混在好报告里最危险。
        Path(args.out).write_text(_unverified_note(unverified) + "\n\n" + report + "\n", encoding="utf-8")
        print(f"[报告] {args.out}（⚠ 含未核实数字，注记已置于首行）", file=sys.stderr)
    elif args.out:
        Path(args.out).write_text(report + "\n", encoding="utf-8")
        print(f"[报告] {args.out}", file=sys.stderr)
    return 5 if unverified else 0


if __name__ == "__main__":
    raise SystemExit(main())
