"""主板连扳启动点的纯规则层（零 IO、零状态，只依赖 config 单源）。

职责：主板域判定、形态分类、洗盘判据、准入组合、阶段标记。
池构建（`mbl_wash_pool`）、观察编排（`mainboard_launch_watch`）、研究脚本共用
同一份实现，改阈值只改 `config_mainboard_launch`。
"""

from __future__ import annotations

from typing import Any, Mapping

from scanner.config import (
    MBL_FORM_HIGH_DIST,
    MBL_FORM_MA20,
    MBL_FORM_PIERCE_RATIO,
    MBL_FORM_PULLBACK_DIST,
    MBL_FORM_ZT_COUNT,
    MBL_FORM_ZT_LOOKBACK,
    MBL_FORM_ZT_PCT,
    MBL_STAGE_PENDING,
    MBL_STAGE_STARTED,
    MBL_STARTED_MIN_PCT,
    MBL_WASH_FORMS,
    MBL_WASH_T1_MAX_PCT,
    MBL_WASH_T1_MIN_PCT,
    MBL_WASH_T2_MAX_PCT,
)

#: 主板代码前缀（`mbl_wash_pool` 的 SQL 预筛、回填脚本共用，勿另抄一份）。
MAINBOARD_PREFIXES: tuple[str, ...] = ("000", "001", "002", "003", "600", "601", "603", "605")

#: 形态字母 → 展示标签（单源；字母与实证报告 §三 一致）。
MBL_FORM_LABELS: dict[str, str] = {
    "A": "A 间隔式",
    "B": "B 涨停后回调",
    "C": "C 深度调整",
    "D": "D 均线下方",
    "E": "E 假破位反包",
    "F": "F 高位回调",
    "G": "G 平淡突破",
}


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def is_mainboard(symbol: str, name: str = "") -> bool:
    """主板 A 股 + 非 ST/退市整理（恰好 6 位纯数字挡住港股 5 位码与 ETF）。"""
    code = str(symbol or "")[-6:]
    if len(code) != 6 or not code.isdigit():
        return False
    if not code.startswith(MAINBOARD_PREFIXES):
        return False
    up = str(name or "").upper()
    return "ST" not in up and "退" not in str(name or "")


def bar_pct(bar: Mapping[str, Any]) -> float | None:
    return _num(bar.get("percent"))


def classify_form(hist: list[Any]) -> tuple[str, str]:
    """启动前形态分类（互斥标签，字母仅展示/准入判断）。

    返回 (形态字母, 简短说明)。字母与实证报告 §三 一致：
    A 间隔式 / B 涨停后回调 / C 深度调整 / D 均线下方 /
    E 假破位反包 / F 高位回调 / G 平淡突破。
    """
    if len(hist) < 3:
        return "?", "数据不足"
    b1, b2 = hist[-1], hist[-2]

    zt_n = sum(1 for b in hist[-MBL_FORM_ZT_LOOKBACK:] if (bar_pct(b) or 0) >= MBL_FORM_ZT_PCT)
    if zt_n >= MBL_FORM_ZT_COUNT:
        return "A", f"近{MBL_FORM_ZT_LOOKBACK}日{zt_n}次涨停"

    if zt_n == 1:
        p1 = bar_pct(b1) or 0.0
        if p1 <= -4:
            return "B", "涨停后深回调"
        return "B", "涨停后整理"

    closes = [float(b["close"]) for b in hist[-10:] if b.get("close")]
    c1 = b1.get("close")
    hi10 = max(closes) if closes else None
    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_HIGH_DIST:
            return "C", f"距10日高{dist:.0f}%"

    ma20_closes = [float(b["close"]) for b in hist[-20:] if b.get("close")]
    if len(ma20_closes) >= 20 and c1:
        ma20 = sum(ma20_closes) / len(ma20_closes)
        if ma20 and (c1 / ma20 - 1) * 100 <= MBL_FORM_MA20:
            return "D", f"低于MA20 {(c1 / ma20 - 1) * 100:.0f}%"

    c2 = b2.get("close")
    low1, close1 = b1.get("low"), b1.get("close")
    if c2 and low1 is not None and close1 is not None and low1 < c2 and close1 >= c2 * MBL_FORM_PIERCE_RATIO:
        return "E", f"低点破{c2:.2f}后收回"

    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_PULLBACK_DIST:
            return "F", f"距10日高{dist:.0f}%"

    return "G", "无明显形态"


def form_label(letter: str) -> str:
    return MBL_FORM_LABELS.get(letter, letter or "?")


def wash_signal(bars: list[Any]) -> dict[str, Any] | None:
    """判据①：洗盘后企稳（T-2 ≤ -7%、-8% < T-1 ≤ +5%）。

    只看历史 bar 的最后两根（T-1、T-2）⇒ 无前视。返回证据 dict 或 None。
    """
    if len(bars) < 2:
        return None
    t1_pct = bar_pct(bars[-1])
    t2_pct = bar_pct(bars[-2])
    if t1_pct is None or t2_pct is None:
        return None
    if t2_pct > MBL_WASH_T2_MAX_PCT:
        return None
    if t1_pct <= MBL_WASH_T1_MIN_PCT:
        return None
    if t1_pct > MBL_WASH_T1_MAX_PCT:
        return None
    return {
        "wash_date": str(bars[-2].get("date") or ""),
        "wash_pct": t2_pct,
        "settle_date": str(bars[-1].get("date") or ""),
        "settle_pct": t1_pct,
    }


def setup_evidence(bars: list[Any]) -> dict[str, Any] | None:
    """候选准入：洗盘判据成立 ∧ 形态 ∈ MBL_WASH_FORMS。返回合并证据或 None。"""
    wash = wash_signal(bars)
    if wash is None:
        return None
    form, note = classify_form(bars)
    if form not in MBL_WASH_FORMS:
        return None
    return {**wash, "form": form, "form_note": note}


def stage_of(percent: float | None) -> str:
    """展示阶段：当日涨幅 ≥ MBL_STARTED_MIN_PCT ⇒ 已启动，否则待启动。"""
    if percent is not None and percent >= MBL_STARTED_MIN_PCT:
        return MBL_STAGE_STARTED
    return MBL_STAGE_PENDING


__all__ = [
    "MAINBOARD_PREFIXES",
    "MBL_FORM_LABELS",
    "bar_pct",
    "classify_form",
    "form_label",
    "is_mainboard",
    "setup_evidence",
    "stage_of",
    "wash_signal",
]
