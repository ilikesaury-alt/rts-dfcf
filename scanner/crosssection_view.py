"""横截面展示层：≡ 段的纯渲染 / 投影函数（从 crosssection.py 拆出，2026-11-25）。

只做展示与排序投影：不取数、不判定信号、不写库。画像串/列投影由终端、面板、
AI 素材三出口复用，任一端重拼即第二口径。阈值单源仍是 `scanner.config`。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from typing import Any, Mapping

from scanner.config import (
    CS_DISPLAY_MAX_PERCENT,
    CS_DISPLAY_MIN_MAIN_NET,
    CS_NOISE_MAX_LAG,
    CS_NOISE_MAX_PERSIST,
    CS_PCT_BAND_MID,
    CS_PCT_BAND_TOP,
    CS_PERSIST_MIN,
    CS_PICK_ACT_MAX,
    CS_PICK_ACT_MIN,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
    CS_POS_ACCEL,
    CS_POS_HIGH,
    CS_POS_LAUNCH,
    CS_REENTRY_MARK_MIN,
)


def _consistency(speed_1: float | None, speed_3: float | None, speed_5: float | None) -> str:
    """三窗口方向一致性（**纯层内**：全部来自本层环形缓冲的 1/3/5 轮差分）。

    为什么要它：单窗口为正可能只是一次噪声尖刺；三个窗口同号才说明价格在
    **持续朝一个方向走**。这是本层唯一能自证的「信号真伪」判据 —— 不需要
    任何外部区域（榜单/资金流/B 段）的数据参与。

    返回 `全正` / `全负` / `混合`。
    """
    vals = [v for v in (speed_1, speed_3, speed_5) if isinstance(v, (int, float)) and math.isfinite(v)]
    if len(vals) < 3:
        return "混合"
    if all(v > 0 for v in vals):
        return "全正"
    if all(v < 0 for v in vals):
        return "全负"
    return "混合"


def _volume_price(amount_surge: float | None, speed_1: float | None) -> str:
    """量价配合（**纯层内**：`amount_surge` 与 `speed_1` 都是本层自算字段）。

    `配合` = 放量且价在动；`背离` = 明显放量但价格没跟（滞涨/派发嫌疑）；
    其余记 `—`（不足判断）。
    """
    if not isinstance(amount_surge, (int, float)) or not isinstance(speed_1, (int, float)):
        return "—"
    if not math.isfinite(amount_surge) or not math.isfinite(speed_1):
        return "—"
    if amount_surge > 2.0 and speed_1 <= 0:
        return "背离"
    if amount_surge > 1.0 and speed_1 > 0:
        return "配合"
    return "—"


#: 旧描述性分节的展示顺序（2026-11-19；档位分组上线后不进主展示，保留供兼容）。
#: 背离放最后：它是负向提示，不是候选。≡ 区现按 `PCT_BAND_ORDER` 分档。
SECTION_ORDER: tuple[str, ...] = ("低位·资金强", "持续走强", "高位加速", "量价背离")


def _pos_tier(percent: float | None) -> str:
    """当日涨幅 → 位置档（蓄势/启动/加速/高位；缺值 `—`）。阈值单源 `CS_POS_*`。

    回答「低位启动 vs 已冲高」：同是 p95+ 异动，+4% 刚起步和 +14% 已冲高的
    追入风险完全不同，但旧展示里这一信息淹没在数字列里。
    """
    if not isinstance(percent, (int, float)) or not math.isfinite(percent):
        return "—"
    if percent < CS_POS_LAUNCH:
        return "蓄势"
    if percent < CS_POS_ACCEL:
        return "启动"
    if percent < CS_POS_HIGH:
        return "加速"
    return "高位"


def _motion(consistency: str | None, volume_price: str | None) -> str:
    """一致性 × 量价 → 动向短语（画像串第三段；只压缩已知判据，不发明新含义）。

    优先级：背离 > 全正 > 全负 > 其余 —— 背离是风险提示必须先说；
    `量价齐升` = 三窗同向且放量被价格确认（旧「全正·配合」）；
    `放量滞涨` = 明显放量但价没跟（旧「背离」）；`一致回落` = 三窗同负
    （本层不预判方向，负向异动同样入围，如实描述）。
    """
    cons = consistency or "混合"
    vp = volume_price or "—"
    if vp == "背离":
        return "放量滞涨"
    if cons == "全正" and vp == "配合":
        return "量价齐升"
    if cons == "全正":
        return "稳步走强"
    if cons == "全负":
        return "一致回落"
    if vp == "配合":
        return "反复放量"
    return "动向不明"


def _fmt_money(value: float | None) -> str:
    """金额（元）→ 带符号的万/亿短语（`+4213万` / `-2.1亿` / `持平` / `—`）。

    净额与增量共用同一套单位换算，避免两处各写一份漂移（与 ai_digest 工具同纪律）。
    """
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return "—"
    if value == 0:
        return "持平"
    sign = "+" if value > 0 else "-"
    mag = abs(value)
    if mag >= 1e8:
        return f"{sign}{mag / 1e8:.1f}亿"
    return f"{sign}{mag / 1e4:.0f}万"


def _fmt_main_net(main_net: float | None) -> str:
    """主力净流入（元）→ 人类可读短语（万/亿；缺值 `资金—`）。"""
    if not isinstance(main_net, (int, float)) or not math.isfinite(main_net):
        return "资金—"
    return f"主力{_fmt_money(main_net)}"


def _fmt_main_delta(delta: float | None, rounds: int | None) -> str:
    """近 N 轮新增主力净额 → 画像可选尾段（`·近5轮+1800万`）；缺值返回空串。

    轮距随增量一起传（基准回退时不是固定 5），缺轮距则整段不显示 —— 不硬凑。
    """
    if (
        not isinstance(delta, (int, float))
        or not math.isfinite(delta)
        or not isinstance(rounds, (int, float))
        or not math.isfinite(rounds)
    ):
        return ""
    return f"·近{int(rounds)}轮{_fmt_money(delta)}"


def _fmt_flow_threshold(value: float) -> str:
    """展示资金闸阈值 → 人读单位（元/万/亿；与 `_fmt_main_net` 同纪律，别打 5000000 元）。"""
    if value >= 1e8:
        return f"{value / 1e8:g}亿"
    if value >= 1e4:
        return f"{value / 1e4:g}万"
    return f"{value:g}元"


def _fmt_reentry(count: Any) -> str:
    """个股「重进持续组」尾段：`重进N次`（N 为离开后再次进入的次数）。

    只做展示：计数由 `crosssection.observe` 的进程内单源给出，缺值/低于阈值
    （`CS_REENTRY_MARK_MIN`）返回空串 —— 不可判时不硬凑成 0 次。
    """
    if not isinstance(count, (int, float)) or not math.isfinite(count):
        return ""
    n = int(count)
    if n < CS_REENTRY_MARK_MIN:
        return ""
    return f"·重进{n}次"


def _flow_gate_note(hidden_flow: int, *, stale: bool = False) -> str:
    """展示资金闸的**人读说明**（终端 `≡` 块与网页版口径共用，前端不重拼）。

    文案由本函数单源生成：终端直接打印，面板经 `snapshot_payload.display_flow_note`
    原样渲染。任一端另写一份措辞即会漂移（阈值单位、fail-open 语义、剔除数）。

    `stale=True` 表示当日 f62 快照整轮缺失、资金闸实际未生效；必须显式说出来，
    否则「一只都没剔」会被误读成「没有资金流出的票」。
    """
    note = (
        f"展示资金闸：主力净流入 > {_fmt_flow_threshold(CS_DISPLAY_MIN_MAIN_NET)} 才占位"
        f"（当日跌但流入保留；本轮剔 {hidden_flow} 只，仍落库，资金缺失照常展示）"
    )
    if stale:
        note += " ⚠ 本轮 f62 快照缺失，资金闸未生效"
    return note


def _pct_gate_note(hidden_pct: int) -> str:
    """展示涨幅闸的人读说明（终端/网页共用单源，与 `_flow_gate_note` 同纪律）。"""
    return (
        f"展示涨幅闸：当日涨幅 ≤ {CS_DISPLAY_MAX_PERCENT:g}% 才占位（本轮剔 {hidden_pct} 只，仍落库，涨幅缺失照常展示）"
    )


def _noise_gate_note(hidden_noise: int) -> str:
    """噪音排除闸的人读说明（终端/网页共用单源）。

    2026-12-03 用户决策「每轮太多选择、无法排除干扰」引入。三条判据：
    相对市场落后 > `CS_NOISE_MAX_LAG`% / 三窗口一致性全负 / persist >
    `CS_NOISE_MAX_PERSIST`。措辞只说「剔掉什么」，不说「留下什么更好」——
    排除型判据不给方向，不制造第二结论源。
    """
    return (
        f"噪音闸：剔 逆势>{CS_NOISE_MAX_LAG:g}% / 一致性全负 / 待>{CS_NOISE_MAX_PERSIST}轮"
        f"（本轮剔 {hidden_noise} 只，仍落库，缺数据照常展示）"
    )


def _fmt_main_pct(main_net: Any, amount: Any) -> str:
    """净额 ÷ 当日成交额（%）→ `(占额X.X%)`；分母缺失/非正时返回空串（不硬凑 0）。

    只做展示：净额给体量、占比给跨票可比强度。两者都是当日累计，口径同源、零新增请求。
    """
    if not isinstance(main_net, (int, float)) or not isinstance(amount, (int, float)):
        return ""
    if not math.isfinite(main_net) or not math.isfinite(amount) or amount <= 0:
        return ""
    return f"(占额{main_net / amount * 100:.1f}%)"


def _fmt_stale(s: Mapping[str, Any]) -> str:
    """粘性票标记（2026-12-08 方案 A）：`掉榜N轮`；不在当轮 p95+ 时才显示。

    粘性票的行是它**最后一次在榜时**的快照（不是当前价格）⇒ 必须标出来，
    免得把「N 分钟前的涨幅」误读成当前值。
    """
    v = s.get("pick_stale_rounds")
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        return ""
    n = int(v)
    if n <= 0:
        return ""
    return f"掉榜{n}轮"


def _fmt_act(s: Mapping[str, Any]) -> str:
    """跨日活跃天数 → 画像段（`活跃3天`）；缺值/不可判返回空串（整段省略）。

    口径：`act_days_10` = 该票**近 N 个交易日**在本层 p95+ 出现的天数（不含当日）。
    None = 判据不适用（跨日历史不足窗口）⇒ 不显示（不是「0 天」）。
    """
    v = s.get("act_days_10")
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        return ""
    return f"活跃{int(v)}天"


def _act_band_ok(s: Mapping[str, Any]) -> bool:
    """**跨日活跃**准入闸（2026-12-08 实测后**默认关闭**）。

    判据 = `CS_PICK_ACT_MIN` ≤ `act_days_10` ≤ `CS_PICK_ACT_MAX`；默认上界 99
    ⇒ 不限 ⇒ **恒放行**（闸是「关着的」，代码路径保留以便将来用证据重新启用）。

    ⚠ **为什么默认关闭**（详细证据见 `config_crosssection.CS_PICK_ACT_MAX`）：
      · act 天数在横截面层退化成「常态高波动」标签 —— p95 是横截面**相对排名**，
        高波动股几乎必然天天在前 5% ⇒ 全库 76% 的票 act≥7、36% 是 act=10；
      · 它与主判据**互斥**：act≥7 的票平均在榜 12.9 轮，act≤6 的票平均 35.7 轮；
      · 实测展示口径无稳定增益（不限 +1.35% vs act≤6 +1.47%，差 0.12pp = 噪声），
        逐日只在 3 天起作用、2 天改善 2 天变差；
      · 实测代价：2026-12-08 末轮过前三闸 5 只 → 过闸 **0 只**（用户报「没有数据」）。
    ⇒ **保留画像标签**（`活跃N天`）满足「最近几日活跃有辨识度」的可见性需求，零风险。

    ⚠ 缺值纪律：`act_days_10` 为 None 表示**判据不适用**（跨日历史不足窗口，
    整层都没得算）⇒ 放行（fail-open），**不是**「0 天」。
    """
    v = s.get("act_days_10")
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        return True
    return CS_PICK_ACT_MIN <= float(v) <= CS_PICK_ACT_MAX


def profile_text(s: Mapping[str, Any]) -> str:
    """单条信号 → **中文画像串**（终端 `≡` 行、面板 `画像` 列、AI 素材三出口同源）。

    格式（2026-12-09 自然语言化）：`位置位置，持续N轮，活跃N天，相对强度；动向，主力资金(占额X%)，近K轮新增净额，重进M次`，如
    `启动位置，持续8轮，活跃3天，领涨+2.3%；量价齐升，主力+4213万(占额6.8%)，近5轮+1800万，重进2次`。
    与旧版「A·B·C」标签串**信息完全相同**，只把分隔符换成中文标点、位置档补「位置」二字，
    读起来像一句人话（对齐 AI 报告的描述风格）。后三段可选（增量/轮距/重进次数缺失或
    低于阈值时不追加），缺值整段省略（不留空位/双标点）。

    **跨日活跃段**（2026-12-08 新增）：该票近 N 个交易日在本层 p95+ 出现的天数
    （`act_days_10`，不含当日）。回答「最近几日市场认不认它」—— 用户要的
    「有辨识度」。缺值（判据不适用）整段省略，**不写「0 天」**（0 天是判得了的值）。

    **粘性标记段**（2026-12-08 方案 A）：`掉榜N轮` —— 该票已不在当轮 p95+，
    展示的是它**最后一次在榜时**的快照（涨幅/资金都是那时的值，不是当前值）。
    必须标出来，否则会把旧读数误当现价。

    **相对强度段**（2026-12-03 新增）：该票当日涨幅 − 当轮 p95+ 全体涨幅中位。
    它回答「这票是自己强，还是只是跟着大盘一起动」—— 普涨日绝对涨幅没意义
    （全市场都在涨），必须看相对。措辞只说相对强弱，不说涨跌方向。

    全部由本层自算/快照自带字段派生（零新增请求、不读其它区域），改口径只改这里
    与 `_pos_tier`/`_motion`/`_fmt_main_net`/`_fmt_main_pct`/`_fmt_main_delta`/
    `_fmt_reentry`/`_fmt_rel`/`_fmt_act` —— 不在终端/前端/提示词里重拼。
    """
    persist = int(s.get("persist") or 1)
    # 自然语言连接（2026-12-09）：把旧的「A·B·C」标签串改成中文标点短语，
    # 信息一个不少（每段仍由下方单源函数产出），只是读起来像一句话。
    # 缺值段照旧整段省略（不留空位/双标点）。
    #   · 位置 + 持续 + 活跃 + 掉榜 = 前半句（同一状态，逗号并列）
    #   · 相对强度 / 动向 / 资金 = 后半句（证据，分号递进）
    #   · 近N轮增量 / 重进次数 = 尾句（补充历史）
    first = f"{_pos_tier(s.get('percent'))}位置，持续{persist}轮"
    act = _fmt_act(s)
    if act:
        first = f"{first}，{act}"
    stale = _fmt_stale(s)
    if stale:
        first = f"{first}，{stale}"

    evidence: list[str] = []
    rel = _fmt_rel(s)  # 相对强度段可缺（mkt_median 缺失）⇒ 省略
    if rel:
        evidence.append(rel)
    evidence.append(_motion(s.get("consistency"), s.get("volume_price")))
    evidence.append(
        f"{_fmt_main_net(s.get('main_net'))}{_fmt_main_pct(s.get('main_net'), s.get('amount'))}"
    )

    tail: list[str] = []
    delta = _fmt_main_delta(s.get("main_delta"), s.get("main_delta_rounds"))
    if delta:
        tail.append(delta.lstrip("·"))
    reentry = _fmt_reentry(s.get("reentries"))
    if reentry:
        tail.append(reentry.lstrip("·"))

    out = first + "；" + "，".join(evidence)
    if tail:
        out += "，" + "，".join(tail)
    return out


def _section(s: Mapping[str, Any]) -> str:
    """持续组内的**分节**（描述性归类，非推荐档位；展示顺序见 `SECTION_ORDER`）。

    判定优先级：低位·资金强 > 高位加速 > 量价背离 > 持续走强（默认）。
    每票只归一节。判据全部层内自算 + 快照自带 main_net，不读其它区域数据。
    """
    percent = s.get("percent")
    main_net = s.get("main_net")
    if (
        isinstance(percent, (int, float))
        and math.isfinite(percent)
        and percent < CS_POS_ACCEL
        and isinstance(main_net, (int, float))
        and math.isfinite(main_net)
        and main_net > 0
        and s.get("consistency") == "全正"
        and s.get("volume_price") == "配合"
    ):
        return "低位·资金强"
    if isinstance(percent, (int, float)) and math.isfinite(percent) and percent >= CS_POS_HIGH:
        return "高位加速"
    if s.get("volume_price") == "背离":
        return "量价背离"
    return "持续走强"


#: 分位档位（持续组内子分组），显示顺序：顶部 → 中部 → 边缘。
#: 阈值单源 `CS_PCT_BAND_*`（实测档位，见 config_crosssection docstring）。
PCT_BAND_ORDER: tuple[str, ...] = ("顶部", "中部", "边缘")


def _pct_band(s: Mapping[str, Any]) -> str:
    """当轮复合分位 → 档位名（顶部≥0.99 / 中部≥0.97 / 边缘）。

    数据依据：在持续组内 pct 仍有单调边际（顶部 hit 7.97% / 中部 6.14% / 边缘
    3.15%，去最强日），但**低 persist 时 pct 无区分度** ⇒ 只在持续组内分组，
    不另立展示组（不造第二结论源）。缺值归「边缘」（不可判 ≠ 很强）。
    """
    p = s.get("pct_rank")
    if not isinstance(p, (int, float)) or not math.isfinite(p):
        return "边缘"
    if p >= CS_PCT_BAND_TOP:
        return "顶部"
    if p >= CS_PCT_BAND_MID:
        return "中部"
    return "边缘"


def _quality_rank(s: Mapping[str, Any]) -> int:
    """持续组内的质量序：**纯按分位档**，越大越靠前。

    ⚠️ **2026-12-03 修正**：旧版含 `persist >= CS_STRONG_PERSIST`（13）加分，
    即「待得越久越靠前」。实测方向**相反**（persist 5-10 轮 hit 15.9%，
    50+ 轮 hit 1.2%）—— 反复进榜却没涨 = 滞涨票，旧逻辑专挑最滞涨的排前面。
    `CS_STRONG_PERSIST` 已退休（config 里记了反向证据与复现失败）。

    现在只剩三档：顶部 2 / 中部 1 / 边缘 0。实测「顶部」18.3% 是唯一略高于
    基准 14.7% 的档；「中部」12.8% 反低于「边缘」15.2%（非单调 ⇒ 档位捕捉的
    不是真梯度，只作描述性分堆）。新进组 persist≤1，档位同样适用。
    """
    band = _pct_band(s)
    return {"顶部": 2, "中部": 1, "边缘": 0}[band]


def _rank_tier(s: Mapping[str, Any]) -> int:
    """展示质量层：全正·配合 > 全正·— > 全正·背离/混合·配合 > 其余。

    只看本层自算字段（consistency / volume_price），不引入外部区域数据。
    """
    cons = s.get("consistency")
    vp = s.get("volume_price")
    if cons == "全正" and vp == "配合":
        return 3
    if cons == "全正" and vp == "—":
        return 2
    if cons == "全正" and vp == "背离":
        return 1
    if cons == "混合" and vp == "配合":
        return 1
    return 0


#: 展示分组码（`signal_sort_key` 的首个分量，也是一一对应）：越大越靠前。
#: 终端 `≡` 块按它分两段展示；中间组（`_GROUP_MID`）**不展示**（见 config 注释）。
_GROUP_PERSIST = 2

_GROUP_MID = 1

_GROUP_NEW = 0


def _display_group(s: Mapping[str, Any]) -> int:
    """展示分组（**纯层内**：只用 `persist`，即本层自己的轮次计数器）。

    持续 = 当日累计出现 >=`CS_PERSIST_MIN` 轮；新进 = 当轮首现（persist <= 1）；
    其余（2 <= persist < CS_PERSIST_MIN）归中间组，**不展示、但仍参与排序**
    （要让 AI 素材与终端同源，就不能从排序里挖一个洞）。
    """
    persist = int(s.get("persist") or 0)
    if persist >= CS_PERSIST_MIN:
        return _GROUP_PERSIST
    if persist <= 1:
        return _GROUP_NEW
    return _GROUP_MID


def _display_pct_ok(s: Mapping[str, Any]) -> bool:
    """展示涨幅闸：只挡明确超过上限的票；缺值无法判 ⇒ fail-open 照常展示。
    与 `_display_flow_ok` 同纪律：只在两个展示出口调用，信号仍全部落库、排序键不变。
    """
    pct = s.get("percent")
    if not isinstance(pct, (int, float)) or not math.isfinite(pct):
        return True
    return float(pct) <= CS_DISPLAY_MAX_PERCENT


def _lag_pct(s: Mapping[str, Any]) -> float | None:
    """相对强度（%）= 该票当日涨幅 − 当轮 p95+ 全体涨幅中位数。

    回答「这票是跟着大盘走，还是自己强/自己弱」：横截面 p95 是**相对**排名，
    普涨日所有票都在异动 ⇒ 绝对涨幅没意义，必须减去当轮全体中位。

    缺 `mkt_median`（或该票涨幅缺失）⇒ `None`（不可判，不硬凑 0）。
    分母口径：**当轮 p95+ 全体**（与 `_rel_strength` 的实时计算同源），
    离线可由 `crosssection_signal` 按 (date, round_seq) 分组求 median(percent) 复现。
    """
    pct = s.get("percent")
    med = s.get("mkt_median")
    if not isinstance(pct, (int, float)) or not math.isfinite(pct):
        return None
    if not isinstance(med, (int, float)) or not math.isfinite(med):
        return None
    return float(pct) - float(med)


def _fmt_rel(s: Mapping[str, Any]) -> str:
    """相对强度 → 人读短语（`逆势+2.3%` / `同步` / `逆势-4.1%`）。缺值返回空串。

    ⚠ 措辞只说**相对**强弱，不说涨跌方向 —— 落后 4% 也可能是大盘涨、它没跟。
    """
    rel = _lag_pct(s)
    if rel is None:
        return ""
    if rel >= 1.0:
        return f"领涨{rel:+.1f}%"
    if rel <= -1.0:
        return f"逆势{rel:+.1f}%"
    return "同步"


def _display_noise_ok(s: Mapping[str, Any]) -> bool:
    """**噪音排除闸**（2026-12-03 用户决策「如何排除干扰」）：三合一。

    三条判据（阈值单源 `CS_NOISE_*`，实测依据见 `config_crosssection.py`）：
      ① 逆势闸：相对市场落后超 `CS_NOISE_MAX_LAG`（3%）即剔 —— 实测该子集
         hit 仅 7.9%（基准 14.7%）。**当日大盘普涨时最管用**。
      ② 一致性闸：三窗口方向全负即剔 —— 实测 hit 2.2%（几乎归零）。
      ③ 过热闸：`persist > CS_NOISE_MAX_PERSIST`（25）即剔 —— 实测 hit 5.9%
         （persist 越大越差，见 config 里 2026-12-03 的反向实测）。

    与资金闸/涨幅闸同纪律：**只挡明确不达标的票，缺值一律 fail-open 放行**
    （`mkt_median` 缺失 ⇒ 判不了逆势 ⇒ 放行；「没数据」≠「不合格」）。
    只影响展示位，不改信号集合 / 落库 / 排序键。
    """
    if s.get("consistency") == "全负":
        return False
    rel = _lag_pct(s)
    if rel is not None and rel < -CS_NOISE_MAX_LAG:
        return False
    persist = s.get("persist")
    over_hot = isinstance(persist, (int, float)) and math.isfinite(persist) and float(persist) > CS_NOISE_MAX_PERSIST
    return not over_hot


def _display_flow_ok(s: Mapping[str, Any]) -> bool:
    """展示层资金闸（2026-11-20）：只挡**明确**主力净流入不足的票。

    判据只有 `main_net > CS_DISPLAY_MIN_MAIN_NET`（默认 300 万，严格大于），
    **不看当日涨跌** —— 跌 8% 但主力净流入 >300 万的票照常留，涨 8% 但净流入
    不足 300 万的票不占展示位。快照没给
    `main_net` 时无法判资金 ⇒ fail-open 照常展示（不把「没数据」当「流出」）。
    只在 `snapshot_payload` / `format_terminal_block` 出口调用：信号仍全部落库、
    排序键不变，避免展示层变成第二结论源。
    """
    main_net = s.get("main_net")
    if not isinstance(main_net, (int, float)) or not math.isfinite(main_net):
        return True
    return float(main_net) > CS_DISPLAY_MIN_MAIN_NET


#: 展示闸的**判定顺序**（= 短路顺序：前一闸挡住就不再查下一闸）。
#: ⚠ 终端 `_keep` 与面板两组过滤此前是**三处各写一遍合取**（`flow and pct and noise`）——
#:   加第 4 道闸时只改一处，另一出口就会继续展示被剔的票（且计数也对不上）。
#:   现统一走 `display_ok` / `count_hidden_by_gate`，两个出口只可能同口径。
DISPLAY_GATE_ORDER: tuple[str, ...] = ("flow", "pct", "noise")


def _gate_funcs() -> list[tuple[str, Callable[[Mapping[str, Any]], bool]]]:
    """闸名 → 判定函数，**每次现取**模块属性。

    不缓存函数对象：`DISPLAY_GATES = (("noise", _display_noise_ok), ...)` 这种写法会把
    import 期的对象焊死，测试/回滚 monkeypatch `_display_noise_ok` 后不再生效
    （守卫会变成「看着在测、其实没测」）。
    """
    impl: dict[str, Callable[[Mapping[str, Any]], bool]] = {
        "flow": _display_flow_ok,
        "pct": _display_pct_ok,
        "noise": _display_noise_ok,
    }
    return [(name, impl[name]) for name in DISPLAY_GATE_ORDER]


def display_hidden_gate(s: Mapping[str, Any]) -> str | None:
    """该票被哪一道展示闸挡下 ⇒ `"flow"` / `"pct"` / `"noise"`；可展示 ⇒ `None`。

    ⚠ **每票只记第一道**（短路顺序）：同一票同时资金不足且涨幅过高很常见，
    按闸各记一次会得出「剔除总数 > 信号数」这种无法对账的首行（与「剔除必留痕」
    的初衷相反：数字看着有，却加不出总量）。
    """
    for name, ok in _gate_funcs():
        if not ok(s):
            return name
    return None


def display_ok(s: Mapping[str, Any]) -> bool:
    """能否占展示位（两个展示出口的**唯一**判据）。"""
    return display_hidden_gate(s) is None


def count_hidden_by_gate(signals: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """按闸归因计数（互斥 ⇒ **三类之和 = 被挡下的只数**，可加总对账）。"""
    out: dict[str, int] = dict.fromkeys(DISPLAY_GATE_ORDER, 0)
    for s in signals:
        gate = display_hidden_gate(s)
        if gate:
            out[gate] += 1
    return out


def is_pick_candidate(s: Mapping[str, Any]) -> bool:
    """**今日优选池「稳档」**准入（2026-12-04 用户重定义；2026-12-08 加跨日活跃带）。

    用户痛点：「横切面每轮刷新有脉冲特点，担心买入后回落，所以犹豫不决」
    ⇒ 目标是「此刻买入 → 收盘」的日内收益与回落率，**不是**次日 hit。
    ⚠ 2026-12-08 用户澄清真实操作是「当日买入 + 次日卖」，用「盘中入场→今日收盘」
    代理 ⇒ 本函数的判据全部按**日内口径**实测。

    三条实测判据（阈值单源 `CS_PICK_MIN_SEEN` / `CS_PICK_MAX_PCT` / `CS_PICK_ACT_*`）：
      ① 在榜轮数 ≥ 30（≈30 分钟）：当日累计进 p95+ 的次数高 ⇒ **已在场很久**，
         不是刚冲上来的脉冲。实测「在榜轮数」是本层**最强的单因子**且单调：
         1-14 轮 -0.56%/回落 64.8% → 30-59 轮 +0.32%/52.2% → 60+ 轮 +0.43%/46.6%
         （90+ 轮 +2.05%/31.1%）。
         ⚠ 门槛 60 在**池级**略优（+1.02%/回落 40.5% vs +0.62%/47.7%），但**展示口径
         两者几乎打平**（+1.45%/29.3% vs +1.47%/32.8%）—— 门槛提高的收益被「池子变小、
         每轮不足 3 只」吃掉；而**供给**差很多（≥30：候选池/轮中位 1 只、零只轮次 33%、
         首只出票 13:36；≥60：中位 0 只、零只轮次 60%、首只出票 13:59）⇒ 取 30。
      ② 当前涨幅 < 8%：不追高。实测涨幅越高日内回落越重（同池对照：无上限
         +1.14%/回落 39.8% → <8% +1.53%/回落 36.3%）。
      ③ **排除「天天异动」**（`act_days_10` ≤ `CS_PICK_ACT_MAX`=6）：近 N 个交易日
         **反复**进 p95+ 的票 = 已被反复炒作 = 追高风险（次日 hit 口径下 8+ 天档
         hit 仅 1.8% vs 基准 10.1%）。实测在 ①② 之上：日内 +1.02% → +1.24%、
         回落 40.5% → 38.4%、10分位 -2.50% → -2.25%。
         ⚠ **不设下界**：「没出现过的新面孔」（≤2 天）实测反而最好（+1.39%/回落 38.8%），
         硬筛「必须活跃过」方向是反的。
    外加一条**排除型**判据（阈值单源 `CS_PICK_MIN_MAIN_NET`）：当日累计主力净额
    < -1000 万即剔。它是闸不是准入 —— 缺值 fail-open（与展示层资金闸同纪律）。
    实测依据与代价见 `config_crosssection.py` 的 CS_PICK_MIN_MAIN_NET 注释。

    实测（14 个已收盘日 / 15.2 万条入场观测，基准 日内 -0.11% / 回落 58.1%）：
    展示口径（实际给出 3 只）：①② + 资金闸 = +1.35% / 回落 33.1%；
    再加 ③（排除天天异动）= **+1.47% / 回落 32.8% / 10分位 -1.61%**
    （随机 3 只基线 +0.27% / 44.5% / -3.14% ⇒ 超额 +1.20pp，单边 p=0.0%）。

    ⚠ **与次日目标方向相反，别混用**：同一批数据里「收盘涨幅越高，次日 hit 越高」
    （8-10% 档 11.1% → 16-18% 档 42.7%）。两个目标不同口径，各自单源、不得互相引用。
    ⚠ 「在榜轮次越大越好」也只对**日内**口径成立；次日口径下它越大越差。

    ⚠ **不做池内排名 ≠ 不做排序**：旧结论「排序打不过随机」只对**次日标签**成立；
    对日内目标，`在榜轮数降序` 是可用的排序键（`crosssection_daily.select_pick`）。

    缺值纪律分三类：`persist` / `percent` 缺失 ⇒ 判不了 ⇒ **不进稳档**（准入）；
    `main_net` 缺失 ⇒ 判不了是否大额流出 ⇒ **放行**（排除型闸）；
    `act_days_10` 缺失 ⇒ **判据不适用**（跨日历史不足窗口，整层都没得算）⇒ 放行。
    """
    seen = s.get("persist")
    if not isinstance(seen, (int, float)) or not math.isfinite(seen):
        return False
    if float(seen) < CS_PICK_MIN_SEEN:
        return False
    pct = s.get("percent")
    if not isinstance(pct, (int, float)) or not math.isfinite(pct):
        return False
    if float(pct) >= CS_PICK_MAX_PCT:
        return False
    if not _act_band_ok(s):
        return False
    net = s.get("main_net")
    return not (
        isinstance(net, (int, float))
        and not isinstance(net, bool)
        and math.isfinite(net)
        and float(net) < CS_PICK_MIN_MAIN_NET
    )


def _act_gate_text() -> str:
    """跨日活跃闸的人读说明（终端/面板/AI 三出口共用单源）。

    闸**关闭**（上界 99 = 不限）⇒ 返回空串（口径说明里不出现这一条，
    免得用户以为它在起作用 —— 「活跃N天」只是画像标签）。
    """
    if CS_PICK_ACT_MAX >= 99:
        return ""
    if CS_PICK_ACT_MIN <= 0:
        return f"非天天异动（近10日异动≤{CS_PICK_ACT_MAX}天）"
    return f"近期活跃{CS_PICK_ACT_MIN}~{CS_PICK_ACT_MAX}天"


def pick_display_row(s: Mapping[str, Any]) -> dict[str, Any]:
    """优选池行 → 与 `_signal_row` 同形的展示行（供面板下发）。

    画像由 `profile_text` 单源拼（同逐轮组），前端不重拼。
    """
    return {
        "symbol": s.get("symbol"),
        "name": s.get("name"),
        "price": s.get("price"),
        "percent": s.get("percent"),
        "persist": int(s.get("persist") or 1),
        "profile": profile_text(s),
        "section": _pct_band(s),
        "pick_tier": s.get("pick_tier"),
        "pick_seq": s.get("round_seq"),
    }


def signal_sort_key(s: Mapping[str, Any]) -> tuple[float, ...]:
    """终端 `≡` 块与 AI 素材**共用**的展示排序键（2026-11-17 改分组优先）。

    先分组（稳定锚点），再比质量/持续/强度：
      展示分组（持续 > 中间 > 新进）
      → 质量层(全正·配合 > 全正·— > 其余) → 当日轮次 → 横截面分位 → 额涌 → 量比。
    返回「越小越靠前」的元组（各键取负）。轮次/分位等缺值按 0 参与，
    与 `_zscore` 的缺值纪律一致：缺值是「未知」而非「很强」。

    ## persist 改为**升序**（2026-12-03 反向实测修正）
    旧键里 persist 是**降序**（`-persist`，待得久的排前），且 `_quality_rank`
    还额外给 `persist>=13` 加质量分 —— 两处同向，都把「在榜上待得久」当优势。
    实测**方向相反**（10 个交易日 / 去重 n=1808）：
      persist 5-10 轮 → hit 15.9% / avg +0.75%
      11-15 轮 → 14.5% / +0.46%
      16-25 轮 → 13.0% / +0.19%
      26-50 轮 → 8.6% / -0.83%
      50+ 轮 → 1.2% / -1.21%
    机理：反复进 p95+ 却始终没涨 = 「异动但没动起来」的滞涨票。
    ⇒ 改升序（轮次少的排前）。闸内（persist<=25）复测：多折 OOS 展示位口径
      4/5 折正增益（+0.2~+1.1pp）、去重口径 5/5 折正（+0.4~+1.4pp）。
    过热 persist（>25）由**噪音闸**拦掉，不靠排序 ⇒ 两处口径不要重复。
    ⚠️ 分位档仍是第一层排序依据（顶部 18.3% vs 基准 14.7%，唯一高于基准的档）。

    ## 为什么「早盘低位」在质量层之后、轮次之前（2026-11-30）
    用户体感：早盘涨得少但能进组的票，后续走势更好。实测（9 日 / 7349 首进快照）：
    早盘(10:00 前) × 首进 <3% ⇒ hit≥7% 25.8% / 平均 +2.13%，是本层最强组合；
    而该组合里 persist 低的反比 persist 高的更好（30.0% vs 25.1%）⇒
    **首进位置比持续性更有预测力**，故必须排在「轮次」之前，否则永远被
    persist 高的票压住 —— 这正是「等涨起来才排到前面」的机制。
    放在质量层之后：质量层是本层自算的即时强度，先保证「确实是异动」再谈位置。

    ## 为什么分组提到质量层前面（2026-11-17）

    旧键是「质量层 → 轮次 → 分位…」，而 `全正·配合` 在 **1 轮窗口**里噪声极易
    达成 ⇒ 实测当日展示行相邻两轮重叠**中位数 1/8**（几乎整屏换新），人读不出重点
    （用户原话：「变化太快，眼花缭乱不知道咋选」）。稳定的票确实存在（当日 756 只
    里 180 只出现过 >=5 轮），但被单轮噪声顶下去了。
    分组后：持续组内部仍按质量→轮次→分位排（组内质量闸不变）。
    """
    return (
        -float(_display_group(s)),
        -float(_quality_rank(s)),
        -float(_rank_tier(s)),
        float(s.get("persist") or 0),
        -float(s.get("pct_rank") or 0.0),
        -float(s.get("amount_surge") or 0.0),
        -float(s.get("vol_ratio") or 0.0),
    )


def _fmt_num(v: float | None, digits: int = 2, suffix: str = "") -> str:
    if v is None or not isinstance(v, (int, float)) or not math.isfinite(v):
        return "—"
    return f"{v:.{digits}f}{suffix}"


#: 本层**面向面板（web）的列投影**。终端 `≡` 块是自由文本（宽度靠 f-string 拼），
#: 故这张表只服务面板 —— 但字段名与 `_row()` 逐个对应，改一边要同改另一边。
#: 2026-11-19（方案二）：数字列撤出终端/面板（仍落库），改画像 + 分节；
#: `画像` 列吃 `profile_text`（Python 拼，前端不重拼——重拼即第二份口径）。
COLS_CS: tuple = (
    ("#", 3, "r"),
    ("代码", 12, "l"),
    ("名称", 10, "l"),
    ("现价", 8, "r"),
    ("涨幅", 8, "r"),
    ("轮次", 6, "r"),
    ("分节", 12, "l"),
    # 画像含可选「近K轮新增」+「重进M次」+「活跃N天」尾段：实测旧最长 59ch，
    # 加尾段后需更宽（2026-12-08 再加「活跃N天」⇒ 72 → 78）。
    # 前端按 `spec.width}ch` 设 minWidth，单位即可见宽度。
    ("画像", 78, "l"),
)


def _signal_row(s: Mapping[str, Any]) -> dict[str, Any]:
    """单条信号 → 面板行（**纯标量**，键名与 `COLS_CS` 的单元格取值一一对应）。

    `profile`/`section` 由 Python 单源拼（`profile_text`/`_section`），前端原样渲染，
    **不在 TS 里重拼**（重拼即第二份口径）。数字列不再下发（仍落库可回查）。
    """
    return {
        "symbol": s.get("symbol"),
        "name": s.get("name"),
        "price": s.get("price"),
        "percent": s.get("percent"),
        "persist": int(s.get("persist") or 1),
        "profile": profile_text(s),
        "section": _pct_band(s),
    }
