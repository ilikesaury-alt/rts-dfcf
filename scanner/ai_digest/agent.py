"""AI 调研循环（2026-11-03）—— 模型**自己决定**查哪些数据、查到多少，再给判断。

这是「让模型自己做市场数据调研」的实现：网关支持 tool-calling（实测 `finish_reason=
tool_calls`），我们把 `research.build_tools()` 的真实数据工具交给它，它自己发起查询、
我们执行、结果回灌，直到它给出最终判断。

三条纪律：

1. **模型决定查什么，但工具决定返回什么真实数据** —— 模型不能自己编数；它能编的只有
   「解读」，而解读里的数字会在事后被**幻觉巡检**核对（基准 = 所有工具输出的全文）。
2. **预算封顶**：最多 `max_rounds` 轮、`max_calls` 次工具调用、每次输出截断
   （`research._MAX_TOOL_CHARS`）。没有封顶的话，一个「多查点」的建议能烧掉几十次外网请求。
3. **工具失败要说人话**（「该数据本轮不可用」），不能静默返回空 —— 模型会把空数据当成
   「查过了，没有」，那是幻觉的温床。
4. **报告头由代码写**：预算三条出口（次数/轮数/时间）、工具失败、上游截断（max_tokens）、
   零取证都在 `_evidence_banner` 里如实标注，不靠模型自觉；这些行属代码而非模型输出，
   故校验（幻觉巡检/决策解析）只看 `ResearchResult.body`。
5. **预算必须是墙钟上限**：`max_seconds` 先扣收尾预留，再把剩余预算当单次调用超时
   （`llm.chat` 在缩短的超时下不重试）。
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from scanner.ai_digest.features import (
    SymbolFeatures,
    build_features,
    features_from_bars,
    render_feature_block,
)
from scanner.ai_digest.llm import (
    TIMEOUT_S,
    TRUNCATED_FINISH_REASONS,
    MagpieConfig,
    chat,
)
from scanner.ai_digest.panel import PanelRegion, PanelSnapshot
from scanner.ai_digest.prompts import brief_suffix
from scanner.ai_digest.research import ResearchContext, ToolOutput, ToolSpec, build_tools, run_tool
from scanner.config import now_beijing
from scanner.models import KlineBar
from scanner.utils import EXTERNAL_FAILURES

__all__ = [
    "ResearchResult",
    "build_research_prompt",
    "build_summary_messages",
    "run_research",
]

#: 调研员系统提示词：**给能力，不给结论**。
RESEARCH_SYSTEM_PROMPT = "\n".join(
    [
        "你是一名 A 股（创业板）市场调研员。你会拿到一批候选股票，需要**自己用工具查真实市场数据**，"
        "再做综合判断，筛选出**接下来可能上涨**的票。",
        "",
        "工作方式（**效率是硬要求：请在 2~3 轮内完成取证**）：",
        "1. 多数工具支持 `symbols` **数组一次查多只** —— 请把这一轮想查的票**合并成少数几次调用**，",
        "   不要一票一次地调（那是本命令最慢的做法）。一次调用的最优形态举例：",
        "   `get_kline(symbols=[全部候选])` + `get_fund_flow(symbols=[全部候选])` + `get_concepts(symbols=[全部候选])`",
        "   + `get_market_overview()` + `get_board_rank()` —— 这些**可以同一条消息里一起发出**，不要等一个回来再发下一个。",
        "2. 第一轮就把面上数据查齐（K线/资金流/概念/板块热力图/市场概览/飙升榜）；第二轮只对**最看好的 2~3 只**",
        "   补查细节（get_dragon_tiger 游资痕迹 / get_intraday_minute 日内节奏 / get_announcements 实质事件）。",
        "3. 查询要有目的：拿到数据后要能说清「这只票凭什么可能涨」，而不是把工具输出复述一遍。",
        "4. 别重复查你已经查过的东西；证据够了就直接给结论，不要为了「查得更全」多跑几轮。",
        "",
        "输出要求：",
        "5. 按**行动**分组，不写「首选/次选」这类排序词 —— 读的人要的是「我现在做什么」：",
        "   · **现在能买** —— 证据够硬，现在动手也说得过去。**没有数量上限**：3 只都够硬就 3 只，",
        "     只有 1 只够硬就 1 只。**不要为了「显得严谨」硬压到 1 只**，也不要凑数。",
        "   · **再等等** —— 逻辑成立但差一口气（位置偏高 / 量能不足 / 缺板块共振 / 需确认）。同样不设上限。",
        "   · **不要碰** —— 资金流出、量价背离，或有明确反向证据。",
        "6. 每只票先说**它是什么**（如「缩量贴前高」「资金最强但换手过高」），再给依据与风险。",
        "   不要用「可关注」「中强」这类没有信息量的词。证据强弱用「强/中/弱」一句带过即可。",
        "7. 只许用工具查到的数据说话。**禁止编造任何数字**（事后有机器逐个核对，查不到的数字会被标出）。\n"
        "   工具查不到的项目就说「该数据不可用」，不要用常识补。",
        "8. 禁止给出目标价与止损位（本系统没有这类数据支撑，给了就是编造）。",
        "9. 结尾一句话整体判断，只写「会不会动手」与「为什么」。",
        "10. **简洁是硬要求**：每只票 ≤ 60 字，不复述过程，不重复同一只票。",
        "    删修饰词（明显/显著/较为/相对/有所）、删过程话（我查了/数据显示/综合来看）、",
        "    同一事实只说一遍。",
        "11. 不要用 Markdown 标题/列表符号/加粗；需要分段就用单个换行。",
        "12. **每只票必须以 6 位代码开头**（如 `SZ300758 七彩化学：…`）—— 报告要按代码入账，",
        "    只写名字的票无法对账（实测跑过：三只全写成「七彩化学：…」，对账记成 0 只票）。",
    ]
)


@dataclass
class ResearchResult:
    text: str
    """最终结论原文。"""

    rounds: int
    """实际轮数。"""

    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    """工具调用记录（`{name, args, ok}`），供输出侧展示「它查了什么」。"""

    tool_output_blob: str = ""
    """所有工具输出拼成的全文 —— 幻觉巡检的比对基准。"""

    summarized: bool = False
    """报告是否出自第二阶段的独立总结器（`False` = 调研阶段自己写的）。"""

    budget_exhausted: bool = False
    """工具预算（max_calls/max_rounds）耗尽后靠总结器收的尾。

    ⚠ `True` 时报告基于**不完整证据**——被跳过的调用（`skipped`）只回给模型、
    不进 `tool_calls`/`blob`。此前这个状态零标记：截断报告与正常报告在人读产物上
    不可区分（审计 2026-11-12 M2），自动化转发会把「基于半截数据的结论」当完整报告。
    """

    time_exhausted: bool = False
    """总时长预算（`max_seconds`）用尽 —— 同样意味着证据不完整。"""

    tool_failures: tuple[str, ...] = ()
    """查询失败的工具名（去重保序）；非空 ⇒ 报告必须带确定性警示（不依赖模型）。"""

    skipped_calls: int = 0
    """因预算未执行的工具调用次数（跨轮累计）。"""

    stop_reason: str = "model_concluded"
    """调研循环的**退出原因**：`model_concluded` / `budget_calls` / `budget_rounds` / `time`。

    ⚠ 为什么不能只看 `budget_exhausted` 布尔位：预算有三条出口（次数/轮数/时间），而
    「轮数用尽」与「次数恰好用尽」这两种被截断的方式产出的报告，在结构上与模型自己
    收尾的报告无法区分（同一类问题见 `budget_exhausted` 的注释）。三种出口都要能写进
    报告头——那是**代码**写的告警，不靠模型自觉。
    """

    truncated: bool = False
    """模型输出在上游被截断（`finish_reason=length`，达到 max_tokens）。

    ⚠ 静默截断的报告看起来与完整报告一模一样，名单可能正好断在中间 —— 故必须由
    `_evidence_banner` 写进报告头，而不是等读者自己发现少了一只票。
    """

    banner: str = ""
    """报告头里**代码生成**的确定性警示（已拼进 `text` 的最前面）。

    ⚠ 它不属模型输出：里面的秒数/次数（如「240s / 5 轮」）当然不会出现在提示词或
    工具输出里 —— 拿整个 `text` 去跑幻觉巡检，这两个数字每次都会被判成「编造数字」。
    校验只看 `body`。
    """

    @property
    def body(self) -> str:
        """正文（摘掉确定性 banner）—— 幻觉巡检 / 决策解析只该看这一段。"""
        if self.banner and self.text.startswith(self.banner):
            return self.text[len(self.banner) :].lstrip("\n")
        return self.text

    def tool_summary(self) -> str:
        if not self.tool_calls:
            return "（本轮没有调用任何工具）"
        parts = []
        for c in self.tool_calls:
            args = ", ".join(f"{k}={v}" for k, v in (c.get("args") or {}).items())
            parts.append(f"{c['name']}({args})")
        return "、".join(parts)


#: 自选清单模式的候选字段（值缺失就整段不渲染 —— 随意指定清单没有层/量比等
#: 信号字段，写「层 None」会污染提示词，模型可能把 None 当成真值引用）。
_CAND_FIELDS: tuple[tuple[str, str], ...] = (
    ("tier", "层"),
    ("percent", "信号时涨幅"),
    ("vol_ratio", "量比"),
    ("main_pct", "主力净占比"),
    ("accum_5d", "5日累计"),
    ("amount", "成交额"),
    ("float_cap", "流通市值"),
)

#: 值后缀带百分号的字段（与旧提示词逐字同口径）。
_PCT_KEYS = {"percent", "main_pct", "accum_5d"}


#: 第二阶段（总结）系统提示词 —— **与调研阶段的上下文彻底分开**。
#:
#: 为什么值得分成两阶段：调研阶段的模型手里有 12 个工具 schema、几十轮「我要再查什么」
#: 的来回，最后还要在同一段上下文里写报告 —— 又长又容易把过程话当成结论写进去。
#: 总结器只看**证据摘要**（候选清单 + 工具输出全文），上下文小得多、输出也更聚焦。
#:
#: ⚠ 它不再面对工具，所以「只许用证据里的数字」这条比调研阶段更容易被模型忽略 ——
#: 提示词里再次写死，且幻觉巡检照旧跑（基准 = 同一份证据）。
SUMMARY_SYSTEM_PROMPT = "\n".join(
    [
        "你是 A 股调研报告的**撰写员**（不是分析师）。给你候选清单与已经查到的全部证据，"
        "把它们整理成一份**简洁**报告。",
        "",
        "硬性规则：",
        "1. 只许使用证据里出现过的数字，一个都不许新增、估算、换算、求平均或求和（事后有机器逐个核对）。",
        "2. 证据里没有的项目就说「证据不足」，绝不猜测、绝不用常识补齐。",
        "3. 不要复述证据原文，不要写查询过程（「我查了 K 线」这类话一律不要）。",
        "4. 按**行动**分三组（`现在能买` / `再等等` / `不要碰`），每只只能落一组，",
        "   每只写：一句话结论 + 依据（引用具体数字）+ 主要风险。",
        "   **每组都不设数量上限** —— 够格的有几只列几只，不要硬压成一只，也不要凑数。",
        "5. 证据不足以区分的归「不要碰」并写明缺哪块数据，不要为了凑数硬塞进「现在能买」。",
        "6. 禁止给出目标价与止损位（证据里没有这类数据，给了就是编造）。",
        "7. 结尾一句话整体判断：会不会动手、为什么。",
        "8. 不要用 Markdown 标题/列表符号/加粗；需要分段就用单个换行。",
        "9. **简洁是硬要求**：每只票 ≤ 60 字；删修饰词与过程话，同一事实只说一遍。",
        "10. **每只票必须以 6 位代码开头**（`SZ300758 七彩化学：…`）—— 报告按代码对账，",
        "    只写名字的票无法入账。",
    ]
)


def build_summary_messages(
    user_prompt: str,
    evidence: str,
    *,
    brief: bool = False,
) -> list[dict[str, Any]]:
    """第二阶段（总结）的消息列表：候选清单 + 证据全文，**不含任何工具**。

    `user_prompt`：第一阶段的候选清单（各区原文），沿用同一份以免两处口径漂移；
    `evidence`：工具输出全文（= 幻觉巡检的比对基准，两处必须同源）。
    """
    lines = [
        "候选清单：",
        user_prompt,
        "",
        "已查到的证据（每段以 [工具名] 开头）：",
        evidence or "（本轮没有调用任何工具）",
        "",
        "请基于以上内容写报告。",
    ]
    if brief:
        lines += ["", brief_suffix("research")]
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]

def _candidate_lines(candidates: list[dict[str, Any]]) -> list[str]:
    """候选清单 → 提示词行：只渲染非 None 的字段。"""
    lines = []
    for c in candidates:
        parts = [f"- {c.get('symbol')} {c.get('name')}".rstrip()]
        parts += [
            f"｜{label} {c.get(key)}{'%' if key in _PCT_KEYS else ''}"
            for key, label in _CAND_FIELDS
            if c.get(key) is not None
        ]
        lines.append("".join(parts))
    return lines


#: 候选源文案 → `(head 里的来源措辞, 区内口径标签)`。
#: ⚠ 键必须与 `sources._RESEARCH_ORIGIN` 的值**逐字一致**（守卫
#: `test_mbl_source_origin_is_known_to_agent`），否则会被静默改写成「面板原文」——
#: 存档与投影都会被误说成「终端最近一次打印」。
_ORIGIN_LABELS: dict[str, tuple[str, str]] = {
    "横截面终端持续组投影": ("横截面终端持续组投影", "本区口径（投影快照）"),
    "横截面今日优选回放": ("横截面今日优选回放", "本区口径（投影快照）"),
    "主板连扳启动点 · 最近一轮（存档）": (
        "主板连扳启动点存档（最近一轮 · 与终端同一批票）",
        "本区口径（存档 · 最近一轮）",
    ),
}

#: 面板区域渲染时**不进提示词**的列（`#` 是行号、`代码`/`名称` 单独渲染）。
_SKIP_COLS = {"#", "代码", "名称"}


def _region_lines(region: PanelRegion, note_label: str = "本区口径（面板原文）") -> list[str]:
    """一个面板区 → 提示词行：**逐列原样**，不换算、不重排。"""
    cols = [c for c in region.columns if c not in _SKIP_COLS]
    lines = [
        f"【{region.title}】共 {len(region.rows)} 只；本区列：{' '.join(cols)}",
    ]
    if region.note:
        # 同一面板可并列多个区（资金异动区自带口径标签）⇒ 自带标签时不再套外层标签。
        lines.append(region.note if region.note.startswith("本区口径") else f"{note_label}：{region.note}")
    for i, row in enumerate(region.rows, 1):
        # ⚠ 区名键不统一：B 段区用英文 `name`，横截面区用中文 `名称`
        #   （panel.py 解析 ≡ 区时按终端块的中文列名建行）。
        #   写死 `name` 会让横截面区每行渲染成 "None"（实测踩过）。
        nm = row.get("name") or row.get("名称") or ""
        parts = [f"{i} {row.get('symbol')} {nm}"]
        parts += [f"{c}{row[c]}" for c in cols if row.get(c) not in (None, "")]
        marks = str(row.get("marks") or "").strip()
        if marks:
            parts.append(f"标记{marks}")
        lines.append(" ".join(parts))
    return lines


def build_research_prompt(
    candidates: list[dict[str, Any]],
    origin: str,
    *,
    panel: PanelSnapshot | None = None,
    brief: bool = False,
    features: dict[str, Any] | None = None,
    extra_head: tuple[str, ...] = (),
) -> str:
    """构造 research 的 user 提示词（**纯函数**）。

    单一来源：`run_research` 用它发请求，CLI 用同一份做幻觉巡检的比对基准 ——
    此前 CLI 拿 `llm.build_messages()`（analyze 模板）当基准，而模型实际收到的是这里
    拼的这一份，两个 `7.77`（模型从未见过的 `ff_pct`）就被判成"没编造"。

    `panel` 有值时按**区**渲染（v1 池选 / 沪深飙升各段），并保留每区自己的口径原文；
    没有面板（自选清单模式）就退回扁平候选行。

    `extra_head`：调用方要追加在提示词最前面的**池子口径**句子（如「本批是主板最近一轮」）。
    必须由**这里**拼（单一构造点）：CLI 另拼一份就会与巡检基准漂移。默认空 ⇒ 行为逐字不变。

    `features`：`features.build_features` 算好的本地特征（`{symbol: SymbolFeatures}`）。
    有值时在面板后面追加一段**结论化**的本地数据（5日/10日累计、距20日高点、量能、
    最近公告），并明确告诉模型「这些不用再调工具取」—— 实测省掉 `get_kline` /
    `get_announcements` 的往返，代价约 +1.7k tokens。**不塞原始 K 线**：30 只票 × 10 根
    是 3414 字符且模型基本只用来判断「位置/放量」，压成两个百分比即可。
    """
    if panel is not None and panel.regions:
        # 措辞必须如实：横截面是 v_cs_intraday 投影、主板启动点是**存档**，都不是
        # 股票池.md 原文。写错会让模型去相信不存在的列语义/时效（「面板最近一次打印」
        # 意味着实时，而存档可能差几分钟到几小时）。
        _origin, _note_label = _ORIGIN_LABELS.get(
            origin, ("终端面板最近一次打印的原文", "本区口径（面板原文）")
        )
        head = [
            f"以下是{_origin}（{panel.date} {panel.time}），共 "
            f"{panel.total} 只，分 {len(panel.regions)} 个区。",
            "**各区口径互不相同，不要跨区排名** —— 它们本就是并列的独立观察段。",
            "",
        ]
        body: list[str] = []
        for region in panel.regions:
            body += _region_lines(region, _note_label)
            body.append("")
        tail = [
            "上面每个区只给了终端**已经显示的字段**；其余数据（K线形态、资金流明细、"
            "概念板块、龙虎榜、公告、板块共振…）需要你自己调用工具查。",
            "请先查各区候选，再给出排序、入选依据、风险与整体判断。",
        ]
        lines = head + body + tail
    else:
        lines = [
            f"候选股票 {len(candidates)} 只（{origin}）：",
            *_candidate_lines(candidates),
            "",
            "请自己调用工具查真实市场数据（K线/报价/资金流/概念板块/板块涨幅分布/市场概览/飙升榜/系统出现史），",
            "然后给出排序、入选依据、风险与整体判断。",
        ]
    if extra_head:
        # 池子口径放在**最前**：它决定模型怎么读后面每一列（如「主板票，别套创业板口径」）。
        lines = [*extra_head, "", *lines]
    if features:
        order: list[str] = []
        if panel is not None and panel.regions:
            for region in panel.regions:
                order += [str(r.get("symbol")) for r in region.rows]
        else:
            order += [str(c.get("symbol")) for c in candidates]
        block = render_feature_block(features, order)
        if block:
            lines += ["", *block]
    if brief:
        lines += ["", brief_suffix("research")]
    return "\n".join(lines)


#: 软闸：工具调用数达到此值时，给模型注入一句「请收敛」——不硬截断，只提醒。
#: 为什么要有：硬闸（`max_calls`）一旦触发，模型是被**突然掐断**的，那一轮 20~30 秒
#: 白花（真实场景：跑满 30 次调用后还没给结论）。软闸留一轮余地让它自己收尾。
_SOFT_STOP_RATIO = 0.7

#: 并行执行工具调用的线程上限。
#: 实测一轮常见 3~6 个调用；上限设小是为了不把雪球/东财打限频 ——
#: 单次调用本身已是批量（`_MAX_SYMBOLS_PER_CALL=20`），不需要更高并发。
_PARALLEL_WORKERS = 4

#: 收尾总结的预留秒数（从 `--max-seconds` 里**先扣掉**）。
#: 不留预算的话，`--max-seconds` 永远恒超一整个收尾调用（实测总结 18~157s，抖动极大）。
_SUMMARY_RESERVE_S = 75.0

#: 剩余轮次预算低于此值就不再开新轮 —— 不够跑完一次 LLM 往返，开了也只会被超时杀掉。
_MIN_ROUND_S = 10.0

#: 收尾总结的超时下限：预算已耗尽时也要把已有证据变成可读文字。
_MIN_SUMMARY_S = 60.0


def _round_timeout(remaining: float | None) -> float:
    """单轮 LLM 调用的超时：有预算就看剩余（不超过默认值），无预算就用默认值。

    ⚠ 把剩余预算当 `timeout` 传给上游，`--max-seconds` 才是真正的墙钟上限；
    同时 `llm.chat` 在 `timeout < TIMEOUT_S` 时**不重试**（重试会把总时长放大成多倍）。
    """
    return TIMEOUT_S if remaining is None else min(TIMEOUT_S, remaining)


def _summary_timeout(deadline: float | None) -> float:
    """收尾总结的超时：优先花剩余预算，但不低于 `_MIN_SUMMARY_S`（宁可超一点也要出报告）。"""
    if deadline is None:
        return TIMEOUT_S
    return max(_MIN_SUMMARY_S, min(TIMEOUT_S, deadline - time.monotonic()))


def _run_calls_parallel(
    jobs: list[tuple[ToolSpec | None, dict[str, Any]]],
    ctx: ResearchContext,
    *,
    max_workers: int = _PARALLEL_WORKERS,
) -> list[str]:
    """同一轮里模型一次发出的多个工具调用 → **并行**执行，结果与入参同序。

    ## 为什么值得并行

    实测（2026-11-11）：12 个工具**串行全跑一遍只要 15 秒**，而整次调研 47~72 秒 ——
    瓶颈是 **LLM 往返轮次**（网关后面是推理模型，一轮 20~30 秒），不是工具本身。
    2026-11-17 逐轮实测补充（同一面板 4 次）：工具 3.8~12.7s/轮，LLM 单轮 4~30s，
    但**写报告那一轮抖动最大**（18s~157s，同一模型同一提示词）⇒ 提速手段是换模型档
    （见 COMMANDS.md「模型档选择」），不是压轮数（压到 2 轮会触发总结器多打一轮）。
    模型一轮里能同时发多个调用（OpenAI `parallel_tool_calls` 默认允许），串行执行等于把
    这些调用的耗时**相加**，并行则取最大值。

    ## 线程安全

    工具通过 `ctx.conn_for_thread()` 取连接（子线程各自懒建只读连接），`ctx.cached()`
    内部加锁 ⇒ 共享状态只剩已加锁的缓存。调用方须先用 `ctx.can_parallelize()` 确认主干
    是文件库（`:memory:` 反查不到路径）—— 不满足时自动退回串行。
    """
    if len(jobs) <= 1 or not ctx.can_parallelize():
        return _run_calls_serial(jobs, ctx)

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
        return list(pool.map(lambda j: _exec_job(j, ctx), jobs))


def _exec_job(job: tuple[ToolSpec | None, dict[str, Any]], ctx: ResearchContext) -> str:
    """执行单个工具调用（`spec` 为 None = 模型编了个不存在的工具名）。"""
    spec, args = job
    if spec is None:
        return "未知工具（该工具不在可用列表里）"
    return run_tool(spec, args, ctx)


def _run_calls_serial(
    jobs: list[tuple[ToolSpec | None, dict[str, Any]]],
    ctx: ResearchContext,
) -> list[str]:
    """串行回退（单调用 / 非文件库 / 并行不可用）。"""
    return [_exec_job(j, ctx) for j in jobs]


def _prefetch_features(
    candidates: list[dict[str, Any]],
    panel: PanelSnapshot | None,
    ctx: ResearchContext,
) -> dict[str, SymbolFeatures] | None:
    """从本地库算候选票特征；任何异常都返回 None（预加载是增强，不是前置条件）。

    ## 陈旧票：先补取，补不到才降级（2026-11-12）

    `daily_kline` 是扫描副产物，实测面板 14 只里 6 只落后 9~108 天。原先的做法是
    「陈旧就置空 + 提示模型自己查」—— 用户明确指出这不够：**目的是修复旧数据，
    不是找出来提示**。

    故这里对陈旧票**主动联网补取日线**（批量一次请求，与 `get_kline` 同一数据源），
    用真值重算特征。补不到的票才退回「置空 + 点名」—— 那时它确实没有可用数据，
    提示是唯一诚实的做法。

    成本：陈旧票通常只有几只（实测 6 只），雪球批量接口 1 次请求即可；且走
    `ctx.cached` 与 `get_kline` 共享缓存，模型后续再查同一只票时零额外请求。
    """
    syms: list[str] = []
    if panel is not None and panel.regions:
        for region in panel.regions:
            syms += [str(r.get("symbol")) for r in region.rows if r.get("symbol")]
    else:
        syms += [str(c.get("symbol")) for c in candidates if c.get("symbol")]
    if not syms:
        return None
    try:
        feats = build_features(ctx.conn_for_thread(), syms, as_of=ctx.as_of_date)
    except EXTERNAL_FAILURES:  # 预加载失败绝不能拖垮调研
        return None
    return _backfill_stale_features(feats, ctx)


#: 陈旧票补取日线时最多回溯多少天（要够算 10 日累计 + 20 日高点）。
_BACKFILL_DAYS = 25

#: 陈旧票补取的并发上限（每只票一次雪球 K 线请求）。
#: 实测面板 14 只里常有 5~7 只陈旧，串行等于把网络往返**相加**；与 `_PARALLEL_WORKERS`
#: 同量级是为了不把雪球打限频（每只票只有 1 个请求，不存在放大）。
_BACKFILL_WORKERS = 4


def _remote_bars_or_none(ctx: ResearchContext, symbol: str) -> list[KlineBar] | None:
    """线程安全地取一只票的远程日线：失败返回 None（补取是增强，不是前置条件）。"""
    from scanner.ai_digest.research import _remote_bars

    try:
        return _remote_bars(ctx, symbol, _BACKFILL_DAYS)
    except EXTERNAL_FAILURES:
        return None


def _backfill_stale_features(
    feats: dict[str, SymbolFeatures],
    ctx: ResearchContext,
) -> dict[str, SymbolFeatures]:
    """对陈旧/无本地数据的票联网补日线，用真值重算特征（失败的保持置空）。

    补取**并行**（每只票一次请求，`_BACKFILL_WORKERS` 封顶）：这是用户等在第一屏之前
    才花出去的秒数。特征重算仍在主线程完成 —— `features_from_bars` 是纯函数，
    公式只有一份，两处不会漂移。
    """
    stale = [s for s, f in feats.items() if f.is_stale or f.pct_5d is None]
    if not stale:
        return feats

    if len(stale) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(_BACKFILL_WORKERS, len(stale))) as pool:
            bars_list = list(pool.map(lambda s: _remote_bars_or_none(ctx, s), stale))
    else:
        bars_list = [_remote_bars_or_none(ctx, stale[0])]

    for sym, bars in zip(stale, bars_list, strict=True):
        if not bars:
            continue  # 补不到就保持置空（调用侧会点名，模型自己走工具）
        # 把远程 bar 归一成 `(date, close, high, volume)` 旧→新，交给
        # `features.features_from_bars` —— 公式只有一份，两处不会漂移。
        ordered = sorted(bars, key=lambda x: str(x["date"]))
        # 显式标 None 形态：`features_from_bars` 收 `float | None`，而 list 不协变，
        # 直接用 float 元组会被 mypy 判 incompatible（纯注解问题，值与原来一致）。
        rows: list[tuple[str, float | None, float | None, float | None]] = [
            (str(b["date"]), b["close"], b["high"], b["volume"]) for b in ordered
        ]
        # ⚠ 补取的最后一根**可能正是今天盘中那根**（雪球实时 K 线会带上当日未收盘 bar）。
        #   若不判，会把「半天量」当整日量算出假的萎缩/放量 —— 与本地路径同一个坑
        #   （本地路径靠 `finalized` 字段判，远程没有这个字段，只能按日期判）。
        today = now_beijing().date().isoformat()
        newest_is_today = bool(rows) and rows[-1][0] == today
        feats[sym] = features_from_bars(
            sym, rows, newest_finalized=not newest_is_today, backfilled=True
        )
    return feats


def _failed_tools(calls: list[dict[str, Any]]) -> tuple[str, ...]:
    """查询失败的工具名（去重保序）。"""
    return tuple(dict.fromkeys(str(c.get("name") or "?") for c in calls if not c.get("ok", True)))


def _stop_reason(
    *,
    time_exhausted: bool,
    skipped_total: int,
    rounds: int,
    max_rounds: int,
    calls: int,
    max_calls: int,
) -> str:
    """循环停在哪儿（四个取值见 `ResearchResult.stop_reason`）。

    ⚠ 只在**没拿到模型结论**的出口调用：`budget_calls` 不能只看 `skipped_total`——
    模型也可能恰好把预算用完而没有任何被挡下的调用（`len(calls) == max_calls`），
    那时同样是被掐断的，之前完全没有告警（审计 2026-11-12 M2 同族）。
    """
    if time_exhausted:
        return "time"
    if skipped_total or calls >= max_calls:
        return "budget_calls"
    if rounds >= max_rounds:
        return "budget_rounds"
    return "model_concluded"


def _evidence_banner(
    *,
    stop_reason: str = "model_concluded",
    truncated: bool = False,
    tool_calls: int = 0,
    failures: tuple[str, ...],
    skipped_total: int,
    max_calls: int,
    rounds: int,
    max_rounds: int,
    max_seconds: float | None,
) -> str:
    """报告头的**确定性**证据警示（不依赖模型，任何读者都能看到）。

    为什么必须放在正文之前：缺证据的报告在结构上与完整报告无法区分 —— 模型会把
    「没查到」写成「无明显风险」，读者无从分辨（审计 2026-11-12 M2 同一教训）。
    预算的三条出口、上游截断、工具失败**各自一句**，不混写（读者要能分辨缺在哪）。
    """
    lines: list[str] = []
    if stop_reason == "time":
        lines.append(
            f"⚠ 已到时间预算（{max_seconds or 0:.0f}s / {rounds} 轮），"
            "以下基于已取得的证据，可能有未查项："
        )
    elif stop_reason == "budget_calls":
        extra = f"，{skipped_total} 次未执行" if skipped_total else ""
        lines.append(
            f"⚠ 工具调用预算耗尽（{max_calls} 次 / {rounds} 轮{extra}），"
            "以下基于已取得的证据，可能有未查项："
        )
    elif stop_reason == "budget_rounds":
        lines.append(
            f"⚠ 轮数预算耗尽（{rounds}/{max_rounds} 轮，模型未能自己收尾），"
            "以下由总结器基于已取得的证据撰写，可能有未查项："
        )
    if truncated:
        lines.append("⚠ 模型输出在上游被截断（达到 max_tokens），结论不完整，名单可能缺尾：")
    if tool_calls == 0:
        # 一次工具都没调也可能出报告（预算不足或模型直接收尾），
        # 而「零取证」的结论与调了十次工具的报告在结构上同样无法区分。
        lines.append("⚠ 本次没有调用任何工具（结论仅基于候选清单，无外部证据）：")
    if failures:
        lines.append(
            f"⚠ 本轮 {len(failures)} 个工具查询失败（{'、'.join(failures)}），相关结论缺少证据："
        )
    return "\n".join(lines)


def _with_banner(text: str, banner: str) -> str:
    return f"{banner}\n\n{text}" if banner else text


def run_research(
    cfg: MagpieConfig,
    candidates: list[dict[str, Any]],
    ctx: ResearchContext,
    *,
    max_rounds: int = 8,
    max_calls: int = 30,
    tools: list[ToolSpec] | None = None,
    origin: str = "榜外异动段今日过门的票",
    brief: bool = False,
    panel: PanelSnapshot | None = None,
    user_prompt: str | None = None,
    summarize: bool = True,
    summarize_always: bool = False,
    prefetch_features: bool = True,
    max_seconds: float | None = None,
) -> ResearchResult:
    """跑一轮「模型自己调研」。返回最终文本 + 工具调用记录 + 工具输出全文。

    `origin`：候选来源文案（写进提示词，模型据此知道自己在分析什么池子；
    自选清单模式传「用户指定的自选清单」）。
    `panel`：面板原文快照（`panel.parse_panel_md` 的产物）。有值时提示词按**区**渲染并
    保留各区自己的口径 —— `v1 池选` 的 `类别·先验` 与 `榜外异动` 的 T1/T2、以及三段
    各不相同的排序键不是一回事，混成一个扁平清单就丢了「它凭什么在这张表里」。
    `user_prompt`：直接给成品提示词（CLI 用同一份做幻觉巡检基准，保证
    「巡检比对的文本」== 「模型实际收到的文本」）。
    `prefetch_features`：把本地算得出的特征（5日/10日累计、距20日高点、量能、最近公告）
    直接写进提示词，省掉模型调 `get_kline`/`get_announcements` 的往返。纯本地、可失败 ——
    出错就当没有，不影响调研。
    `max_seconds`：**总时长预算**（None/<=0 = 不限）。到点后不再开新一轮，直接用已有
    证据收尾 —— 轮数/调用数是「次数预算」，拦不住单轮 157s 的抖动（实测见过）。
    该预算**含收尾总结**（先扣 `_SUMMARY_RESERVE_S`，否则预算恒超一个完整的 LLM 往返），
    且作为单次调用的 `timeout` 传给上游：名义预算必须真的是墙钟上限。
    """
    tool_list = tools if tools is not None else build_tools()
    schemas = [t.schema() for t in tool_list]

    # 本地特征预加载：只算**结论化**字段（不塞原始 K 线），失败就当没有。
    # 为什么不在 `build_research_prompt` 里做：那是纯函数，拿不到连接。
    feats: dict[str, SymbolFeatures] | None = None
    if prefetch_features and user_prompt is None:
        feats = _prefetch_features(candidates, panel, ctx)

    user = user_prompt or build_research_prompt(
        candidates, origin, panel=panel, brief=brief, features=feats
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": RESEARCH_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]

    calls: list[dict[str, Any]] = []
    blob_parts: list[str] = []
    rounds = 0
    #: 跨轮累计：被预算挡下的调用（只回给模型，不进证据）。
    skipped: list[dict[str, Any]] = []
    skipped_total = 0
    time_exhausted = False
    deadline = (
        None if not max_seconds or max_seconds <= 0 else time.monotonic() + float(max_seconds)
    )

    #: 软闸只提醒一次，不反复念叨（反复注入会挤占上下文且让模型以为必须立刻停）。
    soft_stop_warned = False
    soft_stop_at = max(1, int(max_calls * _SOFT_STOP_RATIO))

    #: 轮次可用的截止时刻：收尾总结要用的那部分**先扣掉**。
    #: 不扣的话「跑满轮次 + 再打一次总结」必然超预算（实测总结 18~157s）。
    #: 但预留**不得超过总预算的一半** —— 否则小预算（如 `--max-seconds 45`）会被预留吃光，
    #: 一轮调研都不跑却照旧出报告（看起来像正常调研）。
    round_deadline = (
        None
        if deadline is None
        else deadline - min(_SUMMARY_RESERVE_S, float(max_seconds or 0) * 0.5)
    )

    #: 并发度：本轮出现 ≥2 个工具失败（多为限频/反爬）就减半，避免越挫越凶。
    workers = _PARALLEL_WORKERS

    while rounds < max_rounds and len(calls) < max_calls:
        remaining = None if round_deadline is None else round_deadline - time.monotonic()
        if remaining is not None and remaining < _MIN_ROUND_S:
            time_exhausted = True
            break
        rounds += 1
        resp = chat(cfg, messages, tools=schemas, timeout=_round_timeout(remaining))
        tool_calls = resp.get("tool_calls") or []
        content = resp.get("content")

        if not tool_calls:
            # 模型不再要工具 ⇒ 它已经把结论写好了。**默认直接用**（不再多花一轮调用）。
            # `summarize_always=True` 时才改由独立总结器重写一遍：质量更稳（小上下文、
            # 专写报告），代价是**多一次 LLM 往返（约 20~30 秒）** —— 默认关，因为本命令
            # 的痛点是慢，不该为了排版默认加一轮。
            blob_now = "\n".join(blob_parts)
            text = (content or "").strip()
            truncated = resp.get("finish_reason") in TRUNCATED_FINISH_REASONS
            if summarize_always:
                resp = chat(
                    cfg,
                    build_summary_messages(user, blob_now, brief=brief),
                    tools=None,
                    timeout=_summary_timeout(deadline),
                )
                text = (resp.get("content") or "").strip() or text
                truncated = resp.get("finish_reason") in TRUNCATED_FINISH_REASONS
            if not text:
                text = "（模型未给出结论）"
            failures = _failed_tools(calls)
            banner = _evidence_banner(
                stop_reason="model_concluded",
                truncated=truncated,
                tool_calls=len(calls),
                failures=failures,
                skipped_total=skipped_total,
                max_calls=max_calls,
                rounds=rounds,
                max_rounds=max_rounds,
                max_seconds=max_seconds,
            )
            return ResearchResult(
                text=_with_banner(text, banner),
                rounds=rounds,
                tool_calls=calls,
                tool_output_blob=blob_now,
                summarized=bool(summarize_always),
                tool_failures=failures,
                skipped_calls=skipped_total,
                truncated=truncated,
                banner=banner,
            )

        # 模型的 assistant 轮次必须回放（含它要调的工具），否则下一轮它看不到自己请求过什么。
        # ⚠ 实测（2026-11-11）：网关接受「只带 content」的 assistant 消息，但**规范做法是
        #   带上 tool_calls** —— 不带时模型可能重复发起同一批查询（白烧一轮往返）。
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content or ""}
        assistant_msg["tool_calls"] = [
            {
                "id": tc.get("id") or f"call_{i}",
                "type": "function",
                "function": {"name": tc.get("name") or "", "arguments": tc.get("arguments") or "{}"},
            }
            for i, tc in enumerate(tool_calls)
        ]
        messages.append(assistant_msg)

        # 预算耗尽：只执行装得下的那几个，其余如实告知（**不静默丢**）。
        room = max_calls - len(calls)
        runnable, skipped = tool_calls[:room], tool_calls[room:]
        #: 对齐 `runnable` 的 `(name, args)`；参与执行的子集另记位置（并行结果按位置回填）。
        meta: list[tuple[str, dict[str, Any]]] = []
        jobs: list[tuple[ToolSpec | None, dict[str, Any]]] = []
        job_positions: list[int] = []
        bad_args: dict[int, str] = {}
        for pos, tc in enumerate(runnable):
            name = tc.get("name") or ""
            raw_args = tc.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                if not isinstance(args, dict):  # 模型偶尔把参数写成字符串/数组
                    raise TypeError("参数必须是 JSON 对象")
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                # ⚠ 以前静默按空参执行：工具只回一句「请给代码」，而这次调用被记为**成功**
                #   ⇒ 模型以为「已查过、没数据」（幻觉温床），报告头也无任何告警。
                meta.append((name, {}))
                bad_args[pos] = (
                    f"（本次未执行 {name}：工具参数不是合法 JSON（{type(e).__name__}），"
                    "请按 schema 重新发起这一项）"
                )
                continue
            meta.append((name, args))
            jobs.append((next((t for t in tool_list if t.name == name), None), args))
            job_positions.append(pos)

        # 同一轮里的多个调用**并行**执行（省 LLM 往返，见 `_run_calls_parallel`）。
        _tool_t0 = time.monotonic()
        exec_outputs = _run_calls_parallel(jobs, ctx, max_workers=workers)
        if jobs:
            print(
                f"[i] 工具取数 {time.monotonic() - _tool_t0:.1f}s（{len(jobs)} 个）",
                file=sys.stderr,
            )
        outputs: list[Any] = [""] * len(runnable)
        for pos, out in zip(job_positions, exec_outputs, strict=True):
            outputs[pos] = out
        for pos, msg in bad_args.items():
            outputs[pos] = ToolOutput(msg, False)
        for tc, (name, args), out in zip(runnable, meta, outputs, strict=True):
            tool_ok = getattr(out, "ok", None)
            if tool_ok is None:  # 测试/fake 返回纯 str 时退回旧启发式，不破坏既有 mock
                tool_ok = bool(out) and "失败" not in out[:40]
            calls.append({"name": name, "args": args, "ok": bool(tool_ok)})
            blob_parts.append(f"[{name}] {out}")
            messages.append({"role": "tool", "tool_call_id": tc.get("id") or name, "content": out})

        # 超额未执行的调用也必须回一条 tool 消息 —— 协议要求每个 tool_call_id 都有响应，
        # 且模型必须知道「这几次没查」而不是以为查过了。
        for tc in skipped:
            nm = tc.get("name") or ""
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or nm,
                "content": f"（本次未执行 {nm}：已达工具调用上限 {max_calls} 次，请基于已有数据给结论）",
            })
        skipped_total += len(skipped)

        # 限频退避（2026-12-10）：同一轮 ≥2 个工具失败 ⇒ 砍半并发 + 短暂冷却。
        # 只在「还有下一轮」时冷却，避免白等最后一轮。
        round_failed = sum(1 for out in outputs if not getattr(out, "ok", True))
        if round_failed >= 2 and workers > 1:
            workers = max(1, workers // 2)
            print(f"[i] 本轮 {round_failed} 个工具失败，后续并发降到 {workers}", file=sys.stderr)
            if len(calls) < max_calls and rounds < max_rounds:
                time.sleep(min(2.0, 0.5 * round_failed))

        # 软闸：到阈值就提醒收敛，但**不截断** —— 让它自己用剩下的一两轮收尾。
        if not soft_stop_warned and len(calls) >= soft_stop_at:
            soft_stop_warned = True
            messages.append({
                "role": "user",
                "content": (
                    f"（已用 {len(calls)}/{max_calls} 次工具调用。请不要再扩大查询范围 —— "
                    "用现有数据给结论；若还有最关键的一两项没查，只补那一项。）"
                ),
            })

    # 预算用尽仍未给结论 → **第二阶段：独立总结**。
    #
    # ⚠ 关键：这一路**本来就有一次收尾调用**（此前是在研究上下文里再问一句「请给结论」）。
    #   现在把它换成只看证据的总结器 ⇒ **调用次数不变**，但上下文从「12 个工具 schema +
    #   全部来回」缩成「候选清单 + 证据全文」，更快也更聚焦。没有靠加调用换简洁。
    blob = "\n".join(blob_parts)
    reason = _stop_reason(
        time_exhausted=time_exhausted,
        skipped_total=skipped_total,
        rounds=rounds,
        max_rounds=max_rounds,
        calls=len(calls),
        max_calls=max_calls,
    )
    budget_exhausted = reason in ("budget_calls", "budget_rounds")
    failures = _failed_tools(calls)

    def banner_for(truncated_out: bool = False) -> str:
        """报告头警示。**参数只在这一处拼** —— 收尾前后各需要一份，写两遍就会漂移
        （实测：第二处漏传 `tool_calls` 时，报告头一边说「用了 3 次调用」一边说
        「本次没有调用任何工具」）。只有「截断」是收尾之后才知道的。"""
        return _evidence_banner(
            stop_reason=reason,
            truncated=truncated_out,
            tool_calls=len(calls),
            failures=failures,
            skipped_total=skipped_total,
            max_calls=max_calls,
            rounds=rounds,
            max_rounds=max_rounds,
            max_seconds=max_seconds,
        )

    banner = banner_for()
    if not summarize:
        return ResearchResult(
            text=_with_banner("（已达预算上限，本次未生成结论）", banner),
            rounds=rounds,
            tool_calls=calls,
            tool_output_blob=blob,
            budget_exhausted=budget_exhausted,
            time_exhausted=time_exhausted,
            tool_failures=failures,
            skipped_calls=skipped_total,
            stop_reason=reason,
            banner=banner,
        )
    resp = chat(
        cfg,
        build_summary_messages(user, blob, brief=brief),
        tools=None,
        # 收尾总结的可用超时：优先花剩余预算，但**留一个下限**（
        # 预算耗尽还静默无报告是最坏的结果；宁可超几十秒，也要把已有证据变成可读文字）。
        timeout=_summary_timeout(deadline),
    )
    text = (resp.get("content") or "").strip() or "（模型未给出结论）"
    truncated = resp.get("finish_reason") in TRUNCATED_FINISH_REASONS
    if truncated:
        banner = banner_for(truncated_out=True)
    return ResearchResult(
        text=_with_banner(text, banner),
        rounds=rounds,
        tool_calls=calls,
        tool_output_blob=blob,
        summarized=True,
        budget_exhausted=budget_exhausted,
        time_exhausted=time_exhausted,
        tool_failures=failures,
        skipped_calls=skipped_total,
        stop_reason=reason,
        truncated=truncated,
        banner=banner,
    )
