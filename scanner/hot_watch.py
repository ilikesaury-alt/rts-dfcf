"""沪深飙升榜「极有可能大涨」独立观察区（2026-09-11 自 rts-xueqiu 合入）。

与主线（创业板 + 次日大涨 next_day 口径）**完全解耦**的第二观察维度，回答的是
不同问题：主线问「哪只明天可能大涨」，本区问「哪只今天正在启动、极可能继续大涨」。

三条硬性边界（改动前请先读，避免把两个口径混起来）
------------------------------------------------
1. **样本面**：仅创业板个股（300/301），与主线 `filter_gem_stocks` 同口径。
   剔除沪深主板、科创板(688)、北交所(8/4)、ETF/基金(15/16/5x)、港股、ST/退市。
2. **不进主线任何链路**：结果不写 `recommendations`、不参与复合评分/档位/🎯 画像、
   不进飞书主卡片。落库仅为本区自己的连击跟踪（`hot_watch_hits`）。
3. **口径独立**：按「榜单热度跃升 + 当日动能 + 量能」加权（rank_change 35 /
   percent 25 / price 15 / 量能 25），与 next_day 校准无关于是本区不做
   `--rescore` 回放、不参与 portfolio_backtest。

风险门与标记（2026-09-16 统一）
----------------------------
「口径独立」指的是**选股口径**，不是**风险口径** —— 一个区不该因为口径不同就少几道风险门。
故：
- **硬门**走 `display_gates.common_hard_gate`（与 v1 池选 / v1 回捞同一实现、同一阈值源）：
  ST / 样本面 / 状态 / 报价 / 量 / 价格(`MAX_STOCK_PRICE`) / 市值 / 资金流出
  (`FUND_OUTFLOW_NET_PCT`)。本区在两处**收紧**（显式传参）：市值上限取
  `HOT_MAX_MARKET_CAP`(300 亿，比主线的 500 亿更严)、样本面额外要求 exchange ∈ SH/SZ。
  本区专有的涨跌停与涨幅带（`HOT_MIN_PERCENT`/`HOT_MAX_PERCENT`）留在 `hard_exclude`
  本地 —— 它们需要昨收推算的涨跌停价，且「必须上涨」是本区取样定义而非风险门
  （回捞区的取样条件方向相反）。
- **标记**与 v1 池选 / v1 回捞同源：资金流（`fund_flow_signal` → 终端 ▼/▼▼、卡片 🔴/🔴🔴）
  与日线美感（`display_gates.beauty_marks_daily`）。因本区不抓分时，美感只有「稳」一档，
  结构上不会出现「稳★」；同理资金流 ≤-8% 已被硬门剔除，图标不会出现「▼▼」；
  正流入的 ▲/🟢 自 2026-09-28 起**不再画**（无区分度，见 view.model._FUND_FLOW_ICON）。

数据源与补全分工（2026-09-11 实测，勿互换）
------------------------------------------
- 榜单：`hot_stock/new_list.json`（= `api.fetch_biaosheng`，同一接口同一排序键
  `order_by=rank_change`），**直接复用主轮已抓的榜单**，不再单独发一次请求。
- 批量补全 `batch/quote.json`：有 volume/amount/turnover_rate/market_capital/
  last_close，**无** volume_ratio/limit_up/limit_down（实测恒 None）。2 请求/100 票。
- **量比（打分用）**：`market_extra_cache` 的 fund_flow 快照（东财 `f10`，
  `_snapshot_vol_ratio_map`）。2026-10-08 起改由此取值 —— 此前依赖 detail 补拉，
  但补拉发生在打分与排序**之后** ⇒ `HOT_W_VOLUME` 里量比占的 15 分从不参与排序
  （详见该函数 docstring）。与 `main_pct` 同一响应行，`collect_market_extra`
  刷新后即可读，**零额外请求**，且与榜外段/榜内异动段**同源同键**。
- 单票 detail `quote.json?extend=detail`：额外有 volume_ratio/limit_up/limit_down，
  1 请求/票 —— 故只对最终前 `HOT_DETAIL_TOP` 名调用。**职责已收窄**为
  「真实涨跌停价 + 前 N 名展示精度」，排序不再依赖它。
- 涨跌停价：batch 不给，由 `last_close` 按板块幅度推算（见 `limit_prices`），
  保证硬排除不依赖可选的 detail 补拉（补拉失败时排除口径不变）。

失败纪律：只捕获 `EXTERNAL_FAILURES`（网络/超时/JSON 脏值），编程错误冒泡；
本区任何异常由 `run_hot_watch` 外层兜住，主循环不受影响。
"""

from __future__ import annotations

