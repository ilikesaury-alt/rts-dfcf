"""横截面「今日优选」每轮实时选股（2026-12-04 重定义）。

用户痛点（原话）：「横切面异动每轮数据刷新，它有脉冲特点，我担心买入后回落，
所以很多时候就犹豫不决。今日优选：每轮扫描今日进入横切面的所有数据，
找出其中最值得**此时**买入的票。」

⇒ 目标是「此刻买入 → 收盘」的日内收益与回落率，**不是**次日 hit。

本模块做两件事：
- 准入单源 `crosssection_view.is_pick_candidate`（稳档：在榜≥30 轮 ∧ 涨幅<8%
  ∧ 主力净额≥-1000万）；跨日活跃闸**默认关闭**（见 `CS_PICK_ACT_MAX` 注释）。
- 排序 `select_pick`（在榜轮数降序，**只出稳档**，不足不硬凑）。

⚠ 口径（2026-12-08 用户澄清）：用户的真实操作是「当日买入 + 次日卖」，次日冲高
不可判定 ⇒ 用「**盘中入场 → 今日收盘**」代理。下面所有阈值都按这个口径实测，
**不得**与次日 hit 口径（收盘→次日收盘）混用。

⚠️ 与旧版（2026-12-03）的根本差异：**不再冻结**。
   旧版「首次满足即入场冻结 + 11:30 定格 + 池内不排名」是为「今天看哪几只」设计的
   日级稳定组；用户实际要的是「此刻该买什么」⇒ 必须每轮按当轮状态重算。
   旧版的「排序无效」结论只对次日标签成立，对日内目标不成立（见 config 注释）。

⚠️ 不进信号集合、不进 `signal_sort_key`、不落库、不进飞书主卡片、**不读 `next_day_pct`**。
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from scanner.config import (
    CS_PICK_ENABLED,
    CS_PICK_MAX_N,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
)
from scanner.crosssection_view import _act_gate_text, is_pick_candidate

# 分层回退链：稳 → 次 → 弱。每层给出 (在榜轮数下限, 涨幅上限)，None = 不限。
# ⚠ 回退**默认关闭**：实测三档票质差距极大（12 天 / 2497 轮，剩余收益 / 回落率）：
#   稳档 n=4947  +1.67% / 32.5%
#   次档 n=697   **-0.22%** / 55.2%   ← 均值负、过半回落，给出去就是害人
#   弱档 n=1847  +0.64% / 48.2%
# ⇒ 生产口径 **只出稳档**，不足 `CS_PICK_MAX_N` 就如实少给（宁缺毋滥）。
#   `allow_fallback=True` 仅供回放脚本做对照分析，终端/面板永不使用。
PICK_TIERS: tuple[tuple[str, int | None, float | None], ...] = (
    ("稳", CS_PICK_MIN_SEEN, CS_PICK_MAX_PCT),
    ("次", CS_PICK_MIN_SEEN, None),
    ("弱", None, None),
)


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _seen(s: Mapping[str, Any]) -> float:
    """在榜轮数（当日累计进 p95+ 的次数）；缺值按 0（不满足任何门槛）。"""
    v = _num(s.get("persist"))
    return v if v is not None else 0.0


def select_pick(
    signals: Iterable[Mapping[str, Any]],
    top_n: int | None = None,
    allow_fallback: bool = False,
) -> list[dict[str, Any]]:
    """当轮在榜信号 → 「此刻最值得买」的 Top N（每行带 `pick_tier`）。

    排序键 = **在榜轮数降序**（稳的在前）；同轮数按代码序做稳定锚点。

    默认**只出稳档**（在榜≥`CS_PICK_MIN_SEEN` ∧ 涨幅<`CS_PICK_MAX_PCT`），
    不足 `top_n` 就如实少给 —— 实测回退补入的次档均值为负（-0.22% / 回落 55.2%），
    硬凑满只会把好名单稀释成坏名单（用户要的是「排除干扰」，不是「凑够个数」）。

    ⚠ 不按当前涨幅排：实测同池「涨幅降序」+0.54% 明显弱于「在榜轮数降序」+0.80%。
    """
    limit = CS_PICK_MAX_N if top_n is None else top_n
    pool = [dict(s) for s in signals if _num(s.get("percent")) is not None]
    out: list[dict[str, Any]] = []
    used: set[str] = set()
    for tier, min_seen, max_pct in PICK_TIERS if allow_fallback else PICK_TIERS[:1]:
        if len(out) >= limit:
            break
        if tier == "稳":
            # 单源：稳档判据一律走 `is_pick_candidate`，不在这里重写一遍阈值。
            cand = [s for s in pool if str(s.get("symbol") or "") not in used and is_pick_candidate(s)]
        else:
            cand = [
                s
                for s in pool
                if str(s.get("symbol") or "") not in used
                and (min_seen is None or _seen(s) >= min_seen)
                and (max_pct is None or (_num(s.get("percent")) or 0.0) < max_pct)
            ]
        cand.sort(key=lambda r: (-_seen(r), str(r.get("symbol"))))
        for s in cand[: limit - len(out)]:
            row = dict(s)
            row["pick_tier"] = tier
            out.append(row)
            used.add(str(s.get("symbol") or ""))
    return out


def pick_rows(signals: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`select_pick` 的语义别名（供 `crosssection.py` 双出口调用，读起来更直白）。"""
    return select_pick(signals)


def pick_note() -> str:
    """优选池人读口径单源（终端/面板共用，不在前端重拼）。"""
    act = _act_gate_text()
    act_part = f"且 {act} " if act else ""
    return (
        f"今日优选 = 在榜≥{CS_PICK_MIN_SEEN}轮（约{CS_PICK_MIN_SEEN}分钟，已非脉冲）"
        f"且 涨幅<{CS_PICK_MAX_PCT:g}%（不追高）{act_part}"
        f"且 主力净额≥{CS_PICK_MIN_MAIN_NET/1e4:g}万；"
        f"按在榜轮数降序 最多{CS_PICK_MAX_N}只 · 不足不硬凑 · "
        f"目标=此刻买入到收盘 · 不进飞书"
    )


def pick_gate_note(hidden: int) -> str:
    """被稳档剔掉的只数说明（终端/面板同源）。"""
    act = _act_gate_text()
    act_part = f" ∧ {act}" if act else ""
    return (
        f"优选池稳档：在榜≥{CS_PICK_MIN_SEEN}轮 ∧ 涨幅<{CS_PICK_MAX_PCT:g}%"
        f"{act_part}"
        f" ∧ 主力净额≥{CS_PICK_MIN_MAIN_NET/1e4:g}万"
        f"（剔 {hidden} 只，仍落库；不足{CS_PICK_MAX_N}只时不硬凑）"
    )


__all__ = [
    "CS_PICK_ENABLED",
    "PICK_TIERS",
    "pick_gate_note",
    "pick_note",
    "pick_rows",
    "is_pick_candidate",
    "select_pick",
]
