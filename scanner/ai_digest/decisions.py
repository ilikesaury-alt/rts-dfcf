"""research 报告正文 → **结构化决策**（纯函数，零 I/O）。

为什么解析而不是让模型直接输出 JSON：
- 报告格式已是硬约束（三组 + 每票一行），解析器对**历史档案**同样有效（存量可回填）；
- 新增 JSON 输出面会引入新的失败模式（漏字段/编组），而它对「只许用证据」没有增益。

口径（改前必读）：
- 只认三个组标题（`现在能买` / `再等等` / `不要碰`）；组内按**出现顺序**，不重排；
- 行首允许「列表符号 / `1.` / `1 `（面板编号列）」三种前缀 —— 提示词本身就是 `1 SZ300319 名称`；
- 代码不在行首也认，但只认**行首 24 字符内**的代码（`七彩化学（SZ300758）：…`）；
  再往后提到的票是正文叙述，不是本行决策；
- 以「整体判断 / 整体 / 结论 / 小结 / 总结」开头的段落后**不再计票**（那是总结，不是名单）；
- 同一代码只记第一次出现（报告可能在后文复述）；
- 没有组标题时归 `未分组` —— 宁可让对账脚本看见「未分组」，也不静默丢票。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "GROUPS",
    "UNGROUPED",
    "Decision",
    "DecisionAudit",
    "audit_decisions",
    "normalize_symbol",
    "parse_decisions",
]

GROUPS: tuple[str, ...] = ("现在能买", "再等等", "不要碰")
UNGROUPED = "未分组"

#: 行首（允许列表符号/序号）后的 6 位代码，可带交易所前缀。
#: ⚠ 两种序号写法都要认：`1. SZ300319`（模型自己的列表）与 `1 SZ300319`（**面板编号列**）。
#:   后者正是 `agent._region_lines` 喂给模型的格式 —— 模型照抄面板行时不认，就等于把这只票
#:   从账本里静默丢掉（`audit_decisions` 只会报「未覆盖」，看不出是解析漏的）。
_LINE_RE = re.compile(r"^\s*(?:[-*·•]|\d+[.、)])?\s*(?:\d{1,3}\s+)?((?:(?:SZ|SH|BJ))?\d{6})(?![0-9])")
#: 代码后的名称：到第一个分隔符为止（名称里允许 `*ST` 这类字符）。
_NAME_RE = re.compile(r"[\s:：|｜,，、—–-]*([^\s:：|｜,，、（(]+)")
#: **名称在前**的写法（`七彩化学（SZ300758）：…`）：代码不在行首时的兼容匹配。
#: ⚠ 只在行首 `_LEAD_WINDOW` 字符内找 —— 正文里提到的其他票不是本行决策。
#: 只认两种**无歧义**形态，裸 6 位数字一律不认（实测：「主要风险在于 300758 与 300999」
#: 这种叙述句会被误当成决策行）：
#:   ① 括号包着的代码 —— `（SZ300758）` / `(300758)`，裸码限 A 股前缀（0/3/6/8）；
#:   ② 带交易所前缀的代码 —— `SZ300758`（正文里几乎不会出现）。
_INLINE_SYMBOL_RE = re.compile(
    r"[（(【\[]\s*((?:SZ|SH|BJ)\d{6}|[0368]\d{5})\s*[）)】\]|]"
    r"|(?<![0-9A-Za-z])((?:SZ|SH|BJ)\d{6})"
)
_LEAD_WINDOW = 24
#: 名称那一行可能带的列表/编号前缀（行首匹配失败时才用）。
_LEAD_PREFIX_RE = re.compile(r"^(?:[-*·•]|\d+[.、)])?\s*(?:\d{1,3}\s+)?")
#: 组标题（短行且含关键词才算，避免把总结句里的组名当标题）。
_GROUP_HINT = re.compile(r"(现在能买|再等等|不要碰)")
#: 「组名 + 整句话」= 结尾总结（`现在能买：无。三只均无资金共振`），不是组标题 ——
#: 组标题不含句号。实测见过：模型把三只票列完再补一句「现在能买：无」，其后若又复述
#: 代码，会被当成第二个决策（审计里表现为 `duplicates`）。
_SUMMARY_GROUP_RE = re.compile(r"^(?:%s)[^\n]*。" % "|".join(GROUPS))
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


def parse_decisions(text: str, *, keep_duplicates: bool = False) -> list[Decision]:
    """报告 → 决策列表（顺序 = 报告顺序）。

    `keep_duplicates=True` 时保留重复行 —— 供 `audit_decisions` 发现「同一票被
    分到两组」（默认去重是为了对账不重复计票）。
    """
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
        # ⚠ 只在**已有决策**时才当总结：同一句式若出现在最前面（「现在能买：无。」后
        #   再接「再等等」+ 名单），提前 break 会把真名单整段丢掉。
        if out and _SUMMARY_GROUP_RE.match(clean):
            break
        m = _LINE_RE.match(line)
        symbol = ""
        name = ""
        if m:
            symbol = normalize_symbol(m.group(1))
            nm = _NAME_RE.match(line[m.end() :])
            name = nm.group(1) if nm else ""
        else:
            # 「名称在前」写法（`七彩化学（SZ300758）：…`）—— 模型很爱这么写，
            # 不认就把整份报告的决策全部漏掉（对账脚本会记 0 只票）。
            head = line[:_LEAD_WINDOW]
            im = _INLINE_SYMBOL_RE.search(head)
            if im:
                symbol = normalize_symbol(im.group(1) or im.group(2))
                name = _LEAD_PREFIX_RE.sub("", line[: im.start()]).strip(" （(【[")
        if symbol:
            if symbol in seen and not keep_duplicates:
                continue
            out.append(Decision(symbol=symbol, name=name, group=group, line=line))
            seen.add(symbol)
            continue
        # 组标题：短行 + 含关键词（`**现在能买**`、`现在能买（3只）` 都算）。
        if len(clean) <= 16:
            hit = _GROUP_HINT.search(clean)
            if hit:
                group = hit.group(1)
    return out


@dataclass(frozen=True)
class DecisionAudit:
    """结构化校验结果：池外票 / 重复票 / 未覆盖票（都是**确定性**判定）。"""

    out_of_pool: tuple[str, ...] = ()
    duplicates: tuple[str, ...] = ()
    unmentioned: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not (self.out_of_pool or self.duplicates)

    def text(self) -> str:
        parts = []
        if self.out_of_pool:
            parts.append(f"池外票 {len(self.out_of_pool)}（{'、'.join(self.out_of_pool)}）")
        if self.duplicates:
            parts.append(f"重复分组 {len(self.duplicates)}（{'、'.join(self.duplicates)}）")
        if self.unmentioned:
            parts.append(f"未覆盖 {len(self.unmentioned)}")
        return "；".join(parts)


def audit_decisions(decisions: list[Decision], pool: list[str] | tuple[str, ...]) -> DecisionAudit:
    """对照候选池做结构校验 —— 不判断好坏，只回答「有没有池外票/重复/漏票」。

    `decisions` 应来自 `parse_decisions(text, keep_duplicates=True)`：
    先按原样拿到重复行，才能发现「同一票被分到两组」。
    """
    pool_set = {normalize_symbol(s) for s in pool if s}
    seen: set[str] = set()
    dups: list[str] = []
    for d in decisions:
        if d.symbol in seen and d.symbol not in dups:
            dups.append(d.symbol)
        seen.add(d.symbol)
    out_of_pool = [s for s in dict.fromkeys(d.symbol for d in decisions) if s not in pool_set]
    unmentioned = [s for s in dict.fromkeys(pool_set) if s not in seen]
    return DecisionAudit(
        out_of_pool=tuple(out_of_pool),
        duplicates=tuple(dups),
        unmentioned=tuple(unmentioned),
    )
