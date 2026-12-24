"""榜外异动段 B 段核心层（从 offboard_watch.py 拆出）。

纯数据/门控/K线/标签回填层：不触及实时行情覆盖与 monkeypatch 目标，
供 offboard_watch 门面 re-export。分层单向依赖：本模块不 import 门面。
改动标签回填逻辑须同步 AGENTS.md「标签回填三防呆」。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import timedelta as _td
from typing import Any, Collection, Sequence

from scanner.config import (
    FUND_OUTFLOW_NET_PCT,
    HOT_MAX_MARKET_CAP,
    HOT_MIN_PERCENT,
    MAX_STOCK_PRICE,
    MOMENTUM_LAUNCH_VOL,
    OFFBOARD_DISPLAY_TOP,
    OFFBOARD_DWELL_MAX,
    OFFBOARD_DWELL_MIN,
    OFFBOARD_FLOW_MIN_SUM,
    OFFBOARD_FLOW_WINDOW,
    OFFBOARD_KLINE_DAYS,
    OFFBOARD_KLINE_WORKERS,
    OFFBOARD_MIN_AMOUNT,
    OFFBOARD_MIN_FLOAT_CAP,
    OFFBOARD_T2_TODAY_MAX,
    now_beijing,
)
from scanner.display_gates import code_of, common_hard_gate
from scanner.hot_watch import is_hot_universe
from scanner.market_snapshot import MarketSnapshot
from scanner.market_snapshot import available as market_snapshot_available
from scanner.models import make_kline_bar
from scanner.offboard_flow import load_flow_history, sum_main_net
from scanner.trading_session import is_trading_day
from scanner.trend_beauty import DAILY_BEAUTY_MIN_BARS
from scanner.utils import EXTERNAL_FAILURES, to_float

logger = logging.getLogger(__name__)

_MA_MIN_BARS = DAILY_BEAUTY_MIN_BARS

T1 = "T1"  # 量先动·价未动
T2 = "T2"  # 启动首日
_TIER_RANK = {T2: 0, T1: 1}

_KLINE_TABLE = "offboard_kline_cache"
_LOG_TABLE = "offboard_launch_log"


@dataclass
class OffboardCandidate:
    """B 段一行。字段名与 `hot_watch.HotCandidate` 的**渲染面**对齐 —— 两段同区同一张表，
    两个出口（终端 / 飞书）的取值代码才可能共用一份，不必为 B 段再写一套列宽规则。

    `rank_change` / `streak` 是榜单（A 段）专属量：B 段**结构上**没有，故为 None，
    两出口渲染为 `—`（不是 0 —— 0 会被读成「排名没动」）。
    """

    symbol: str
    code: str
    name: str
    tier: str
    current: float
    percent: float
    accum_5d: float
    volume_ratio: float
    main_pct: float
    volume: float = 0.0
    amount: float = 0.0
    market_capital: float = 0.0  # 总市值（快照 f20）
    float_market_capital: float = 0.0  # 流通市值（快照 f21）
    turnover_rate: float = 0.0  # 换手率（快照 f8，东财口径 %）
    exchange: str = ""
    status: int = 1
    limit_up: float = 0.0
    limit_down: float = 0.0
    # B 段**没有**复合分：排序键是 sort_key 的元组（不引入复合权重）。渲染时该列改显 tier。
    score: float = 0.0
    rank_change: int | None = None
    streak: int | None = None
    ff_pct: float | None = None
    beauty: str = ""
    # 板块（2026-09-22）：与 A 段 `HotCandidate.sector` 同义同源（`concept.attach_display_boards`
    # 在返回前就地填），取值与 v1 池选「板块」列同一条回退链。空 = 取数失败 → 渲染 `—`。
    sector: str = ""
    # N 日主力净额合计（元，2026-11-03）：**None = 不可判定**（历史不足 N 天）。
    # ⚠ 不可判定 ≠ 净流出 —— 门控时按 fail-open 放行（新股不该因「没历史」被砍）。
    flow_sum: float | None = None
    # 上报原值（2026-11-05 量比去偏）：`volume_ratio` 是**去偏后**的决策/展示口径，
    # 这里留一份**上报原值**落库（`offboard_launch_log.vol_ratio_raw`），供事后按
    # 原始尺度重放阈值。0 = 本轮没有原值（未去偏时）。
    volume_ratio_raw: float = 0.0
    reasons: list[str] = field(default_factory=list)

def sort_key(c: OffboardCandidate) -> tuple:
    """B 段排序键：**T2 在前** → 量比降序 → 主力净占比降序。

    层序 2026-09-21 由「T1 在前」**翻转**为「T2 在前」。原序的理由是「T1 = 真正的
    提前」，但 T1 按定义就是「今日涨幅 < 3.5%」（带 `(HOT_MIN_PERCENT,
    OFFBOARD_T1_TODAY_MAX)`）—— 与 T2「启动首日」相比，它是**当日势能最弱的一层**；
    把它置顶等于系统性把最不符合价值函数的那层放第一屏。实测（同一份落库快照）：

      - 09-21 当日：T1 −0.76pp vs T2 +1.28pp（n=8 / 6）；
      - 09-18 次日：T1 +0.29% vs T2 +4.34%。

    两层都**保留**（T1 的「价未动」样本对观察段仍有价值），只是不再占据首位。

    不引入复合权重：项目已证复合排序在无标签时必然过拟合（推荐池 `score` 排序
    AUC 0.469 < 0.5）。段内主键取量比，机制依据是「量比 = 当日每分钟均量 ÷ 近 5 日
    每分钟均量」= **增量资金**的直接代理，且与「量能领先于价格」的假设同向。
    ⚠ 量比在开盘头几分钟虚高一个量级（分母只有几分钟）⇒ **本排序键的正确性依赖
    「量比已去偏」**（`scanner/volume_bias.py`：上报量比 ÷ 全市场量能前置系数 k(m)）
    与 `OFFBOARD_OPENING_SILENCE_MIN` 那道静默窗口，两者是一组，不可只删其一。
    ⚠ k(m) 是**全市场同一个标量** ⇒ 去偏**不改变同一轮内的相对序**（排序键本身
    不受影响），改的是**读数的绝对尺度**（门槛判定 + 展示数字）。

    ⚠ A/B 两段**不混排**（同一张表内分段并列）：A 段的复合分里 `rank_change` 独占
    35/100，榜外票恒缺该项 ⇒ 混排必被永久压到最末。这不是「口径不可比」的抽象说法，
    而是具体的 35/100 结构性缺失。
    """
    return (_TIER_RANK.get(c.tier, 9), -c.volume_ratio, -c.main_pct)

def _flow_gate_reason(c: OffboardCandidate) -> str | None:
    """N 日主力累计净流入门（2026-11-03）：不通过返回理由串。

    ⚠ `flow_sum is None` = 历史不足 N 天（**不可判定**）⇒ fail-open 放行，
    绝不当成「净流出」—— 否则上市越晚的票越容易被砍（隐性偏差）。
    ⚠ 这条与 `OFFBOARD_MAIN_PCT_MIN`（当日主力净占比）**不共线**（r=+0.051）：
    一条看资金的中期方向，一条看今日的瞬时状态 ⇒ 是增量信息，不是重复。
    详见 `scanner/offboard_flow.py` 模块 docstring 与
    `scripts/shadow_feature_backtest.py` 的检验输出。
    """
    if c.flow_sum is not None and c.flow_sum < OFFBOARD_FLOW_MIN_SUM:
        return f"{OFFBOARD_FLOW_WINDOW}日主力累计{c.flow_sum / 1e4:.0f}万<{OFFBOARD_FLOW_MIN_SUM / 1e4:.0f}万"
    return None

def offboard_gate(c: OffboardCandidate, *, retain: bool = False) -> str | None:
    """B 段门槛：通用 8 门（单源）+ 本段专属条件。通过返回 None。

    分两类，**刻意放在一起**是因为两者的性质都是「这一票不该进候选集」，
    分开写会让 K 线补取额度浪费在注定被刷掉的票上：

    1. **通用风险门**（`display_gates.common_hard_gate`）：ST / 样本面 / 状态 /
       报价 / 量 / 价格 / 市值 / 资金流出。市值上限按本区口径显式**收紧**到
       `HOT_MAX_MARKET_CAP`(300 亿，比主线的 500 亿更严)。
    2. **榜外专属门（方向 = 收紧）与取样条件**：
       - 成交额 ≥ `OFFBOARD_MIN_AMOUNT`、流通市值 ≥ `OFFBOARD_MIN_FLOAT_CAP`：
         实测榜外主体是冷门低换手小微盘（换手 p50 1.0%、流通市值 p50 25 亿），
         成交额过低的票少量资金即可操纵分时，**指标本身没有参考价值**；
       - 涨幅带 `HOT_MIN_PERCENT < percent ≤ OFFBOARD_T2_TODAY_MAX`：与 A 段同一
         涨幅带（不追高、不接跌）；
       - 量比 ≥ `MOMENTUM_LAUNCH_VOL`：T1/T2 的**共性**条件，提前施加可避免为
         低量比的票白补 K 线（它同时是启动定义与 T1 的放量门）。

    `retain=True`（2026-10-09 留存机制）：只放宽**活跃度类**两门 —— 量比、成交额。
    适用对象是近 `OFFBOARD_DWELL_MIN` 分钟内严格过过门、本轮只在活跃度上回落的票
    （消阈值横跳）。涨幅带上下限、通用风险门、创业板面**全部照跑** —— 「不追高、
    不接跌」与风险否决不因留存松动。注意涨幅下限（percent > 0）不在此放宽之列：
    `classify_tier` 的 T1 带会再拦一次，且「不接跌」是有意为之。
    """
    reason = common_hard_gate(
        name=c.name,
        code=c.code,
        current=c.current,
        market_cap=c.market_capital,
        volume=c.volume,
        status=c.status,
        ff_pct=c.main_pct,
        max_market_cap=HOT_MAX_MARKET_CAP,
    )
    if reason:
        return reason
    extra = _offboard_extra_reason(
        code=c.code,
        exchange=c.exchange,
        percent=c.percent,
        volume_ratio=c.volume_ratio,
        amount=c.amount,
        float_cap=c.float_market_capital,
        retain=retain,
    )
    return extra if extra else _flow_gate_reason(c)


def _offboard_extra_reason(
    *,
    code: str,
    exchange: str,
    percent: float,
    volume_ratio: float,
    amount: float,
    float_cap: float,
    retain: bool,
) -> str | None:
    if not is_hot_universe(exchange, code):
        return "非创业板个股(非沪深交易所)"
    if percent <= HOT_MIN_PERCENT:
        return "当前非上涨状态"
    if percent > OFFBOARD_T2_TODAY_MAX:
        return f"涨幅过高({percent:.2f}%>{OFFBOARD_T2_TODAY_MAX:.0f}%)"
    if not retain and volume_ratio < MOMENTUM_LAUNCH_VOL:
        return f"量比不足({volume_ratio:.2f}<{MOMENTUM_LAUNCH_VOL})"
    if not retain and amount < OFFBOARD_MIN_AMOUNT:
        return f"成交额不足({amount / 1e4:.0f}万<{OFFBOARD_MIN_AMOUNT / 1e4:.0f}万)"
    if float_cap < OFFBOARD_MIN_FLOAT_CAP:
        return f"流通市值过小({float_cap / 1e8:.1f}亿<{OFFBOARD_MIN_FLOAT_CAP / 1e8:.0f}亿)"
    return None

#: (正则, code, 读数分组号 | None)。顺序敏感：先匹配到的赢。
#: 用正则而不是 `startswith`：部分理由串的**数值在开头**（`10日主力累计-500万<0万`、
#: `5日累计+26.00%不在[0,15)`），纯前缀匹配会漏。
_REASON_RULES: tuple[tuple[str, str, int | None], ...] = (
    # ── 门槛段（offboard_gate / common_hard_gate）──
    (r"^ST/退市风险股", "st", None),
    (r"^非创业板个股", "not_gem", None),
    (r"^非正常交易状态", "bad_status", None),
    (r"^无有效报价", "no_quote", None),
    (r"^无成交量", "no_volume", None),
    (r"^价格过高\(([-+]?\d+(?:\.\d+)?)", "price_too_high", 1),
    (r"^市值过大\(([-+]?\d+(?:\.\d+)?)", "market_cap_too_big", 1),
    (r"^主力净流出\(([-+]?\d+(?:\.\d+)?)", "fund_outflow", 1),
    (r"^当前非上涨状态", "not_rising", None),
    (r"^涨幅过高\(([-+]?\d+(?:\.\d+)?)", "pct_too_high", 1),
    (r"^量比不足\(([-+]?\d+(?:\.\d+)?)", "vol_ratio_low", 1),
    (r"^成交额不足\(([-+]?\d+(?:\.\d+)?)", "amount_low", 1),
    (r"^流通市值过小\(([-+]?\d+(?:\.\d+)?)", "float_cap_low", 1),
    (r"^\d+日主力累计([-+]?\d+(?:\.\d+)?)", "flow_sum_negative", 1),
    # ── 分层段（classify_tier）──
    (r"^无K线数据", "no_kline", None),
    (r"^K线未补取", "kline_quota", None),
    (r"^K线不足6根", "kline_short_accum", None),
    (r"^K线不足20根", "kline_short_ma", None),
    (r"^5日累计([-+]?\d+(?:\.\d+)?)", "accum_5d_out", 1),
    (r"^MA空头排列", "ma_bearish", None),
    (r"^主力净占比([-+]?\d+(?:\.\d+)?)", "main_pct_low", 1),
    (r"^顶背离", "bear_divergence", None),
    # ⚠ 实际串形如「T2在本段不启用(今日5.00%≥3.5)」—— 数值前有「今日」二字，
    # 故捕获组要跳过它（不能假设 `\(` 紧跟数字）。
    (r"^T2在本段不启用\([^()]*?([-+]?\d+(?:\.\d+)?)", "tier_disabled_t2", 1),
    (r"^T1在本段不启用\([^()]*?([-+]?\d+(?:\.\d+)?)", "tier_disabled_t1", 1),
    (r"^今日涨幅([-+]?\d+(?:\.\d+)?)", "pct_band_miss", 1),
)

_REASON_RULES_COMPILED = tuple((re.compile(pat), code, grp) for pat, code, grp in _REASON_RULES)


def _reason_head(pattern: str) -> str:
    body = pattern[1:] if pattern.startswith("^") else pattern
    if not body:
        return ""
    if body[0].isdigit() or body.startswith(r"\d"):
        return "#digit"
    return body[:1]


_REASON_RULES_BY_HEAD: dict[str, tuple] = {}
for _rule in _REASON_RULES_COMPILED:
    _head = _reason_head(_rule[0].pattern)
    _REASON_RULES_BY_HEAD.setdefault(_head, ())
    _REASON_RULES_BY_HEAD[_head] += (_rule,)


def reason_code(reason: str) -> tuple[str, float | None]:
    """拒绝理由串 → `(门 ID, 该门读数)`。`code='unknown'` = 未覆盖的新分支（应补规则）。

    读数取自该门规则里**显式声明的捕获组**（不是「括号里第一个数」—— 部分串的
    数值在开头，如 `10日主力累计-500万<0万`、`5日累计+26.00%不在[0,15)`）。
    解析不出来时 `value=None`（code 仍然正确，聚合不受影响）。
    """
    text = str(reason or "")
    if not text:
        return "unknown", None
    head = "#digit" if text[0].isdigit() else text[0]
    for pat, code, grp in _REASON_RULES_BY_HEAD.get(head, ()):
        m = pat.match(text)
        if m is None:
            continue
        if grp is None:
            return code, None
        try:
            return code, float(m.group(grp))
        except (TypeError, ValueError):  # pragma: no cover - 正则已保证可解析
            return code, None
    return "unknown", None

def _recent_dwell_symbols(conn, today: str) -> set[str]:
    """近 `OFFBOARD_DWELL_MIN` 分钟内**严格**入过 B 段的 symbol 集合。

    依据 `offboard_launch_log.last_hit_time` —— 该列只被 `persist_round`（严格过门
    行）刷新，留存行刻意不写 ⇒ 留存窗口自最后一次严格过门起算、自然到期，不会
    自我续命。表缺失 / 查询失败 → 空集（退化为无留存，与改动前行为一致，fail-open）。
    """
    try:
        cutoff = (now_beijing() - _td(minutes=OFFBOARD_DWELL_MIN)).isoformat(timespec="seconds")
        rows = conn.execute(
            f"SELECT symbol FROM {_LOG_TABLE} WHERE date=? AND last_hit_time>=?",  # noqa: S608 - 常量表名
            (today, cutoff),
        ).fetchall()
        return {str(r[0]) for r in rows}
    except EXTERNAL_FAILURES as e:
        logger.warning("B段留存窗口查询失败（本轮无留存）: %s", e)
        return set()

def _retain_candidates(
    snapshot: dict[str, dict],
    recent: set[str],
    strict_syms: set[str],
    board_codes: set[str],
    skip: set[str],
    names: dict[str, str],
    *,
    conn: sqlite3.Connection | None = None,
) -> list[OffboardCandidate]:
    """近期成员中本轮未严格过门者 → 活跃度门放宽重评（`offboard_gate(retain=True)`）。

    与 `build_candidates` 同款的零成本前置过滤（创业板前缀 / 榜内 / 已推荐）——
    一只票早上以 B 段产出、中午冲进飙升榜，留存机制**不能**把它再捞回来。
    返回按量比降序、截断到 `OFFBOARD_DWELL_MAX`。

    ⚠ 流门（`OFFBOARD_FLOW_WINDOW` 日主力累计）在留存路径**照跑**（2026-11-03）：
    留存只放宽**活跃度类**两门（量比、成交额），其余门照严 —— 中期资金在撤的票
    不该靠留存机制续命。查询失败/历史不足 ⇒ fail-open（与严格门同语义）。
    """
    out: list[OffboardCandidate] = []
    for sym in recent - strict_syms:
        payload = snapshot.get(sym)
        if not payload:
            continue
        code = code_of(sym)
        if not code.startswith(("300", "301")) or code in board_codes or sym in skip:
            continue
        c = _snapshot_row_to_candidate(sym, payload, names)
        if offboard_gate(c, retain=True) is None:
            out.append(c)
    if conn is not None and out:
        sums = _load_flow_sums(conn, [c.symbol for c in out])
        kept: list[OffboardCandidate] = []
        for c in out:
            c.flow_sum = sums.get(c.symbol)
            if _flow_gate_reason(c) is None:
                kept.append(c)
        out = kept
    out.sort(key=lambda x: -x.volume_ratio)
    return out[:OFFBOARD_DWELL_MAX]

# 实时报价 → 快照字段码的映射（`api._HOT_QUOTE_FIELDS` 的键 → `_FUND_FLOW_FIELDS` 的语义）。
# 只映射**两源都有语义且都会展示/参与判定**的字段。两类字段**刻意不覆盖**：
#   · `main_pct`（主力净占比）与 `volume_ratio`（量比）：雪球批量行情不提供
#     （量比只有 `quote.json?extend=detail` 单票接口才有），整行替换会清掉它们。
#     二者由东财资金流行（`_apply_live_fund_flow`，M1 + 2026-10-09 量比扩展）
#     以**同口径**（快照的 vol_ratio/main_pct 本就来自东财 f10/f184）刷成新鲜值。
#   · 上限 `OFFBOARD_LIVE_QUOTE_LIMIT` 保证请求数有界（默认 100 ⇒ 2 请求/轮）。
_LIVE_FIELD_MAP: tuple[tuple[str, str], ...] = (
    # (实时报价键, 快照字段码)
    ("current", "price"),
    ("percent", "percent"),
    ("volume", "volume"),
    ("amount", "amount"),
    ("turnover_rate", "turnover"),
    ("market_capital", "total_cap"),
    ("float_market_capital", "float_cap"),
)

# 🔴 `_LIVE_FIELD_MAP` 里**有符号**的字段（2026-10-14 修复 P1）：负值是合法行情
# （今日跌幅），只有 None / 0 才是脏值。这些字段**不可**套用 `_apply_live_quote`
# 对量纲字段的 `val > 0` 守卫 —— 见该函数 docstring 的实测故障。
# 目前只有 `percent`：其余六项（price/volume/amount/turnover/两个市值）都是量纲，
# 0 即停牌或脏值，沿用原守卫。改动本表须同步复核「有符号 vs 量纲」的归类。
_SIGNED_LIVE_FIELDS: frozenset[str] = frozenset({"percent"})

def _apply_live_quote(payload: dict, quote: dict) -> bool:
    """把**实时**报价就地覆盖进快照 payload，返回是否覆盖成功。

    为什么需要（2026-10-08 修复）
    --------------------------
    本段的行情此前**只**来自 `market_extra_cache` 的当日快照，而该快照的写入侧
    （`market_extra.collect_market_extra`）在全集拉取**超时**时曾只落当轮候选那几十行
    （2026-10-16 起已改为"取到多少落多少"，但超时轮本身仍会有未刷新行），
    其余 5000 行保持旧值；读侧 `get_market_extra_snapshot`
    又**不过 TTL**。两者相乘的后果是：一只票只要没进过当轮候选，它的行就永久冻结在
    上一轮成功拉取的时刻 —— 实测 300890 翔丰华在 13:40 显示的是 **11:29** 的
    29.96/+3.74%，而实时价已是 29.20/+1.11%（同一时刻用户侧读到 29.17）。

    本段的定位是「盘中异动」，门限（`MOMENTUM_LAUNCH_VOL=1.5`、T1/T2 涨幅带）全部按
    **实时**价校准 —— 用冻结快照去判「量先动·价未动」本身自相矛盾。故在**判定之前**
    用 `adapter.fetch_hot_quotes_batch` 补实时价，覆盖判定与展示共用的同一份数据
    （口径自洽：判定即所见，不存在「判定用旧值、展示用新值」的漂移）。

    覆盖是**逐字段**的（见 `_LIVE_FIELD_MAP` 的两类排除项），不是整行替换。

    🔴 「有符号 vs 量纲」不可一刀切（2026-10-14 修复 P1，实测故障）
    ---------------------------------------------------------
    覆盖守卫曾对**所有**字段一律 `val > 0`。该守卫对量纲字段是对的（0 = 停牌/脏值，
    覆盖会把可交易票误杀），但 **`percent` 是有符号的** —— 票一翻绿，实时 percent 就是
    负数，被守卫挡在门外 ⇒ 快照里那个**陈旧的正涨幅永久留下**，而同一行的 price/
    volume/amount/turnover 照常被刷成实时值。后果三重：

      1. **展示的涨幅是假的**：2026-10-14 实测 300758 七彩化学 —— 快照冻结在 09:44:35
         的 +2.85%（12.29/11.95），10:17 实时已是 **11.80/−1.26%**（last_close 11.95），
         终端仍显示 **+2.85%**。用户看到的就是这一行。
      2. **现价与涨幅自相矛盾**：同一行 price 是实时的、percent 是陈旧的，两者对不上
         （11.80 对 +2.85%），比「整体略旧」更伤 —— 它看起来是**算错了**，而不是**旧了**。
      3. **门也在陈旧值上判定**：`offboard_gate` 的 `percent > HOT_MIN_PERCENT(=0)`
         与 `classify_tier` 的 T1/T2 涨幅带都读这列 ⇒ 一只**已经翻绿**的票持续以
         「上涨异动」的身份留在榜外异动段里，直接违反本段「不接跌」的立段前提。

    修法：有符号字段只挡 `None`，量纲字段仍挡 `<= 0`（`_SIGNED_LIVE_FIELDS`）。
    修好后该票会被 `offboard_gate` 正常拒掉 —— 这才是「不接跌」。

    返回 False = 实时行情无该票/无有效字段，调用方保留快照值（fail-open）。
    """
    if not quote:
        return False
    applied = False
    for q_key, snap_key in _LIVE_FIELD_MAP:
        val = to_float(quote.get(q_key), None)
        if val is None:
            continue
        # 有符号字段（今日涨幅）负值合法，只挡 None；量纲字段仍要挡 <= 0（停牌/脏值）。
        # 一刀切 `val > 0` 会让翻绿的票永远刷不进实时涨幅 —— 见 docstring 的实测故障。
        if q_key not in _SIGNED_LIVE_FIELDS and val <= 0:
            continue
        payload[snap_key] = val
        applied = True
    # 名称一并刷新（雪球批量行情带 name）：通用门的 ST 判定依赖名称，
    # 用陈旧名称判 ST 与用陈旧价判涨幅是同一类错误。
    nm = str(quote.get("name") or "").strip()
    if nm:
        payload["name"] = nm
    return applied

def _apply_live_fund_flow(snapshot: dict[str, dict], ff: dict[str, dict]) -> int:
    """把**实时**资金流行（东财全集）的 main_pct / vol_ratio 就地覆盖进快照，返回覆盖行数。

    为什么需要（2026-10-08 修复 M1 + 2026-10-09 扩展量比）
    ----------------------------------------------------
    `main_pct`（主力净占比）是 T1/T2 信号门的输入（≥ `OFFBOARD_MAIN_PCT_MIN`），
    `vol_ratio`（量比）是 `sort_key` 的段内主键 + T1「量先动」门的输入 —— 两者
    雪球批量行情都不提供 ⇒ 此前恒取快照。快照在拉取超时轮只刷新取到的那些行
    （未取到的行冻结在上一轮成功时刻），门在陈旧值上判定、
    排序在陈旧量比上排座次，与实时价补全修复前的涨幅带是同一类错误。

    数据源用项目**既有**的东财全集资金流（`market_extra.fetch_fund_flow_rank`，
    push2delay）：其响应行本就带 f10 量比（`_FUND_FLOW_FIELDS` 的报价快照段，
    快照里的 vol_ratio 正是同一字段）—— 故覆盖是**同口径换新鲜值**，不引入
    第二个量比定义。与主循环 `collect_market_extra` 同源同进程缓存（TTL 300s）⇒
    稳态下本调用是缓存命中、零额外请求；冷缓存时一次全集批量拉取（有界
    `FUND_FLOW_FETCH_TIMEOUT=30s`，fail-soft 返回部分结果），并顺带给主循环预热。

    覆盖范围是**全快照**而非 prefilter 头部：ff 本就是 {6位代码: {...}} 全集
    映射，逐行覆盖只是字典查找 —— 让粗筛头部选择、门判定、`sort_key`、拒绝留痕、
    落库的量比/主占全部同口径新鲜。缺行/缺字段 → 保留快照值（fail-open）；
    量比 ≤0（停牌/脏值）不覆盖 —— 0 不是合法量比，覆盖会把可交易票误杀。
    """
    if not ff:
        return 0
    applied = 0
    for sym, payload in snapshot.items():
        if not payload:
            continue
        row = ff.get(code_of(sym))
        if not row:
            continue
        hit = False
        pct = to_float(row.get("main_pct"), None)
        if pct is not None:
            payload["main_pct"] = pct
            hit = True
        vr = to_float(row.get("vol_ratio"), None)
        if vr is not None and vr > 0:
            payload["vol_ratio"] = vr
            hit = True
        if hit:
            applied += 1
    return applied

def _refresh_with_live_quotes(
    adapter,
    snapshot: dict[str, dict],
    symbols: Sequence[str],
) -> set[str]:
    """对 `symbols` 补实时报价并就地覆盖 `snapshot`，返回成功覆盖的 symbol 集。

    在**过门之前**调用，故 `symbols` 是「有机会过门」的集合而非最终展示的 TOP N ——
    TOP N 是判定的产物（`sort_key` 依赖分层与量比），不可能先知道 TOP N 再拿实时价
    去判定它。故调用方须**先用零成本的快照字段粗筛**出候选头部（见
    `run_offboard_watch`），把请求量压到 1~2 个/轮：雪球 `batch/quote.json` 是
    50 票/批（`api.fetch_hot_quotes_batch` 的 `batch_size`），实测创业板 1411 只
    全量补需~29 请求/轮 —— 相对 60s 刷新周期不可接受，故必须粗筛。

    fail-open：批量行情失败/返回空 → 返回空集，快照原样保留（本段退化为**旧口径**
    而非整段消失）。这是刻意取舍：B 段的门限本按实时价校准，但宁可展示略旧的值，
    也不要因为一次网络抖动让整段留空。
    """
    if not symbols:
        return set()
    fetch_batch = getattr(adapter, "fetch_hot_quotes_batch", None)
    if fetch_batch is None:
        return set()
    try:
        quotes = fetch_batch(list(symbols))
    except EXTERNAL_FAILURES as e:
        logger.warning("B 段实时行情补全失败（沿用快照值）: %s", e)
        return set()
    if not quotes:
        return set()
    ok: set[str] = set()
    for sym, q in quotes.items():
        payload = snapshot.get(sym)
        if payload and _apply_live_quote(payload, q):
            ok.add(sym)
    return ok

def _snapshot_row_to_candidate(symbol: str, payload: dict, names: dict[str, str]) -> OffboardCandidate:
    """资金流快照的一行 → `OffboardCandidate`（**未过门**）。

    字段名映射（东财字段码见 `market_extra._FUND_FLOW_FIELDS`，ulist 与 clist 同码表）：
    price→现价、percent→今日涨幅、amount→成交额、float_cap→流通市值、
    total_cap→总市值、turnover→换手率、vol_ratio→量比、main_pct→主力净占比。

    ⚠ `payload` 可能已被 `_apply_live_quote` 就地覆盖为实时值（见其docstring）——
    本函数对「快照值」与「实时值」无感，同一套字段码解析，故覆盖对它是透明的。
    """
    code = code_of(symbol)
    main_pct = to_float(payload.get("main_pct"), None)
    return OffboardCandidate(
        symbol=symbol,
        code=code,
        name=str(payload.get("name") or names.get(symbol) or code),
        tier="",  # 由 classify_tier 决定
        current=to_float(payload.get("price"), 0.0) or 0.0,
        percent=to_float(payload.get("percent"), 0.0) or 0.0,
        accum_5d=0.0,  # 由 K 线算
        volume_ratio=to_float(payload.get("vol_ratio"), 0.0) or 0.0,
        # 上报原值：量比去偏时由 `volume_bias.apply_bias` 写进快照（vol_ratio_raw），
        # 未去偏时为 0 ⇒ 落库时写 NULL（旧行同义）。
        volume_ratio_raw=to_float(payload.get("vol_ratio_raw"), 0.0) or 0.0,
        main_pct=main_pct or 0.0,
        volume=to_float(payload.get("volume"), 0.0) or 0.0,
        amount=to_float(payload.get("amount"), 0.0) or 0.0,
        market_capital=to_float(payload.get("total_cap"), 0.0) or 0.0,
        float_market_capital=to_float(payload.get("float_cap"), 0.0) or 0.0,
        turnover_rate=to_float(payload.get("turnover"), 0.0) or 0.0,
        exchange=symbol[:2],
        ff_pct=main_pct,
    )

def _build_candidates_vectorized(
    snapshot: dict[str, dict],
    board_codes: set[str],
    skip: set[str],
    names: dict[str, str],
) -> tuple[list[OffboardCandidate], list[tuple[str, str]]]:
    import numpy as np

    ms = MarketSnapshot.from_payloads(snapshot, names)
    n = ms.n
    if n == 0:
        return [], []
    filtered = ms.active_prefix_mask.copy()
    if board_codes:
        board_mask = np.fromiter((code in board_codes for code in ms.codes), dtype=bool, count=n)
        filtered &= ~board_mask
    if skip:
        skip_mask = np.fromiter((sym in skip for sym in ms.symbols), dtype=bool, count=n)
        filtered &= ~skip_mask
    reasons = np.full(n, None, dtype=object)
    active = filtered.copy()

    def assign_scalar(mask: Any, text: str) -> None:
        m = active & mask
        if m.any():
            reasons[m] = text
            active[m] = False

    def assign_fmt(mask: Any, fn: Any) -> None:
        m = active & mask
        if not m.any():
            return
        for idx in np.flatnonzero(m):
            reasons[idx] = fn(int(idx))
        active[m] = False

    assign_scalar(ms.st_mask, "ST/退市风险股")
    assign_scalar(~ms.gem_mask, "非创业板个股")
    assign_scalar(ms.price <= 0, "无有效报价")
    assign_scalar(ms.volume <= 0, "无成交量(停牌或未成交)")
    assign_fmt(ms.price > MAX_STOCK_PRICE, lambda i: f"价格过高({float(ms.price[i]):.2f}>{MAX_STOCK_PRICE:.0f})")
    assign_fmt(
        (ms.total_cap > 0) & (ms.total_cap > HOT_MAX_MARKET_CAP),
        lambda i: f"市值过大({float(ms.total_cap[i]) / 1e8:.0f}亿>{HOT_MAX_MARKET_CAP / 1e8:.0f}亿)",
    )
    mp_ok = np.isfinite(ms.main_pct)
    assign_fmt(mp_ok & (ms.main_pct <= FUND_OUTFLOW_NET_PCT), lambda i: f"主力净流出({float(ms.main_pct[i]):.1f}%)")
    hot_mask = np.fromiter(
        (is_hot_universe(sym[:2], code) for sym, code in zip(ms.symbols, ms.codes, strict=True)),
        dtype=bool,
        count=n,
    )
    assign_scalar(~hot_mask, "非创业板个股(非沪深交易所)")
    assign_scalar(ms.percent <= HOT_MIN_PERCENT, "当前非上涨状态")
    assign_fmt(
        ms.percent > OFFBOARD_T2_TODAY_MAX,
        lambda i: f"涨幅过高({float(ms.percent[i]):.2f}%>{OFFBOARD_T2_TODAY_MAX:.0f}%)",
    )
    assign_fmt(
        ms.vol_ratio < MOMENTUM_LAUNCH_VOL,
        lambda i: f"量比不足({float(ms.vol_ratio[i]):.2f}<{MOMENTUM_LAUNCH_VOL})",
    )
    assign_fmt(
        ms.amount < OFFBOARD_MIN_AMOUNT,
        lambda i: f"成交额不足({float(ms.amount[i]) / 1e4:.0f}万<{OFFBOARD_MIN_AMOUNT / 1e4:.0f}万)",
    )
    assign_fmt(
        ms.float_cap < OFFBOARD_MIN_FLOAT_CAP,
        lambda i: f"流通市值过小({float(ms.float_cap[i]) / 1e8:.1f}亿<{OFFBOARD_MIN_FLOAT_CAP / 1e8:.0f}亿)",
    )
    out: list[OffboardCandidate] = []
    rejects: list[tuple[str, str]] = []
    for i in np.flatnonzero(filtered):
        sym = ms.symbols[int(i)]
        reason = reasons[int(i)]
        if reason is not None:
            rejects.append((sym, str(reason)))
            continue
        out.append(_snapshot_row_to_candidate(sym, snapshot[sym], names))
    return out, rejects


def build_candidates(
    snapshot: dict[str, dict],
    board_items: Sequence[dict],
    names: dict[str, str],
    exclude_symbols: set[str] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[list[OffboardCandidate], list[tuple[str, str]]]:
    """资金流快照 → **榜外创业板**、已过 `offboard_gate` 的候选（按量比降序）。

    返回 (候选, 排除明细 [(symbol, 原因)])。明细只用于日志/自检，不落库。

    「榜外」= 不在本轮飙升榜里（`board_items` 的 6 位代码集合）。`exclude_symbols`
    另排今日已推荐票 —— 与 v1 回捞区同款先例，避免同一只票在主表和 B 段同屏两现。
    候选按量比降序：决定 K 线补取额度（`OFFBOARD_KLINE_FETCH_LIMIT`）优先给谁。

    `conn`（2026-11-03）：给了就启用 **N 日主力累计净流入门**（中期资金方向）。
    ⚠ **两阶段判定**（性能）：流门放最后 —— 先跑完其它门得到幸存者，**只对幸存者**
    批量查历史资金流（全市场 1400+ 只查一次要 1.4s，幸存者通常几十只 ⇒ ~30ms）。
    ⚠ **不可判定 ≠ 净流出**：历史不足 N 天 ⇒ `flow_sum is None` ⇒ fail-open 放行
    （否则上市越晚的票越容易被砍）。查询失败（sqlite3.Error）也一律 fail-open。
    """
    board_codes = {code_of(str(it.get("symbol") or "")) for it in board_items if it.get("symbol")}
    skip = exclude_symbols or set()
    out: list[OffboardCandidate] = []
    rejects: list[tuple[str, str]] = []
    sums: dict[str, float] = {}

    if market_snapshot_available():
        out, rejects = _build_candidates_vectorized(snapshot, board_codes, skip, names)
    else:  # pragma: no cover - 极简环境无 numpy：标量路径
        for symbol, payload in snapshot.items():
            if not payload:
                continue
            code = code_of(symbol)
            if not code.startswith(("300", "301")):
                continue
            if code in board_codes or symbol in skip:
                continue
            name = str(payload.get("name") or names.get(symbol) or code)
            reason = common_hard_gate(
                name=name,
                code=code,
                current=to_float(payload.get("price"), 0.0) or 0.0,
                market_cap=to_float(payload.get("total_cap"), 0.0) or 0.0,
                volume=to_float(payload.get("volume"), 0.0) or 0.0,
                ff_pct=to_float(payload.get("main_pct"), None),
                max_market_cap=HOT_MAX_MARKET_CAP,
            )
            if not reason:
                reason = _offboard_extra_reason(
                    code=code,
                    exchange=symbol[:2],
                    percent=to_float(payload.get("percent"), 0.0) or 0.0,
                    volume_ratio=to_float(payload.get("vol_ratio"), 0.0) or 0.0,
                    amount=to_float(payload.get("amount"), 0.0) or 0.0,
                    float_cap=to_float(payload.get("float_cap"), 0.0) or 0.0,
                    retain=False,
                )
            if reason:
                rejects.append((symbol, reason))
                continue
            out.append(_snapshot_row_to_candidate(symbol, payload, names))

    # ── 第二阶段：N 日主力累计净流入门（2026-11-03）──
    # 放最后是**性能**考虑：全市场 1400+ 只查一次要 1.4s，而幸存者通常几十只。
    # ⚠ 这里跑的是 `_flow_gate_reason` 而不是 `offboard_gate` —— 其它门已全部跑过，
    #   不必再跑一遍（且 `offboard_gate` 内部含流门，会重复判定）。
    if conn is not None and out:
        sums = _load_flow_sums(conn, [c.symbol for c in out])
        kept: list[OffboardCandidate] = []
        for c in out:
            c.flow_sum = sums.get(c.symbol)
            reason = _flow_gate_reason(c)
            if reason:
                rejects.append((c.symbol, reason))
                continue
            kept.append(c)
        out = kept

    out.sort(key=lambda x: -x.volume_ratio)
    return out, rejects

def _load_flow_sums(conn: sqlite3.Connection, symbols: list[str]) -> dict[str, float]:
    """N 日主力净额合计 {symbol: 元}；历史不足 N 天 / 查询失败的**不在结果里**
    （调用方按「不可判定 ⇒ fail-open 放行」处理）。

    ⚠ fail-open 是**刻意的**：把「查不到」当成「净流出」会砍掉新股与数据缺失的票，
    形成「上市越晚越容易被砍」的隐性偏差（与该门想抓的「资金在撤」不是一回事）。
    """
    try:
        history = load_flow_history(conn, symbols, window=OFFBOARD_FLOW_WINDOW)
    except sqlite3.Error as e:
        logger.warning("B段资金流历史查询失败（放行本轮）: %s", e)
        return {}
    out: dict[str, float] = {}
    for sym, hist in history.items():
        total = sum_main_net(hist, window=OFFBOARD_FLOW_WINDOW)
        if total is not None:
            out[sym] = total
    return out





def _clean_bars(raw) -> list:
    """原始日线 → 通过 `make_kline_bar` 契约的 bar 列表（脏 bar 直接丢弃）。

    与 `db/queries.get_cached_klines` 同一契约：close<=0 / date 非法 / 缺字段的 bar
    不进池。K 线池服务的是「5 日累计 + MA + 顶背离」三个对**序列连续性**敏感的判定，
    放脏 bar 进去比缺数据更糟。
    """
    if not raw:
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        bar = make_kline_bar(item)
        if bar is not None:
            out.append(bar)
    return out

_CLEANED_KLINES_CACHE: OrderedDict[tuple[str, str, str], list] = OrderedDict()
_CLEANED_KLINES_CACHE_MAX = 512


def _read_cached_klines(conn, symbols: list[str], fetch_date: str) -> dict[str, list]:
    """读当日已缓存的榜外日线 → {symbol: [bar, ...]}（缺失者不出现在结果里）。"""
    if conn is None or not symbols:
        return {}
    out: dict[str, list] = {}
    for i in range(0, len(symbols), 400):
        chunk = symbols[i : i + 400]
        placeholders = ",".join("?" * len(chunk))
        try:
            rows = conn.execute(
                f"SELECT symbol, payload_json FROM {_KLINE_TABLE} "  # noqa: S608 - 常量表名 + 占位符
                f"WHERE fetch_date = ? AND symbol IN ({placeholders})",
                (fetch_date, *chunk),
            ).fetchall()
        except EXTERNAL_FAILURES as e:
            logger.warning("榜外K线池读取失败（按无数据继续）: %s", e)
            continue
        for sym, payload in rows:
            if not isinstance(payload, str):
                continue
            key = (sym, fetch_date, payload)
            cached = _CLEANED_KLINES_CACHE.get(key)
            if cached is None:
                try:
                    bars = json.loads(payload)
                except (json.JSONDecodeError, TypeError):
                    cleaned: list = []
                else:
                    cleaned = _clean_bars(bars)
                _CLEANED_KLINES_CACHE[key] = cleaned
                while len(_CLEANED_KLINES_CACHE) > _CLEANED_KLINES_CACHE_MAX:
                    _CLEANED_KLINES_CACHE.popitem(last=False)
            else:
                _CLEANED_KLINES_CACHE.move_to_end(key)
                cleaned = cached
            if cleaned:
                out[sym] = [dict(bar) for bar in cleaned]
    return out

def _fetch_klines_batch(adapter, symbols: list[str]) -> dict[str, list]:
    """并发补取榜外日线。单票失败只丢该票（fail-soft），**不抛**。

    只捕获 `EXTERNAL_FAILURES`：编程错误照旧冒泡（本仓的失败纪律）。
    """
    out: dict[str, list] = {}
    if adapter is None or not symbols:
        return out
    pool = ThreadPoolExecutor(max_workers=max(1, min(OFFBOARD_KLINE_WORKERS, len(symbols))))
    try:
        futs = {pool.submit(adapter.fetch_kline, s, OFFBOARD_KLINE_DAYS): s for s in symbols}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                bars = fut.result()
            except EXTERNAL_FAILURES as e:
                logger.warning("榜外K线补取失败 %s: %s", sym, e)
                continue
            cleaned = _clean_bars(bars)
            if cleaned:
                out[sym] = cleaned
    finally:
        # 显式 shutdown(wait=False)：不等在跑的 ≤8 个请求排空，避免相邻两轮重叠。
        pool.shutdown(wait=False, cancel_futures=True)
    return out

def _save_klines(conn, data: dict[str, list], fetch_date: str) -> None:
    if conn is None or not data:
        return
    now = now_beijing().isoformat(timespec="seconds")
    try:
        conn.executemany(
            f"INSERT OR REPLACE INTO {_KLINE_TABLE} "  # noqa: S608 - 常量表名
            f"(symbol, fetch_date, payload_json, updated) VALUES (?, ?, ?, ?)",
            [(s, fetch_date, json.dumps(bars, ensure_ascii=False), now) for s, bars in data.items()],
        )
        conn.commit()
    except EXTERNAL_FAILURES as e:
        logger.warning("榜外K线池写入失败（本轮结果不受影响）: %s", e)

def load_offboard_klines(
    conn,
    adapter,
    symbols: list[str],
    fetch_date: str | None = None,
    *,
    fetch_symbols: Collection[str] | None = None,
) -> dict[str, list]:
    """榜外 K 线池：当日缓存优先，缺失者并发补取后落库 → {symbol: [bar, ...]}。

    `fetch_symbols`（2026-11-03）：**只允许对这批 symbol 发补取请求**，其余仅读当日
    缓存；None = 对全部缺失者补取（回填 / CLI 路径，调用方已自行定量）。
    存在的理由见 `run_offboard_watch` 里「额度只管补取、不管读缓存」那段。

    **为何不复用 `daily_kline`**：那张表的既定语义是「榜单衍生池」（999 只里 982 只在
    `appearances`），塞入榜外票会污染所有基于它的回测基准与归因（portfolio_backtest /
    prevday_perf / 召回率口径）。B 段需要的是「榜外票的日线」，只能另起一张表。

    `fetch_date` 缺省今日：5 日累计（剔除今日）与 MA 只依赖抓取日之前的 bar，
    故盘中抓一次当日复用；跨日自动 miss 重取。
    """
    if not symbols:
        return {}
    day = fetch_date or now_beijing().date().isoformat()
    uniq = list(dict.fromkeys(symbols))
    result = _read_cached_klines(conn, uniq, day)
    # 🔴 额度只管**补取请求**，不管**读缓存**（2026-11-03）：读缓存是一条分块 SELECT，
    # 零网络成本，没有理由跟着请求额度一起截断。此前调用方把额度施加在**入参**上，
    # 额度外的票连「当天已缓存的 K 线」都读不到（实测 2026-10-23：366 只被记为
    # 「无K线数据(榜外池未覆盖)」，其中 126 只当日已缓存）。
    allowed = None if fetch_symbols is None else set(fetch_symbols)
    missing = [s for s in uniq if s not in result and (allowed is None or s in allowed)]
    if missing and adapter is not None:
        fetched = _fetch_klines_batch(adapter, missing)
        if fetched:
            _save_klines(conn, fetched, day)
            result.update(fetched)
    return result

def persist_round(
    conn,
    rows: Sequence[OffboardCandidate],
    display_top: int = OFFBOARD_DISPLAY_TOP,
) -> None:
    """B 段逐日落库（(date, symbol) 唯一）。失败只告警，不影响本轮结果返回。

    🔴 **信号值首次写入即冻结**（2026-09-21 修）：`name / tier / percent / accum_5d /
    vol_ratio / main_pct / amount / float_cap / price` 九列在 ON CONFLICT 时**不更新**，
    只有 `last_hit_time` 与 `updated` 每轮刷新。
    ⚠ `vol_ratio` 的语义 = **落库那刻门/排序/展示实际用的值**（跨历史一致）；2026-11-05
    的量比去偏起它是**去偏值**，同时新增 `vol_ratio_raw` 存上报原值（m024）⇒ 分析侧
    统一读 `coalesce(vol_ratio_raw, vol_ratio)` 即得原值尺度（跨改动可比）。

    `top_hits`（m019）：**前 `display_top` 行**每轮 +1，其余行恒 0 ——
    原是「反复进前十」粉名/🔥 标识（2026-10-14~15 四版沿革）的落库依据；
    **标识已于 2026-10-16 按用户决策整体删除**，本列照常累加（列已发布，id 不得
    改名/删列；与 gate_hits 同款作研究原料保留）。

    `display_top`（2026-11-03）：默认 `OFFBOARD_DISPLAY_TOP`，由 `run_offboard_watch`
    传入**本轮实际的 `top_n`**。此前写死常量 ⇒ `--top 3` / 调用方改 `top_n` 时该列
    与「实际展示了几行」不一致（生产恒等，CLI 与单测不等）。

    ⚠ 2026-10-16 修复（计数口径）：ON CONFLICT 原为 `top_hits=top_hits+1` ——
    **无条件 +1**，把 INSERT 时算出的 `1 if i < display_top else 0` 丢掉。
    而本函数收到的是**全部过门行**（`run_offboard_watch` 只对展示做
    `passed[:top_n]`）⇒ 排在前 N 之外的行首插记 0、此后每轮仍 +1，计数实为
    「过门轮次 − 1」：一只**从未进过展示前 N** 的票也能攒到门槛，正是 m019 被
    否定的「进前十 ≈ 过门」。现改为 `top_hits=top_hits+excluded.top_hits`
    （`excluded.top_hits` 就是本次算出的 0/1）⇒ 前 N 之外的行**恒为 0**。

    `gate_hits`（m020，2026-10-14）：**所有过门行**每轮 +1（不只前 N）—— 曾是
    「今日活跃」在场率标识（today_presence，已退场）的分子，现仅作研究原料。
    ⚠ 严格说它计的是「过门 **且分层通过**」的轮次（本函数收到的是 `passed`）——
    只过 `offboard_gate`、被 `classify_tier` 判掉的行**不累加**（那类行只进
    `offboard_rejections`）。2026-11-03 更正文案：旧注释写「所有过门行」会让人
    拿它当「gate 通过率」的分子，两者差一个分层。
    与 top_hits 同为计数列（ON CONFLICT 累加，跨日因 (date, symbol) 主键自然
    重置）。留存行不入本表 ⇒ 不累。

    同函数顺带记当日扫描轮数账（`offboard_round_log`，m020）：**每调用一次就是
    一轮**，与本轮过门行数无关 —— `rows` 为空也记账（run_offboard_watch 的
    「过门池空」早退分支会以 `[]` 调用本函数，那些轮同样跑过了门，分母不能漏：
    午后过门池变小时漏记会把在场率虚高）。真正不记账的只有**没跑门**的轮
    （开盘静默窗 / 快照空，那些轮在更早的分支就返回了）。UPSERT 单行（date 主
    键），ON CONFLICT 累加。

    旧语义是「当日最后一次写入即收盘值」—— 那对 `market_extra_cache`（收盘价缓存）
    是对的，对**这张表**是错的：一只票上午以 T1 身份被产出、下午涨过 3.5% 变成 T2，
    旧的 `tier` / `percent` 就被改写，事后**无法还原它当初以什么身份被推出**。
    实测 09-21 有 3 只 T1 信号只存活 4 分钟，但库里既看不出它出没过、也看不出只出没
    过 4 分钟 —— 一张「信号观测表」丢失了信号本身，就失去了唯一的存在理由。

    `first_time` 仍只在首次写入时记（「当日何时首次产出」），`last_hit_time` 记录
    「当日最后一次命中」。**为什么不让 `updated` 兼作命中时刻**：`backfill_next_day`
    也写 `updated`，09-18 那 5 行的 `updated` 全被回填写成 09-21 的时刻，与当日行的
    `first_time` 撞在一起 → 命中时间维度事实上丢失。拆出专列后语义唯一。

    这张表是**本类信号上线前的唯一硬前置**：`hot_watch_hits` 以 symbol 为主键、
    只存滚动最新态，回答不了「T1/T2 的次日 hit 率是多少」。
    """
    if conn is None:
        return
    day = now_beijing().date().isoformat()
    now = now_beijing().isoformat(timespec="seconds")
    try:
        if rows:
            conn.executemany(
                f"""INSERT INTO {_LOG_TABLE}
                (date, symbol, name, tier, percent, accum_5d, vol_ratio, vol_ratio_raw, main_pct,
                 amount, float_cap, price, first_time, last_hit_time, top_hits, gate_hits, updated,
                 flow_sum, flow_judged, vol_bias_k)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(date, symbol) DO UPDATE SET
                  last_hit_time=excluded.last_hit_time,
                  top_hits=top_hits+excluded.top_hits,
                  gate_hits=gate_hits+1,
                  updated=excluded.updated,
                  -- 🔴 m026：这三列是**判定读数**（不是信号身份），故**每轮刷新**。
                  -- 若跟着信号列一起冻结 ⇒ 当天已存在的票永远拿不到 flow_sum
                  -- （新列只在首次写入时才有值，而那正是「信号刚被推出」那一刻 ——
                  --   彼时 flow_sum 已算出来，但若当天该票已在库，冻结就把它挡在门外）。
                  -- 与信号列的区别：信号列回答「它以什么身份被推出」（要冻结），
                  -- 这三列回答「本轮判它时用了什么数」（要最新）。
                  flow_sum=excluded.flow_sum,
                  flow_judged=excluded.flow_judged,
                  -- ⚠ `vol_bias_k` 用 COALESCE 而非直接覆盖：`vol_ratio`/`vol_ratio_raw`
                  -- 是**冻结**列（首次写入时的值），而 k 是从这对值算出来的。
                  -- 若本轮候选没带 raw（该票本轮未走去偏覆盖），excluded 里是 NULL ⇒
                  -- 直接覆盖会把迁移回填的历史 k 冲成 NULL，而 raw/ratio 还在
                  -- （实测 45 → 32 行丢 k）。COALESCE(excluded, 旧值) 保住它。
                  -- ⚠ 不能反过来写 COALESCE(旧值, excluded) —— 那样本轮的新 k 永远写不进去。
                  vol_bias_k=COALESCE(excluded.vol_bias_k, vol_bias_k)""",  # noqa: S608 - 常量表名
                [
                    (
                        day,
                        c.symbol,
                        c.name,
                        c.tier,
                        round(c.percent, 3),
                        round(c.accum_5d, 3),
                        round(c.volume_ratio, 3),
                        # 上报原值（2026-11-05 量比去偏）：0 = 本轮未去偏 ⇒ 写 NULL，
                        # 读侧 `coalesce(vol_ratio_raw, vol_ratio)` 恒得原值尺度。
                        round(c.volume_ratio_raw, 3) if c.volume_ratio_raw > 0 else None,
                        round(c.main_pct, 3),
                        c.amount,
                        c.float_market_capital,
                        c.current,
                        now,
                        now,
                        1 if i < display_top else 0,
                        1,
                        now,
                        # N 日主力净额合计（m026）：None = 不可判定（历史不足 / 查询失败）
                        # ⇒ 落 NULL，且 flow_judged=0 明确标记「没判定过」。
                        # ⚠ 不能写 0 —— 0 是「恰好持平」的合法值，与「不可判定」语义相反。
                        c.flow_sum,
                        0 if c.flow_sum is None else 1,
                        # 量比去偏系数 k(m)（m026）：本轮 raw/ratio 即 k。未去偏时 None。
                        round(c.volume_ratio_raw / c.volume_ratio, 4)
                        if c.volume_ratio_raw > 0 and c.volume_ratio > 0
                        else None,
                    )
                    for i, c in enumerate(rows)
                ],
            )
        # 当日扫描轮数账（m020）：每次调用 = 一轮（含 rows 为空的过门池空轮，
        # 见上方 docstring —— 分母完整性）。
        conn.execute(
            "INSERT INTO offboard_round_log(date, rounds, updated) VALUES(?,1,?) "
            "ON CONFLICT(date) DO UPDATE SET rounds=rounds+1, updated=excluded.updated",
            (day, now),
        )
        conn.commit()
    except EXTERNAL_FAILURES as e:
        logger.warning("B段逐日落库失败（本轮结果不受影响）: %s", e)

# 次日 bar 的「间隔合理性」自然日上限：覆盖 A 股最长连续休市（国庆 8 个自然日、
# 春节 9~12 个自然日）。原实现写死 4（只够覆盖周末）—— 见 `_next_bar_is_next_session`。
_MAX_BACKFILL_GAP_DAYS = 12

def _next_bar_is_next_session(d: str, nxt: str) -> bool:
    """`nxt` 是否就是 `d` 之后**紧邻的下一个交易日**（回填防呆 1，2026-11-03 重写）。

    旧实现 = 「`nxt - d` 相差 ≤4 个自然日」。那 4 只够覆盖周末（3 天），而**国庆/春节的
    休市跨度是 8~12 个自然日** ⇒ 节前最后一个交易日的信号会被整批判为「次日 bar 太远」
    而**永久丢失标签**（不是延后，是永不回填：`next_day_pct IS NULL` 的查询每轮都会
    重新判一次，判据本身不会变）。实测 `scanner.db`：`2026-09-30` 那 45 行
    `next_day_pct` 至今 **0/45**，而 09-30 与 10-08 两根 bar 在池里都存在
    （`(10-08 − 09-30).days = 8 > 4`）。丢的恰好是「节前一档」这整个 regime，
    不是随机样本。

    新判据 = **区间内不得有已登记的交易日**（区分停牌与休市的唯一可判据）：
      · 跨国庆（09-30 → 10-08，中间 10-01~10-07 全是登记假日）⇒ 放行 ✓
      · 跨周末（周五 → 周一）⇒ 放行 ✓
      · 停牌 3 天（周二 → 下周一，中间 3 个交易日）⇒ 拦下 ✓（验不了「次日」）
      · 停牌 + 假期混合（09-29 → 10-09，中间 09-30/10-08 是交易日）⇒ 拦下 ✓

    ⚠ `holidays.json` 只覆盖到 2026-10-07（人工维护）：**未登记的假日**会让中间某天被
    误当交易日 ⇒ 保守拦下 ⇒ 该行不产出标签。方向是对的（宁缺勿错），代价是那张表需要
    继续维护（见 `scanner/holidays.py` docstring 的双向故障说明）。
    """
    try:
        d0 = _date.fromisoformat(d)
        d1 = _date.fromisoformat(nxt)
    except ValueError:
        return False  # 脏日期字符串：验不了就不产出
    gap = (d1 - d0).days
    if gap <= 0 or gap > _MAX_BACKFILL_GAP_DAYS:
        return False
    cur = d0 + _td(days=1)
    while cur < d1:
        if is_trading_day(cur):
            return False
        cur += _td(days=1)
    return True

def backfill_next_day(conn, adapter, signal_date: str | None = None) -> int:
    """回填 `offboard_launch_log.next_day_pct`（次日收益 %），返回回填行数。

    口径：信号日收盘价 → **次一交易日**收盘价。榜外票不在 `daily_kline`，数据源是本区
    自己的榜外 K 线池（会按需补取，结果留在池里，下一轮直接命中）。

    ⚠ 三个必须的防呆（1、2 源自 `daily_kline` 已踩过的坑，3 是 2026-11-03 新增）：
      1. **不能假设「下一根 bar = 下一交易日」** —— 日线源在停牌/跳空时会缺 bar，
         故要求 `d` 与 `nxt` 之间**没有任何已登记的交易日**（`_next_bar_is_next_session`），
         否则跳过。⚠ 原实现是「相差 ≤4 个自然日」，只够覆盖周末 ⇒ 国庆/春节（8~12 个
         自然日）会把节前那一档信号**永久**判为「太远」（实测 2026-09-30 那 45 行）。
      2. **信号日必须早于今天**（`date < today`）—— 否则每轮都会为当天的信号去找
         「次日 bar」，既永远找不到、又会把当天的 K 线池反复翻一遍。
      3. 🔴 **`nxt` 必须早于今天**（`nxt < today`）—— 否则那根「次日 bar」是**当日盘中
         bar**。见下段。

    🔴 为什么 `nxt` 不能是「今天」（2026-11-03 修，实测口径故障）
    --------------------------------------------------------
    K 线池的末根就是当日盘中 bar（`_exclude_today` docstring 实测 215/215），而本函数
    在**交易时段每轮都跑**（`unified_scanner` 主循环的交易分支；非交易分支不扫）⇒
    放行 `nxt == today` 等于把「次日收益」定义成「信号日收盘 → 次日第一次成功取到
    K 线那一刻（≈09:45）」，而 `next_day_pct IS NULL` 的写入条件让这个值**永久冻结**
    （主链路 `backtest.backfill_outcomes` 是覆盖式重算、能自愈；本链路不能）。

    实测（`scanner.db` 里两根 bar 都已定稿的 703 行 / 23 个信号日，用「严格晚于次日」
    那份 `offboard_kline_cache` 重算真值）：
      · 偏差绝对值 > 2pp：322/703（46%）；符号相反：176/703（25%）；
      · ≤−5% 尾部：现库 5.26% vs 真值 **12.66%**（下行尾部被砍掉一半多）；
      · ≥7% 命中：3.70% vs 5.69%；标准差 3.59 vs 4.95（整体被压缩）；
      · 极端例：`SZ300695 2026-10-29` 现库 **+20.00**（盘中涨停价），收盘→收盘实为 **+5.50**。

    故标签**延后一个交易日**：等次日之后的某次取数（那时 `nxt` 的 bar 已定稿）再回填。
    `--backfill` 也绕不过去 —— 池里 `nxt` 那行在当日第一次取数时就冻成了盘中值，
    收盘后再读仍是它。
    """
    if conn is None:
        return 0
    today = now_beijing().date().isoformat()
    sql = f"SELECT date, symbol FROM {_LOG_TABLE} WHERE next_day_pct IS NULL AND date < ?"  # noqa: S608 - 常量表名
    params: tuple = (today,)
    if signal_date:
        sql += " AND date = ?"
        params = (today, signal_date)
    try:
        rows = conn.execute(sql, params).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("B段回填查询失败: %s", e)
        return 0
    if not rows:
        return 0

    by_symbol: dict[str, list[str]] = {}
    for d, sym in rows:
        by_symbol.setdefault(sym, []).append(d)

    filled = 0
    now = now_beijing().isoformat(timespec="seconds")
    # 批量取数（2026-10-08 修复 N+1）：原先循环内逐票 `load_offboard_klines([sym])`，
    # 每票一次 SQL 读缓存 + 一次线程池创建/销毁 + **串行**请求；该函数本就支持批量
    # （缓存 400/批 + OFFBOARD_KLINE_WORKERS 并发补取），合并为一次调用后 N 个请求
    # 并发跑、缓存读写各一次。请求总数不变（缓存命中票零请求），变的是并发度与开销。
    bars_map = load_offboard_klines(conn, adapter, list(by_symbol))
    for sym, dates in by_symbol.items():
        bars = bars_map.get(sym) or []
        # ⚠ `None` 日期的 bar 不能进映射（否则 `by_date` 会出现 `None` 键）。
        #   真实来源 `load_offboard_klines` 已清洗，但直连/回放路径未必。
        by_date = {k["date"]: k for k in bars if isinstance(k.get("date"), str)}
        for d in dates:
            later = sorted(x for x in by_date if x > d)
            if not later:
                continue
            nxt = later[0]
            # 防呆 3：`nxt` 就是今天 ⇒ 那根是当日盘中 bar（池里当天第一次取数即冻结），
            # 拿它当「次日收盘」会把口径改成「收盘→次日 09:45」且永不修正。
            if nxt >= today:
                continue
            # 防呆 1（2026-11-03 重写）：`nxt` 必须是 `d` 之后**紧邻的下一个交易日**。
            # 原实现是「相差 ≤4 自然日」，跨国庆/春节时会把整批信号判为太远。
            # 日期解析失败也在 `_next_bar_is_next_session` 内部收口（返回 False）。
            if not _next_bar_is_next_session(d, nxt):
                continue
            # 🔴 2026-10-08 修复 KeyError：`later` 只保证「有比 d 晚的 bar」，
            #   **不保证 d 自己在 by_date 里** —— `by_date` 来自 `_clean_bars`，
            #   它按 `make_kline_bar` 契约剔除脏 bar（close<=0 / 日期非法），故
            #   信号日 bar 缺失是常态（当天没落库、停牌、脏数据）。
            #   原先 `by_date[d]` 抛 KeyError，被 `run_offboard_watch` 的
            #   `except EXTERNAL_FAILURES` 吞掉 ⇒ **该轮所有 symbol 的回填全废**，
            #   标签静默停止积累。改为 `.get()` + 跳过（验不了就不产出）。
            b0 = by_date.get(d)
            b1 = by_date.get(nxt)
            p0 = (to_float(b0.get("close"), 0.0) or 0.0) if b0 else 0.0
            p1 = (to_float(b1.get("close"), 0.0) or 0.0) if b1 else 0.0
            if p0 <= 0 or p1 <= 0:
                continue
            try:
                conn.execute(
                    f"UPDATE {_LOG_TABLE} SET next_day_pct=?, updated=? "  # noqa: S608 - 常量表名
                    f"WHERE date=? AND symbol=?",
                    (round((p1 - p0) / p0 * 100.0, 4), now, d, sym),
                )
            except EXTERNAL_FAILURES as e:
                logger.warning("B段回填写入失败 %s %s: %s", d, sym, e)
                continue
            filled += 1
    if filled:
        try:
            conn.commit()
        except EXTERNAL_FAILURES as e:
            logger.warning("B段回填提交失败: %s", e)
    return filled

def repair_next_day_labels(conn, *, dry_run: bool = True) -> dict:
    """重算已冻结的 `offboard_launch_log.next_day_pct`，返回一份差异账（不打印）。

    为什么需要这个工具（与 `backfill_next_day` 的分工）
    ----------------------------------------------------
    `backfill_next_day` **只填 NULL**（`WHERE next_day_pct IS NULL`）—— 这个「首次写入即
    冻结」的语义对信号列（`tier`/`percent`/`vol_ratio`）是对的，对标签列是错的：旧实现
    把标签定成了「信号日收盘 → 次日**盘中**价」（K 线池末根是当日盘中 bar，而回填在交易
    时段每轮都跑），而冻结让它**永不修正**。修了写入侧（防呆 3 `nxt < today`）只能保证
    今后的标签正确，库里的历史标签不会自愈。

    实测（本题就是为这 903 行写的）：两根 bar 都已定稿的 703 行里，46% 与真值差 >2pp、
    25% 符号相反、≤−5% 尾部 5.26% vs 真值 12.66%。不修，则 `scripts/offboard_nextday.py`
    会把这批错样本与正确样本混算。

    口径（三条防呆全部与写入侧同源）
    ------------------------------
    1. `nxt` = 池里 `d` 之后的第一根 bar，且必须通过 `_next_bar_is_next_session`；
    2. `nxt < today`（否则那根是当日盘中 bar）；
    3. **取数只用 `fetch_date > nxt` 的那份缓存** —— 那是唯一能保证「`nxt` 那根已定稿」的
       证据（当初写错就是因为用了 `fetch_date == nxt` 的盘中快照）。没有这样的缓存则
       该行**跳过**，不猜。

    且**零联网**：只读 `offboard_kline_cache`，不传 adapter、不发请求（修数是离线作业，
    不该因一次网络抖动写成半截）。

    `dry_run=True`（默认）只算差异不落库。返回：
        {"checked": n, "same": m, "changed": [(date, symbol, old, new), ...],
         "skipped": {reason: count}, "old_mean": f, "new_mean": f}
    """
    today = now_beijing().date().isoformat()
    report: dict = {"checked": 0, "same": 0, "changed": [], "skipped": {}, "old_mean": None, "new_mean": None}
    if conn is None:
        return report
    try:
        rows = conn.execute(
            f"SELECT date, symbol, next_day_pct FROM {_LOG_TABLE} "  # noqa: S608 - 常量表名
            "WHERE next_day_pct IS NOT NULL"
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("B段标签重算查询失败: %s", e)
        return report
    if not rows:
        return report
    report["checked"] = len(rows)

    def _skip(reason: str) -> None:
        skipped = report["skipped"]
        skipped[reason] = skipped.get(reason, 0) + 1

    # 每票只取**最新一份**缓存：它含最长的已定稿历史，且只有它可能满足 `fetch_date > nxt`。
    symbols = sorted({sym for _d, sym, _nd in rows})
    latest: dict[str, tuple[str, dict]] = {}
    for i in range(0, len(symbols), 400):
        chunk = symbols[i : i + 400]
        placeholders = ",".join("?" * len(chunk))
        try:
            cached = conn.execute(
                f"SELECT symbol, fetch_date, payload_json FROM {_KLINE_TABLE} "  # noqa: S608 - 常量表名 + 占位符
                f"WHERE symbol IN ({placeholders}) ORDER BY fetch_date",
                tuple(chunk),
            ).fetchall()
        except EXTERNAL_FAILURES as e:
            logger.warning("B段标签重算读 K 线池失败: %s", e)
            continue
        for sym, fetch_date, payload in cached:
            try:
                latest[sym] = (fetch_date, {b["date"]: b for b in _clean_bars(json.loads(payload)) if b.get("date")})
            except (json.JSONDecodeError, TypeError):
                continue

    now = now_beijing().isoformat(timespec="seconds")
    changed: list[tuple[str, str, float, float]] = []
    for d, sym, old in rows:
        entry = latest.get(sym)
        if not entry:
            _skip("无K线池缓存")
            continue
        fetch_date, by_date = entry
        later = sorted(x for x in by_date if x > d)
        if not later:
            _skip("池里没有更晚的bar")
            continue
        nxt = later[0]
        if nxt >= today:
            _skip("次日bar未定稿")
            continue
        if not _next_bar_is_next_session(d, nxt):
            _skip("次日bar不是紧邻交易日")
            continue
        if fetch_date <= nxt:
            _skip("缓存早于次日收盘(无法确认定稿)")
            continue
        p0 = to_float((by_date.get(d) or {}).get("close"), 0.0) or 0.0
        p1 = to_float((by_date.get(nxt) or {}).get("close"), 0.0) or 0.0
        if p0 <= 0 or p1 <= 0:
            _skip("缺信号日或次日的收盘价")
            continue
        new = round((p1 - p0) / p0 * 100.0, 4)
        if old is not None and abs(new - old) < 1e-6:
            report["same"] += 1
            continue
        changed.append((d, sym, float(old) if old is not None else float("nan"), new))

    report["changed"] = changed
    vals_old = [c[2] for c in changed if c[2] == c[2]]  # 排除 nan
    report["old_mean"] = round(sum(vals_old) / len(vals_old), 4) if vals_old else None
    report["new_mean"] = round(sum(c[3] for c in changed) / len(changed), 4) if changed else None

    if dry_run or not changed:
        return report
    try:
        conn.executemany(
            f"UPDATE {_LOG_TABLE} SET next_day_pct=?, updated=? WHERE date=? AND symbol=?",  # noqa: S608 - 常量表名
            [(new, now, d, sym) for d, sym, _old, new in changed],
        )
        conn.commit()
    except EXTERNAL_FAILURES as e:
        # 修数是离线作业：失败就原样报出来（不许静默改成部分成功）
        logger.warning("B段标签重算写入失败: %s", e)
        raise
    return report
