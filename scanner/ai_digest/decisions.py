"""research 报告正文 → **结构化决策**（纯函数，零 I/O）。

为什么解析而不是让模型直接输出 JSON：
- 报告格式已是硬约束（三组 + 每票一行），解析器对**历史档案**同样有效（存量可回填）；
- 新增 JSON 输出面会引入新的失败模式（漏字段/编组），而它对「只许用证据」没有增益。

口径（改前必读）：
- 只认三个组标题（`现在能买` / `再等等` / `不要碰`）；组内按**出现顺序**，不重排；
- 以「整体判断 / 整体 / 结论 / 小结 / 总结」开头的段落后**不再计票**（那是总结，不是名单）；
- 同一代码只记第一次出现（报告可能在后文复述）；
- 没有组标题时归 `未分组` —— 宁可让对账脚本看见「未分组」，也不静默丢票。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["GROUPS", "UNGROUPED", "Decision", "normalize_symbol", "parse_decisions"]

GROUPS: tuple[str, ...] = ("现在能买", "再等等", "不要碰")
UNGROUPED = "未分组"

#: 行首（允许列表符号/序号）后的 6 位代码，可带交易所前缀。
_LINE_RE = re.compile(r"^\s*(?:[-*·•]|\d+[.、)])?\s*((?:(?:SZ|SH|BJ))?\d{6})(?![0-9])")
#: 代码后的名称：到第一个分隔符为止（名称里允许 `*ST` 这类字符）。
_NAME_RE = re.compile(r"[\s:：|｜,，、—–-]*([^\s:：|｜,，、（(]+)")
#: 组标题（短行且含关键词才算，避免把总结句里的组名当标题）。
_GROUP_HINT = re.compile(r"(现在能买|再等等|不要碰)")
#: 总结段落的起始词（出现即停止计票）。
_STOP_PREFIX = ("整体判断", "整体", "结论", "小结", "总结")
#: 行首的 markdown / 列表噪声。
_LEAD_NOISE = re.compile(r"^[\s*#>_\-·•]+")


@dataclass(frozen=True)
class Decision:
    """一票一行：代码 / 名称 / 行动分组 / 原始行（便于人工核对）。"""

    symbol: str
    name: str
    group: str
    line: str


def normalize_symbol(raw: str) -> str:
    """裸 6 位码补交易所前缀（与 `daily_kline.symbol` 同格式）。"""
    s = raw.strip().upper()
    if len(s) == 6 and s.isdigit():
        if s[0] == "6":
            return "SH" + s
        if s[0] in ("0", "3"):
            return "SZ" + s
        if s[0] in ("4", "8"):
            return "BJ" + s
    return s


def parse_decisions(text: str) -> list[Decision]:
    """报告 → 决策列表（顺序 = 报告顺序，同代码去重）。"""
    out: list[Decision] = []
    seen: set[str] = set()
    group = UNGROUPED
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        clean = _LEAD_NOISE.sub("", line).strip()
        if not clean:
            continue
        # 总结段之后的代码是复述，不是名单。
        if clean.startswith(_STOP_PREFIX):
            break
        m = _LINE_RE.match(line)
        if m:
            symbol = normalize_symbol(m.group(1))
            if symbol in seen:
                continue
            rest = line[m.end() :]
            nm = _NAME_RE.match(rest)
            name = nm.group(1) if nm else ""
            out.append(Decision(symbol=symbol, name=name, group=group, line=line))
            seen.add(symbol)
            continue
        # 组标题：短行 + 含关键词（`**现在能买**`、`现在能买（3只）` 都算）。
        if len(clean) <= 16:
            hit = _GROUP_HINT.search(clean)
            if hit:
                group = hit.group(1)
    return out