import contextlib
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from scanner.concept import attach_display_boards
from scanner.config import (
    HOT_BEAUTY_GATE_ENABLED,
    HOT_DETAIL_TOP,
    HOT_DISPLAY_TOP,
    HOT_ENRICH_LIMIT,
    HOT_FUND_FLOW_FILTER_ENABLED,
    HOT_LIMIT_DOWN_TOLERANCE,
    HOT_LIMIT_UP_NEAR,
    HOT_MAX_MARKET_CAP,
    HOT_MAX_PERCENT,
    HOT_MIN_PERCENT,
    HOT_PRICE_DECAY_TO,
    HOT_PRICE_IDEAL_HIGH,
    HOT_PRICE_IDEAL_LOW,
    HOT_RANK_CHANGE_CAP,
    HOT_STREAK_RESET_DAYS,
    HOT_TR_FULL,
    HOT_VOLUME_NO_DATA,
    HOT_VOLUME_SINGLE_FACTOR,
    HOT_VR_FULL,
    HOT_VR_WEIGHT,
    HOT_W_PERCENT,
    HOT_W_PRICE,
    HOT_W_RANK_CHANGE,
    HOT_W_VOLUME,
    TREND_MARK_ENABLED,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot
from scanner.display_gates import beauty_marks_daily, common_hard_gate
from scanner.limit_rules import limit_pct_for as limit_pct_for  # noqa: F401 (re-export)
from scanner.limit_rules import limit_prices as limit_prices  # noqa: F401 (re-export)
from scanner.utils import EXTERNAL_FAILURES, accum_5d, is_st, to_float

logger = logging.getLogger(__name__)

# 本区样本面白名单（代码 6 位前缀）。is_hot_universe 现状**只用 GEM 前缀**——
# 样本面已从合入时的「沪深主板+创业板」收窄为「仅创业板」（与主线 filter_gem_stocks 对齐）。
# `_HOT_MAIN_PREFIXES` 随之失去消费方，但**有意保留**：它是把样本面放宽回沪深主板时
# 唯一需要改动的常量（宽回即 `c.startswith(_HOT_MAIN_PREFIXES + _HOT_GEM_PREFIXES)`）。
_HOT_MAIN_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
_HOT_GEM_PREFIXES = ("300", "301")


@dataclass
class HotCandidate:
    """榜单字段 + 行情补全字段合并后的候选（纯内存，不落 recommendations）。"""

    symbol: str
    code: str
    name: str
    exchange: str
    current: float
    percent: float
    rank_change: int
    rank: int
    volume: float = 0.0  # 成交量（股）
    amount: float = 0.0  # 成交额（元）
    market_capital: float = 0.0
    float_market_capital: float = 0.0
    turnover_rate: float = 0.0
    volume_ratio: float = 0.0
    limit_up: float = 0.0
    limit_down: float = 0.0
    status: int = 1
    score: float = 0.0
    streak: int = 1
    reasons: list[str] = field(default_factory=list)
    # ── 5日累计（2026-09-18）──
    # 从 daily_kline 缓存计算，排除今日 bar（与主线「5日累计」列同口径）
    accum_5d: float | None = None
    # ── 展示标记（2026-09-16）──
    # 与 v1 池选 / v1 回捞**同一判定源**，本区只负责取值，成形（终端 ANSI 三角 /
    # 卡片 emoji）留给各出口。
    # ff_pct：主力净占比（DB 当日快照）。硬门已剔除 ≤ FUND_OUTFLOW_NET_PCT(-8%)，
    #   正向档 2026-09-28 起也不画 ⇒ 图标实际只可能落到「▼」或空（中性），
    #   「▲▲/▲」与「▼▼」在本区结构上都不可达。
    # beauty：**只有日线档**（"稳" / ""）。本区不抓分时数据，结构上不可能有「稳★」。
    #   注意 `HOT_BEAUTY_GATE_ENABLED` 开启（默认）时，本区**所有**通过的行都满足日线
    #   美感 → 整列恒为「稳」。这不是 bug：它回答的是「这一行确实过了日线美感门」，
    #   把门关掉（RTS_HOT_BEAUTY_GATE=0）后标记才重新有区分度。
    ff_pct: float | None = None
    beauty: str = ""
    # ── 板块（2026-09-22）──
    # 展示用板块名，由 `concept.attach_display_boards` 在返回前**就地填**（渲染层只读
    # 不算）。取值与 v1 池选「板块」列同一条回退链 ⇒ 同一只票在两处显示同一个名字。
    # 空 = 板块数据整体取不到（渲染为 —，不是「其他」：空是取数失败，「其他」是
    # 确实没匹配上关键词，两者语义不同）。
    sector: str = ""


# ── 样本面与涨跌停价 ────────────────────────────────────────────────────────


def is_hot_universe(exchange: str, code: str) -> bool:
    """是否属于本区样本面：仅创业板个股（300/301）。

    code 传 6 位代码或带前缀 symbol 均可（`_strip_code` 兼容）。
    白名单判定 —— 沪深主板/科创板(688)/北交所(8,4)/ETF(15,16,5x)/港股一律 False。
    """
    if exchange not in ("SH", "SZ"):
        return False
    c = _strip_code(code)
    if len(c) != 6 or not c.isdigit():
        return False
    return c.startswith(_HOT_GEM_PREFIXES)


def _strip_code(code: str) -> str:
    """去掉 SH/SZ/BJ 交易所前缀，取 6 位纯代码。

    2026-09-28：`limit_pct_for`/`limit_prices` 已迁至 `scanner/limit_rules.py`，
    但本函数仍被 `is_hot_universe` 与 `hard_exclude` 使用，故保留在本模块。
    """
    if len(code) > 2 and code[:2] in ("SH", "SZ", "BJ"):
        return code[2:]
    return code


# 涨跌停幅度判定**单源在 scanner/limit_rules.py**（2026-09-28 抽出）：
# `intraday_tactics` 也要按板块制度判涨停，两处各写一份必然口径漂移 —— 它此前
# 硬编码 `today_pct >= 9.8`（主板 10% 口径），而本仓样本面是创业板 20%，导致
# 规则 6 在没涨停的票上误发「💰落袋」。上面两行 `as` 别名是 re-export，
# 既有 `from scanner.hot_watch import limit_pct_for` 的调用方与测试不受影响。


# ── 硬性排除 ────────────────────────────────────────────────────────────────


def hard_exclude(c: HotCandidate, ff_pct: float | None = None) -> str | None:
    """硬性排除（必要条件，任一命中即剔除）。返回排除原因，通过返回 None。

    分两层（2026-09-16 重构）：
      1. **通用风险门** —— ST / 样本面 / 状态 / 报价 / 量 / 价格 / 市值 / 资金流出，
         走 `display_gates.common_hard_gate`，与 v1 池选、v1 回捞**同一实现、同一阈值源**。
         市值上限显式收紧到 `HOT_MAX_MARKET_CAP`(300 亿)：比主线的 500 亿更严，
         「大盘股弹性不足」是本区自有口径（允许收紧，不允许放宽）。
         资金流出只在 `HOT_FUND_FLOW_FILTER_ENABLED` 打开时才有值可用（由调用方
         决定传不传 ff_pct），关掉开关即恢复「本区不做资金流门」的历史行为。
      2. **本区专有门** —— 涨跌停位置与涨幅带。它们需要由昨收推算的涨跌停价
         （只有本区拿得到 last_close），且「必须处于上涨状态」是本区的**取样定义**
         而非风险门（回捞区的取样条件方向相反），故不并入通用层。

    ff_pct 缺省 None = 本区当前不做资金流门（开关关闭 / 无数据）。
    """
    reason = common_hard_gate(
        name=c.name,
        code=c.code,
        current=c.current,
        market_cap=c.market_capital,
        volume=c.volume,
        status=c.status,
        ff_pct=ff_pct,
        max_market_cap=HOT_MAX_MARKET_CAP,
    )
    if reason:
        return reason
    # ── 本区专有（含两处**收紧**，见上）──
    # 样本面：通用门只按代码前缀判定（is_gem），本区还要拒掉榜单里混入的港股/外板行
    # （exchange 非 SH/SZ）——这是收紧，与 `prefilter_board` 的白名单同一实现。
    if not is_hot_universe(c.exchange, c.code):
        return "非创业板个股(非沪深交易所)"
    if c.limit_down > 0 and c.current <= c.limit_down * HOT_LIMIT_DOWN_TOLERANCE:
        return "已触及跌停"
    if c.percent <= HOT_MIN_PERCENT:
        return "当前非上涨状态"
    if c.limit_up > 0 and c.current >= c.limit_up * HOT_LIMIT_UP_NEAR:
        return f"已封涨停({c.percent:.2f}%), 追高性价比低"
    if c.percent > HOT_MAX_PERCENT:
        return f"涨幅过高({c.percent:.2f}%>{HOT_MAX_PERCENT:.0f}%)"
    return None


# ── 打分（合计 100）────────────────────────────────────────────────────────


def _log_norm(value: float, cap: float) -> float:
    """对数归一化到 [0,1]：压缩极值差距（rank_change 实测可达 9000+）。"""
    if value <= 0 or cap <= 0:
        return 0.0
    return min(1.0, math.log1p(value) / math.log1p(cap))


def score_rank_change(c: HotCandidate) -> float:
    return _log_norm(float(c.rank_change), HOT_RANK_CHANGE_CAP)


def score_percent(c: HotCandidate) -> float:
    """涨幅在 (0, HOT_MAX_PERCENT] 内递增：越接近上限动能越强。

    硬性排除已剔除 > 上限的标的，故以上限为满分基准。
    """
    if c.percent <= 0:
        return 0.0
    return min(c.percent / HOT_MAX_PERCENT, 1.0)


def score_price(c: HotCandidate) -> float:
    """价格特征：理想区间 [3,40] 满分（低价弹性好），超上限线性衰减，低于下限略降。"""
    price = c.current
    if price <= 0:
        return 0.0
    if HOT_PRICE_IDEAL_LOW <= price <= HOT_PRICE_IDEAL_HIGH:
        return 1.0
    if price < HOT_PRICE_IDEAL_LOW:
        return max(0.35, price / HOT_PRICE_IDEAL_LOW)
    return max(0.0, 1.0 - (price - HOT_PRICE_IDEAL_HIGH) / (HOT_PRICE_DECAY_TO - HOT_PRICE_IDEAL_HIGH))


def score_volume(c: HotCandidate) -> float:
    """量能活跃度：量比 + 换手率。

    量比在批量补全里缺失（batch 接口无该字段）时以换手率为主 —— 该回退路径是
    rts-xueqiu 原有语义，非本项目新增的降级。
    """
    vr = c.volume_ratio
    tr = c.turnover_rate
    vr_score = min(max(vr, 0.0) / HOT_VR_FULL, 1.0) if vr > 0 else 0.0
    tr_score = min(max(tr, 0.0) / HOT_TR_FULL, 1.0) if tr > 0 else 0.0
    if vr > 0 and tr > 0:
        return HOT_VR_WEIGHT * vr_score + (1 - HOT_VR_WEIGHT) * tr_score
    if tr > 0:
        return tr_score * HOT_VOLUME_SINGLE_FACTOR
    if vr > 0:
        return vr_score * HOT_VOLUME_SINGLE_FACTOR
    return HOT_VOLUME_NO_DATA


def compute_score(c: HotCandidate) -> float:
    return (
        HOT_W_RANK_CHANGE * score_rank_change(c)
        + HOT_W_PERCENT * score_percent(c)
        + HOT_W_PRICE * score_price(c)
        + HOT_W_VOLUME * score_volume(c)
    )


def build_reasons(c: HotCandidate) -> list[str]:
    """可读的筛选理由（JSON/日志消费，不影响排序）。"""
    rs: list[str] = []
    if c.rank_change >= 5000:
        rs.append(f"飙升榜排名暴升{c.rank_change}位, 热度断层领先")
    elif c.rank_change >= 2000:
        rs.append(f"排名大幅上升{c.rank_change}位")
    elif c.rank_change >= 800:
        rs.append(f"排名上升{c.rank_change}位")
    else:
        rs.append(f"排名小幅上升{c.rank_change}位")

    if c.percent >= 6:
        rs.append(f"涨幅{c.percent:.2f}%, 接近阈值上沿, 动能强")
    elif c.percent >= 3:
        rs.append(f"涨幅{c.percent:.2f}%, 稳步上行")
    else:
        rs.append(f"涨幅{c.percent:.2f}%, 小幅翻红(位置低较安全)")

    if c.current <= 10:
        rs.append(f"现价仅{c.current:.2f}元, 低价弹性大")
    elif c.current <= 40:
        rs.append(f"现价{c.current:.2f}元, 价格适中易拉升")
    else:
        rs.append(f"现价{c.current:.2f}元")

    if c.volume_ratio >= 3:
        rs.append(f"量比{c.volume_ratio:.2f}, 显著放量")
    elif c.volume_ratio >= 1.5:
        rs.append(f"量比{c.volume_ratio:.2f}, 温和放量")

    if c.turnover_rate >= 15:
        rs.append(f"换手{c.turnover_rate:.1f}%, 交投极为活跃")
    elif c.turnover_rate >= 7:
        rs.append(f"换手{c.turnover_rate:.1f}%, 活跃度良好")

    if c.market_capital > 0:
        cap_yi = c.market_capital / 1e8
        if cap_yi <= 80:
            rs.append(f"市值仅{cap_yi:.0f}亿, 小盘易炒作")
        elif cap_yi <= 150:
            rs.append(f"市值{cap_yi:.0f}亿, 中盘弹性尚可")
    return rs


# ── 候选构建 ────────────────────────────────────────────────────────────────


def _num(v: Any, default: float = 0.0) -> float:
    """安全转 float：None/字符串/NaN/inf → default（与 utils.to_float 同语义）。"""
    f = to_float(v, None)
    if f is None or not math.isfinite(f):
        return default
    return f


def prefilter_board(raw_items: Sequence[dict]) -> list[dict]:
    """榜单预筛：只用榜单自带字段剔除明显不合格者，减少后续补全请求量。

    与 rts-xueqiu 同策略（先预筛再补全）。注意 percent 上界**不在此处**截断：
    涨幅过高的判定依赖补全后的真实行情（榜单 percent 与 quote percent 偶有差异），
    留到 hard_exclude 统一判定，避免两处口径分叉。
    """
    prelim: list[dict] = []
    for it in raw_items:
        symbol = str(it.get("symbol") or "")
        name = str(it.get("name") or "")
        exch = str(it.get("exchange") or "")
        if is_st(name):
            continue
        if not is_hot_universe(exch, symbol):
            continue
        if _num(it.get("percent")) <= 0:
            continue
        prelim.append(it)
    # 按排名上升幅度倒序：补全额度有限时优先覆盖热度跃升最猛的
    prelim.sort(key=lambda x: _num(x.get("rank_change")), reverse=True)
    return prelim


def _snapshot_vol_ratio_map(conn, symbols: Sequence[str]) -> dict[str, float]:
    """全市场 fund_flow 快照 → `{symbol: vol_ratio}`（缺失/无该键则不出现）。

    ## 为什么要改从快照取量比（2026-10-08 修复 P1）

    `HOT_W_VOLUME`(25 分) 里量比维度占 `HOT_VR_WEIGHT`(0.6) ⇒ **15 分**，
    但修复前这 15 分**从未参与排序**，原因是取数时序：

        build_candidates(...)          ← score_volume 在这里算完，volume_ratio 恒 0
        passed.sort(key=(-score, ...))  ← 排序在此定死
        for c in passed[:HOT_DETAIL_TOP]: ← 补拉 detail 才拿到真量比，但**不重算分数**

    根因是雪球 `batch/quote.json` 的字段集 `_HOT_QUOTE_FIELDS`（16 个）**不含**
    `volume_ratio` —— 批量接口不提供，只有单票 `quote.json?extend=detail` 才有。
    于是打分时 `score_volume` 永远走「只有换手率」的单项回退
    （`tr_score * HOT_VOLUME_SINGLE_FACTOR`），实测同换手率的两只票**排序完全无法区分**
    —— 表里显示的量比是真值，排序用的却不是。

    ## 修法：改从 `market_extra_cache` 快照取

    - 与 B 段（`offboard_watch._snapshot_row_to_candidate`）、榜内异动段
      （`onboard_anomaly._snapshot_vol_ratio_map`）**同源同键** ⇒ 三段量比口径一致；
    - `vol_ratio`（东财 `f10`）与 `main_pct` 在**同一响应行、同一落库路径**，
      `run_hot_watch` 开头已调 `collect_market_extra` 刷新 ⇒ **零额外请求成本**；
    - 实测快照覆盖全市场 1412 只创业板、100% 带 `vol_ratio`。

    ⚠ 与 detail 补拉的关系：detail 仍在 `run_hot_watch` 里跑，但**只用于展示口径**
      （`limit_up`/`limit_down` 真实涨跌停价）。它带回来的 `volume_ratio` 仍会写入
      `c.volume_ratio`（覆盖快照值），这在两个方向上都无害：
        · 排序：已用快照量比算完，detail 发生在排序之后，不影响名次；
        · 展示：detail 是雪球原值，与快照同为「量比」定义，展示更精确；
      且它只覆盖前 `HOT_DETAIL_TOP` 名 ⇒ **同一张表内可能出现「前 5 名用 detail
      量比、其余用快照量比」的混合来源**。这是**可接受的**：两者定义相同，差异在
      小数位级别，而排序口径（快照）是统一且确定的。

    ⚠ 残留口径差：快照可能滞后于实时价（`collect_market_extra` 超时/失败轮里未取到的
      行保持上一轮值；2026-10-16 起"取到多少落多少"，不再只落当轮候选），
      见 `offboard_watch._apply_live_quote` 的 docstring。与 B 段同款问题，
      显式记录而非假装没有。
    """
    if conn is None or not symbols:
        return {}
    try:
        snapshot = get_market_extra_snapshot(conn, "fund_flow", copy=False)
    except EXTERNAL_FAILURES as e:
        logger.warning("A 段量比快照取数失败（按无量比继续）: %s", e)
        return {}
    out: dict[str, float] = {}
    for sym in symbols:
        payload = snapshot.get(sym)
        if not payload:
            continue
        vr = to_float(payload.get("vol_ratio"), None)
        if vr is not None and vr > 0:
            out[sym] = vr
    return out


def build_candidates(
    board_items: Sequence[dict],
    quotes: dict[str, dict],
    conn=None,
) -> tuple[list[HotCandidate], list[HotCandidate]]:
    """合并榜单 + 补全行情 → 通过硬排除的候选（已按评分降序）。

    返回 (通过候选, 被排除候选)。被排除者仅用于调试/日志，不落库。
    conn: 数据库连接，用于美感门/美感标记（K 线）与资金流过滤/标记取数
    （可选，None 时两样都跳过 —— 离线自检路径）。

    「门」与「标记」是两个开关，刻意解耦：
      - 门（是否剔除）：美感门 = HOT_BEAUTY_GATE_ENABLED、资金流门 = HOT_FUND_FLOW_FILTER_ENABLED；
      - 标记（画不画）：美感 = 全局 TREND_MARK_ENABLED、资金流 = 有数据就画。
    即关掉门不等于关掉标记：关掉资金流门后，净流出的票仍在结果里、但行尾会带 ▼/🔴，
    这正是「风险可见」该有的样子（门是策略，标记是告知）。
    """
    from scanner.db.queries import get_cached_klines, get_fund_flow_pct_map

    passed: list[HotCandidate] = []
    rejected: list[HotCandidate] = []

    # 预批量取数：K 线供「美感门 / 美感标记 / 5日累计」三者（2026-10-08 修复 M3：
    # 取数条件与美感开关**解耦** —— accum_5d 也从这里算，若仅在美感门或标记开启时
    # 取数，两开关全关的配置下 accum_5d 恒 None，5日累计列全为 —，且 push_gate 的
    # 过热否决（读 accum_5d）对 A 段整段静默失效）；资金流供资金流门/**标记**
    # （只画不拦时也需要），均 1 次查询。
    klines_map: dict = {}
    flow_pct_map: dict[str, float] = {}
    vr_map: dict[str, float] = {}
    symbols = [str(it.get("symbol") or "") for it in board_items if it.get("symbol")]
    if conn is not None:
        klines_map = get_cached_klines(conn, symbols)
    if conn is not None:
        flow_pct_map = get_fund_flow_pct_map(conn, symbols)
        vr_map = _snapshot_vol_ratio_map(conn, symbols)

    # 「5日累计」需排除今日 bar（与主线「5日累计」列同口径），故取一次今日日期。
    # 与 scan_with_raw 同源（均为 now_beijing 的当日）；放在循环外，避免逐票重复求值。
    today = now_beijing().date().isoformat()

    for idx, it in enumerate(board_items, 1):
        symbol = str(it.get("symbol") or "")
        q = quotes.get(symbol)
        if not q:
            continue
        code = str(q.get("code") or _strip_code(symbol))
        last_close = _num(q.get("last_close"))
        limit_up, limit_down = limit_prices(last_close, code)
        c = HotCandidate(
            symbol=symbol,
            code=code,
            name=str(q.get("name") or it.get("name") or ""),
            exchange=str(q.get("exchange") or it.get("exchange") or ""),
            current=_num(q.get("current"), _num(it.get("current"))),
            percent=_num(q.get("percent"), _num(it.get("percent"))),
            rank_change=int(_num(it.get("rank_change"))),
            rank=int(_num(it.get("rank"), idx)),
            volume=_num(q.get("volume")),
            amount=_num(q.get("amount")),
            market_capital=_num(q.get("market_capital")),
            float_market_capital=_num(q.get("float_market_capital")),
            turnover_rate=_num(q.get("turnover_rate")),
            status=int(_num(q.get("status"), 1)),
            limit_up=limit_up,
            limit_down=limit_down,
            # 量比（2026-10-08 修复 P1）：取自 fund_flow 快照，**必须在打分之前**赋值
            # —— 否则 `score_volume` 走换手率单项回退，`HOT_W_VOLUME` 里量比占的
            # 15 分永不参与排序。batch 行情结构上无此字段（见本模块 docstring
            # 「数据源与补全分工」），故不能从 `q` 读。详见 `_snapshot_vol_ratio_map`。
            volume_ratio=vr_map.get(symbol, 0.0),
        )
        # 资金流出：**门在通用门里**（2026-09-16 由原先此处那段
        # 「ff_pct ≤ 资金流出阈值」独立判定并入，阈值取 FUND_OUTFLOW_NET_PCT
        # 单一来源，2026-12-02 起不再经 hot_watch 的派生别名）；**标记**则一律取数，
        # 不受开关影响。
        # 关掉门（HOT_FUND_FLOW_FILTER_ENABLED=0）后，净流出的票仍在结果里、
        # 但行尾带 ▼ —— 门是策略，标记是告知，两者刻意分开。
        ff_pct = flow_pct_map.get(symbol)
        c.ff_pct = ff_pct

        # 5日累计（2026-09-18）：排除今日 bar（与主线同口径）。**公式单源 `utils.accum_5d`**
        # —— 飙升区 A 段（本函数）与 B 段（offboard_watch）共用，免得同一个列名两处各写一遍。
        # 无 K 线数据时显示 —（fail-open）。
        kl = klines_map.get(symbol)
        _accum = accum_5d(kl, today)
        if _accum is not None:
            c.accum_5d = round(_accum, 2)

        reason = hard_exclude(c, ff_pct if HOT_FUND_FLOW_FILTER_ENABLED else None)
        if reason:
            rejected.append(c)
            continue

        # 美感门 + 美感标记（2026-09-16）：**同一次判定**同时供给门与标记
        # （display_gates.beauty_marks_daily），故不存在「门放行却不标稳」的错位。
        # 门 = 本区自有开关（HOT_BEAUTY_GATE_ENABLED）；标记 = 全局开关
        # TREND_MARK_ENABLED（与 v1 池选/回捞同一语义：全局关掉即整仓不标）。
        blocked, mark, detail = beauty_marks_daily(klines_map.get(symbol) if conn is not None else None)
        if HOT_BEAUTY_GATE_ENABLED and blocked:
            c.reasons = [f"美感门: {detail}"]
            rejected.append(c)
            continue
        c.beauty = mark if TREND_MARK_ENABLED else ""

        c.score = compute_score(c)
        c.reasons = build_reasons(c)
        passed.append(c)

    passed.sort(key=lambda x: (-x.score, -x.rank_change))
    return passed, rejected


# ── 连击跟踪（DB 持久化，替代 rts-xueqiu 的 history.json）─────────────────────


def _next_round(conn) -> int:
    """取并递增全局轮次号（hot_watch_meta 表）。"""
    row = conn.execute("SELECT value FROM hot_watch_meta WHERE key='round_no'").fetchone()
    cur = int(row[0]) if row and str(row[0]).isdigit() else 0
    nxt = cur + 1
    conn.execute(
        "INSERT INTO hot_watch_meta(key, value) VALUES('round_no', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(nxt),),
    )
    return nxt


def update_streaks(conn, hits: Sequence[HotCandidate], round_no: int) -> None:
    """更新连续命中轮数：本轮命中且上轮也命中 → +1；否则重置为 1。

    本轮未命中的存量记录 streak 归零（保留记录供观察），与 rts-xueqiu 同语义。
    清理超过 HOT_STREAK_RESET_DAYS 天未再命中的记录，防表无限增长。
    """
    now = now_beijing().isoformat(timespec="seconds")
    hit_syms = set()

    for c in hits:
        hit_syms.add(c.symbol)
        row = conn.execute("SELECT streak, last_round FROM hot_watch_hits WHERE symbol=?", (c.symbol,)).fetchone()
        prev_streak = int(row[0] or 0) if row else 0
        prev_round = int(row[1] or 0) if row else 0
        # 上一轮也命中 → 连击累加；否则（新面孔 / 中间断过轮）重新从 1 起算
        streak = prev_streak + 1 if prev_round == round_no - 1 else 1
        c.streak = streak
        conn.execute(
            """INSERT INTO hot_watch_hits
               (symbol, name, streak, last_round, last_seen, last_percent, last_price, last_score)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET
                 name=excluded.name, streak=excluded.streak, last_round=excluded.last_round,
                 last_seen=excluded.last_seen, last_percent=excluded.last_percent,
                 last_price=excluded.last_price, last_score=excluded.last_score""",
            (
                c.symbol,
                c.name,
                streak,
                round_no,
                now,
                round(c.percent, 2),
                round(c.current, 2),
                round(c.score, 2),
            ),
        )

    if hit_syms:
        marks = ",".join("?" * len(hit_syms))
        conn.execute(
            f"UPDATE hot_watch_hits SET streak=0 WHERE symbol NOT IN ({marks})",  # noqa: S608
            tuple(hit_syms),
        )
    else:
        conn.execute("UPDATE hot_watch_hits SET streak=0")


def _prune_stale(conn) -> None:
    """清理长期未命中的记录（streak=0 且 last_seen 早于 HOT_STREAK_RESET_DAYS 天前）。

    last_seen 为 ISO 字符串（`YYYY-MM-DDTHH:MM:SS`），取前 10 位即日期，
    直接与截止日期字符串比较（ISO 日期字典序 == 时间序）。
    """
    from datetime import timedelta

    cutoff = (now_beijing() - timedelta(days=HOT_STREAK_RESET_DAYS)).strftime("%Y-%m-%d")
    conn.execute(
        "DELETE FROM hot_watch_hits WHERE streak=0 AND COALESCE(substr(last_seen,1,10),'') <> '' "
        "AND substr(last_seen,1,10) < ?",
        (cutoff,),
    )


# ── 单轮主流程 ──────────────────────────────────────────────────────────────


def run_hot_watch(
    adapter,
    conn,
    board_items: Sequence[dict],
    top_n: int = HOT_DISPLAY_TOP,
) -> list[HotCandidate]:
    """跑一轮本区筛选（含补全/排除/打分/连击落库）。返回待展示的 TOP N 候选。

    依赖注入 `board_items`：复用主循环**已抓取**的飙升榜（`adapter.fetch_biaosheng()`
    与本区同源同排序键），本区不再单独发榜单请求。

    fail-open 边界：
      - 榜单为空 / 补全全失败 → 返回 []（终端本区留空，不告警噪音）；
      - detail 补拉失败 → 量比留 0（表格显示 —），排除与排序不受影响；
      - 连击落库失败 → 本轮仍返回结果（连击退化为 1，不丢主功能）。
    异常由调用方（unified_scanner 交易分支）兜底，本函数不吞编程错误。

    连击边界（2026-10-08 修复 L1b）：榜单为空（熔断）与预筛全灭的轮**同样推进轮次并
    清零连击**（`_safe_persist(conn, [])`），与下方「全员被排除」分支同语义 —— 否则
    数据缺口两端的命中会被误读为连续命中，push_gate 兜底通道（streak ≥ 3）证据失真。

    ⚠ 2026-10-16 补齐同一不变式：**行情补全失败的三条分支**（无补全能力 / 批量抛异常 /
    全批返回空）此前直接 `return []` 而不落库 ⇒ 缺口两侧的命中仍被算成连续（同一类证据
    失真，只是路径不同）。现三条分支与上述分支一致，先 `_safe_persist(conn, [])` 再返回。

    样本域口径声明（L8）：本区**不**排除今日已推荐票（`today_syms`）—— 与 B 段 /
    回捞区 / 榜内异动段的互斥口径不同，这是**有意的**：A 段与 v1 池选是「同一批榜上
    票的两个观察视角」（v1 看策略形态、A 段看热度跃升），同票同屏属预期而非重复。
    若要改为互斥，须在调用方传 exclude 集并重新评估同屏信息量。
    """
    if not board_items:
        # 空榜（熔断）轮也推进轮次并清零连击（2026-10-08 修复 L1b，理由见 docstring）。
        _safe_persist(conn, [])
        return []

    prelim = prefilter_board(board_items)
    targets = prelim[:HOT_ENRICH_LIMIT]
    if not targets:
        # 预筛全灭（全 ST / 全非创业板 / 全未上涨）= 本区无人命中，同语义打断连击链。
        _safe_persist(conn, [])
        return []

    symbols = [str(t.get("symbol") or "") for t in targets if t.get("symbol")]

    # 预收集资金流数据（2026-09-14）：hot_watch 候选不在 orchestrator all_candidates 中，
    # 需要显式调用 collect_market_extra 确保资金流数据落库，供 build_candidates 过滤使用。
    if HOT_FUND_FLOW_FILTER_ENABLED and conn is not None:
        try:
            from scanner.market_extra import collect_market_extra

            collect_market_extra(conn, symbols, include_zt=False, include_flow=True)
        except EXTERNAL_FAILURES as e:
            logger.warning("hot_watch 资金流预收集失败（过滤跳过）: %s", e)

    fetch_batch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch_batch is None:
        # 无本区补全能力（THS 等）也是一轮跑过本区的扫描：同样推进轮次并清零连击，
        # 与上方「空榜 / 预筛全灭」同语义（否则缺口两侧的命中会被误读为连续命中）。
        _safe_persist(conn, [])
        return []
    try:
        quotes = fetch_batch(symbols)
    except EXTERNAL_FAILURES as e:
        logger.warning("hot_watch 批量补全失败，本区留空: %s", e)
        _safe_persist(conn, [])
        return []
    if not quotes:
        # 补全全失败（`api.fetch_hot_quotes_batch` 全批失败返回 {}）同样是数据缺口轮。
        # 2026-10-16 修复 L1b 补齐：这三条分支此前漏了 `_safe_persist(conn, [])`，
        # 于是缺口前后的命中被判成连续命中（`prev_round == round_no - 1`），streak
        # 虚高 —— push_gate 兜底通道（streak ≥ 3）与 ★ 高亮的证据因此失真。
        _safe_persist(conn, [])
        return []

    passed, _rejected = build_candidates(targets, quotes, conn)
    if not passed:
        # 仍推进轮次并清零连击：否则「全员被排除」的一轮不会打断上一轮的连击链，
        # 停牌/急跌导致的空榜会被误读为「持续重点」。
        _safe_persist(conn, [])
        return []

    # 仅对最终前 N 名补拉 detail：**拿真实涨跌停价**（+ 量比展示精度）：1 请求/票。
    #
    # ⚠ 2026-10-08 修复 P1 后本块的职责**收窄**：排序所用的量比已在
    #   `build_candidates` 里从 fund_flow 快照取好并算入分数，**不再依赖本块**。
    #   下面这行 `c.volume_ratio = ...` 只影响**展示**（且只覆盖前 N 名），
    #   发生在 `passed.sort(...)` 之后 ⇒ 对名次无影响。保留它是因为 detail 的
    #   量比是雪球原值，比快照更贴近实时；混用两种来源的差异见
    #   `_snapshot_vol_ratio_map` docstring 的「与 detail 补拉的关系」一节。
    if HOT_DETAIL_TOP > 0:
        fetch_detail = getattr(adapter, "fetch_hot_quote_detail", None)
        for c in passed[:HOT_DETAIL_TOP]:
            if fetch_detail is None:
                break
            try:
                detail = fetch_detail(c.symbol)
            except EXTERNAL_FAILURES as e:
                logger.warning("hot_watch detail 补全失败 %s: %s", c.symbol, e)
                continue
            if not detail:
                continue
            c.volume_ratio = _num(detail.get("volume_ratio")) or c.volume_ratio
            # 真实涨跌停价可用时覆盖推算值（仅用于展示口径校准，不回过头重判）
            real_up = _num(detail.get("limit_up"))
            real_down = _num(detail.get("limit_down"))
            if real_up > 0:
                c.limit_up = real_up
            if real_down > 0:
                c.limit_down = real_down

    top = passed[:top_n]
    # 板块列（2026-09-22）：只对最终展示行取值。A 段传 fetch=False —— 榜内票已被主线
    # 的 compute_driving_concepts 拉进 concept_cache（其覆盖面是「主线候选 ∪ 榜内票」），
    # 本区不该再为它发 F10；缓存降级时回退名称关键词，见 config_hot_watch.OFFBOARD_BOARD_FETCH。
    # 失败只让本列留空：板块拿不到不该把整段产出清空（与 B 段 _attach_boards 同边界）。
    try:
        attach_display_boards(conn, top, fetch=False)
    except EXTERNAL_FAILURES as e:
        logger.warning("A段板块列填充失败（本列留空）: %s", e)
    # 连击以「全部通过者」为基数统计（非仅 TOP N）——否则跌出前 N 但仍在结果中的票
    # 会被误判为「本轮未命中」而清零。update_streaks 会写回 passed 的 streak。
    _safe_persist(conn, passed)
    return top


def _safe_persist(conn, all_hits: Sequence[HotCandidate]) -> None:
    """连击落库（失败只告警，不影响本轮结果返回）。

    update_streaks 直接写回 all_hits 各元素的 streak 字段，故调用方随后读
    top（all_hits 前缀切片）即可拿到正确的连击数，无需二次映射。

    2026-10-08 修复 L1a：失败路径显式 `rollback`。`_next_round` 先自增轮号（未
    commit），若 `update_streaks` 中途抛异常而不回滚，未提交的轮号自增会留在事务里
    并最终被后续无关 commit 带入 —— 轮号已进、连击未写 ⇒ 下一轮
    `prev_round == round_no - 1` 不成立，**全部存量连击归 1**（push_gate 兜底通道
    的 streak ≥ 3 证据链随之断裂）。回滚后轮号恢复原值，下一轮重算，语义自洽。
    """
    if conn is None:
        return
    try:
        round_no = _next_round(conn)
        update_streaks(conn, all_hits, round_no)
        _prune_stale(conn)
        conn.commit()
    except EXTERNAL_FAILURES as e:
        logger.warning("hot_watch 连击落库失败（本轮结果不受影响）: %s", e)
        with contextlib.suppress(*EXTERNAL_FAILURES):
            conn.rollback()


# ── 独立运行 CLI（python -m scanner.hot_watch）───────────────────────────────
# 主循环里本区随扫描自动跑；此入口用于**离线自检与临时查看**：
#   - --offline-demo 不联网，用内置样本跑通「预筛→补全→排除→打分→排序→渲染」全链路
#   - 在线模式读真实榜单，但**连击落库走内存库**（不污染生产 scanner.db）
# 渲染复用 display.render_hot_watch_standalone（惰性导入：常规 import 本模块不拉起
# 重量级 display 依赖链）。


def _demo_case(
    symbol, code, name, exch, current, percent, last_close, cap, tr=8.0, vol=1e7, amount=1e8, status=1, rc=500, rank=1
):
    """构造一对（榜单条目, 补全行情）—— 覆盖各硬排除分支的离线自检样本。"""
    board = {
        "symbol": symbol,
        "name": name,
        "percent": percent,
        "current": current,
        "rank_change": rc,
        "rank": rank,
        "exchange": exch,
    }
    quote = {
        "symbol": symbol,
        "code": code,
        "name": name,
        "exchange": exch,
        "status": status,
        "current": current,
        "percent": percent,
        "chg": round(current - last_close, 3),
        "volume": vol,
        "amount": amount,
        "turnover_rate": tr,
        "market_capital": cap,
        "float_market_capital": cap * 0.9,
        "last_close": last_close,
        "high": current * 1.01,
        "low": current * 0.99,
    }
    return board, quote


# 期望结果标注在 expect 列：pass=应通过 / 其余为应命中的排除原因关键词
_DEMO_CASES = [
    # —— 应通过 ——
    (
        "pass",
        _demo_case(
            "SZ300862",
            "300862",
            "蓝盾光电",
            "SZ",
            50.10,
            5.76,
            47.37,
            9.249e9,
            tr=18.18,
            vol=2.7532e7,
            amount=1.3569e9,
            rc=1257,
        ),
    ),
    # —— 应被排除 ——
    (
        "非创业板",
        _demo_case(
            "SZ002443",
            "002443",
            "金洲管道",
            "SZ",
            11.81,
            5.73,
            11.17,
            6.1e9,
            tr=8.6,
            vol=4.491e7,
            amount=5.15e8,
            rc=493,
        ),
    ),
    (
        "非创业板",
        _demo_case(
            "SH605006", "605006", "山东玻纤", "SH", 18.40, 6.24, 17.32, 8.9e9, tr=7.8, vol=2.9e7, amount=5.3e8, rc=6445
        ),
    ),
    ("ST", _demo_case("SZ002514", "002514", "*ST宝馨", "SZ", 2.65, 9.96, 2.41, 2.4e9, rc=4463)),
    ("非创业板", _demo_case("SH688260", "688260", "昀冢科技", "SH", 106.58, 15.1, 92.60, 1.3e10, rc=3713)),
    ("非创业板", _demo_case("01810", "01810", "小米集团-W", "HK", 26.44, 2.01, 25.92, 6.6e11, rc=6656)),
    ("非创业板", _demo_case("SZ159516", "159516", "半导体ETF", "SZ", 0.652, 2.10, 0.639, 1.1e10, rc=4050)),
    (
        "非创业板",
        _demo_case(
            "SH600000", "600000", "浦发银行", "SH", 9.80, 0.50, 9.75, 2.9e11, status=0, vol=0, amount=0, tr=0.0, rc=900
        ),
    ),
    ("非创业板", _demo_case("SH601899", "601899", "紫金矿业", "SH", 32.23, -5.51, 34.11, 8.5e11, rc=11001)),
    ("涨幅过高", _demo_case("SZ301176", "301176", "逸豪新材", "SZ", 61.06, 7.50, 56.80, 1.03e10, rc=4432)),
    ("非创业板", _demo_case("SZ002201", "002201", "九鼎新材", "SZ", 11.09, 10.02, 10.08, 5.8e9, rc=4705)),
    ("非创业板", _demo_case("SH600519", "600519", "贵州茅台", "SH", 1277.01, 0.50, 1270.65, 1.6e12, rc=5979)),
    # —— 创业板样本，覆盖其他排除分支 ——
    ("非正常交易状态", _demo_case("SZ300999", "300999", "停牌测试", "SZ", 20.0, 3.0, 19.0, 5e9, status=0, rc=500)),
    ("非上涨", _demo_case("SZ300888", "300888", "下跌测试", "SZ", 18.0, -2.0, 19.0, 5e9, rc=500)),
    # 通用门的两条基础分支（2026-09-16 补样本）：此前 _DEMO_CASES 从未覆盖它们，
    # 而它们现在由 display_gates.common_hard_gate 统一施加 —— 补上才算真覆盖。
    ("无有效报价", _demo_case("SZ300777", "300777", "无报价测试", "SZ", 0.0, 1.0, 15.0, 5e9, rc=500)),
    ("无成交量", _demo_case("SZ300666", "300666", "无成交测试", "SZ", 15.0, 2.0, 14.7, 5e9, vol=0, rc=500)),
    # 现价须 < MAX_STOCK_PRICE(200)：2026-09-16 通用门把价格门排在市值门之前，
    # 若样本同时超价又超市值，报的是「价格过高」而非本行的「市值过大」，
    # 这条样本就覆盖不到市值分支了（下方 covers_every_exclusion_branch 会红）。
    ("市值过大", _demo_case("SZ300750", "300750", "宁德时代", "SZ", 180.0, 3.0, 175.0, 5e11, rc=500)),
    # 价格门（2026-09-16 新增到本区，此前本区无价格上限）：>200 元 → 剔除
    ("价格过高", _demo_case("SZ301589", "301589", "诺泰生物", "SZ", 210.0, 3.0, 205.0, 1.5e10, rc=500)),
]


def run_offline_demo(top_n: int, emit_json: bool) -> int:
    """离线自检：不联网，用内置样本跑通全链路并逐条核对期望结果。"""
    board = [b for _, (b, _q) in _DEMO_CASES]
    quotes = {q["symbol"]: q for _, (_b, q) in _DEMO_CASES}

    # 注意：**故意不先过 prefilter_board** —— 预筛会提前丢掉 ST/非沪深/非上涨三类，
    # 那些样本就走不到 hard_exclude，排除分支无法被逐条验证（会显示"缺失"）。
    # 真实链路里预筛只是省请求量，最终判定仍以 hard_exclude 为准，故自检对全量
    # 样本直接跑 build_candidates；下面另打印预筛存活数作为对照。
    pre_n = len(prefilter_board(board))
    passed, rejected = build_candidates(board, quotes)
    passed_syms = {c.symbol for c in passed}
    rejected_map = {c.symbol: hard_exclude(c) for c in rejected}

    print("【离线自检】不联网，内置样本逐条核对")
    print(f"{'代码':<8}{'名称':<12}{'期望':<16}{'实际':<10}结果")
    print("-" * 60)
    ok = True
    for expect, (b, _q) in _DEMO_CASES:
        sym, name = b["symbol"], b["name"]
        code = _q["code"]
        if expect == "pass":
            actual = "通过" if sym in passed_syms else (rejected_map.get(sym) or "缺失")
            good = sym in passed_syms
        else:
            actual = rejected_map.get(sym) or ("通过" if sym in passed_syms else "缺失")
            good = sym not in passed_syms and expect in (actual or "")
        ok = ok and good
        print(f"{code:<8}{name:<12}{expect:<16}{actual:<10}{'OK' if good else 'FAIL'}")

    print("-" * 60)
    print(f"通过 {len(passed)} 只 / 排除 {len(rejected)} 只 / 样本 {len(_DEMO_CASES)} 条")
    print(f"（真实链路中预筛先滤掉一部分 → 仅 {pre_n} 条会进入行情补全，省请求量）")

    if emit_json:
        print(_rows_to_json(passed[:top_n]))
    else:
        from scanner.display import render_hot_watch_standalone

        render_hot_watch_standalone(passed[:top_n])
    return 0 if ok else 1


def _rows_to_json(rows) -> str:
    """紧凑 JSON 输出（便于程序消费/排查）。"""
    import json

    return json.dumps(
        [
            {
                "code": c.code,
                "symbol": c.symbol,
                "name": c.name,
                "current": round(c.current, 3),
                "percent": round(c.percent, 2),
                "rank_change": c.rank_change,
                "volume": round(c.volume),
                "amount": round(c.amount),
                "turnover_rate": round(c.turnover_rate, 2),
                "market_cap_yi": round(c.market_capital / 1e8, 2),
                "score": round(c.score, 2),
                "streak": c.streak,
                "ff_pct": None if c.ff_pct is None else round(c.ff_pct, 2),
                "beauty": c.beauty,
                "reasons": c.reasons,
            }
            for c in rows
        ],
        ensure_ascii=False,
        indent=2,
    )


def _cli_conn():
    """CLI 专用内存库：跑连击逻辑但不落生产 scanner.db。"""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE hot_watch_hits (
            symbol TEXT PRIMARY KEY, name TEXT NOT NULL,
            streak INTEGER NOT NULL DEFAULT 0, last_round INTEGER NOT NULL DEFAULT 0,
            last_seen TEXT, last_percent REAL, last_price REAL, last_score REAL)
    """)
    conn.execute("CREATE TABLE hot_watch_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    return conn


def main(argv: "list[str] | None" = None) -> int:
    import argparse

    # 先声明：下面 argparse 的 default 就要读这些全局名，global 必须先于首次使用。
    # hard_exclude / compute_score 均引用模块级全局名，故 main 内重新赋值即生效，
    # 无需给核心函数加参数（保持既有签名与单测不动）。
    global HOT_MAX_PERCENT, HOT_MAX_MARKET_CAP, HOT_ENRICH_LIMIT

    p = argparse.ArgumentParser(
        prog="python -m scanner.hot_watch",
        description="沪深飙升·极有可能大涨（独立区·独立运行；主循环内已自动执行，此入口用于自检）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--top", type=int, default=HOT_DISPLAY_TOP, help="展示前 N 只")
    p.add_argument("--max-cap", type=float, default=HOT_MAX_MARKET_CAP / 1e8, help="市值上限(亿元)")
    p.add_argument("--max-percent", type=float, default=HOT_MAX_PERCENT, help="涨幅上限(%%)")
    p.add_argument("--enrich", type=int, default=HOT_ENRICH_LIMIT, help="补全候选上限")
    p.add_argument("--json", action="store_true", help="额外输出 JSON")
    p.add_argument("--offline-demo", action="store_true", help="离线自检：内置样本，不联网")
    p.add_argument("--verbose", action="store_true", help="调试日志")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="[%(levelname)s] %(message)s",
    )

    # 覆盖阈值（全局名已在函数开头声明）
    HOT_MAX_PERCENT = args.max_percent
    HOT_MAX_MARKET_CAP = args.max_cap * 1e8
    HOT_ENRICH_LIMIT = args.enrich

    if args.offline_demo:
        return run_offline_demo(args.top, args.json)

    from scanner.data_source import get_adapter

    adapter = get_adapter()
    board = adapter.fetch_biaosheng(100)
    if not board:
        print("  [!] 飙升榜为空（熔断中/网络异常），无法运行")
        return 1
    print(f"  榜单 {len(board)} 条 | 数据源 {adapter.name}")

    rows = run_hot_watch(adapter, _cli_conn(), board, top_n=args.top)
    if not rows:
        print("  本轮无标的通过筛选（可能全被硬排除）")
        return 0

    if args.json:
        print(_rows_to_json(rows))
    else:
        from scanner.display import render_hot_watch_standalone

        render_hot_watch_standalone(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
