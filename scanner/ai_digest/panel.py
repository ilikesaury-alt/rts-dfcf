"""`股票池.md` 面板原文 → **结构化两区行**（2026-11-11）。

## 为什么有这个模块

`ai_digest` 原来的两种输入都拿不到「用户屏幕上那份列表」：

- `--source print/view/log`：只覆盖**榜外异动**（B 段）。`offboard_print_snapshot` /
  `offboard_launch_log` 的列就是榜外列，`view_snapshot` 也只读 `regions["offboard"]`
  ⇒ `v1 池选` 那 20+ 行进不来。
- `--clipboard` / `--symbols`：能覆盖两区，但 `extract_symbols_from_text` **只抽 6 位码**
  ⇒ 涨幅 / 5日累计 / 现价 / 排名 / 板块 / 类别·先验 / 层 / 量比 / 换手 全部丢弃。
  模型只剩「代码 + 名字」，研究的就不再是「你看到的那份列表」。

本模块补的就是这一环：把 `panel_md.save_panel_round()` 每轮整份覆盖的那份面板原文，
按**渲染时的列规格**逐列切回去。输入是终端**已经打印出去**的文本，不是重算。

## 解析方式：按列宽切，不按空格切

面板行由 `view/render._table_row` 生成：`"  " + " ".join(_pad(cell, w, align))` ——
单元格内部可以含空格（名称、板块都可能），按空白 `split()` 会切错。
故这里**直接用渲染方的列规格**（`COLS_POOL` / `COLS_HOT` 的宽度与对齐）按可见宽度
（`wcwidth`，中文 2 列）切格 ⇒ 与渲染严格互为逆运算，不另立一份列定义。

## 三区归属（区名必须保留）

`v1 池选` 与 `沪深飙升` 三段的**排序口径互不相同**，混成一个扁平清单会丢掉
「它凭什么在这张表里」：

- `v1 池选`：新票优先·类别优先·排名升序·资金流降序（列含 `类别·先验` = 系统唯一口径）
- `榜内飙升`：评分↓（排名上升 35/涨幅 25/价格 15/量能 25）
- `榜内异动` / `榜外异动`：T2 启动首日 → T1 量先动 → 量比 → 主力净占比（**未回测**）

故产物按区分组，每组带自己的口径文案（取自面板段标题原文，不在这里重写一份）。

## 纪律

1. **只读**：本模块零 I/O 写、零网络、零时钟 —— 传文本进、结构化行出。
2. **不猜**：解析不出来的行（宽度对不上/代码形状不对）**丢弃并计数上报**，不硬塞。
3. **原样**：字段值只做 `strip()`，不做单位换算、不重排、不去重。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scanner.utils import EXTERNAL_FAILURES
from scanner.view.model import COLS_HOT, COLS_POOL

__all__ = [
    "MblBlock",
    "PanelRegion",
    "PanelSnapshot",
    "exclude_regions",
    "load_mbl_md",
    "load_panel_md",
    "parse_mbl_text",
    "parse_panel_text",
    "parse_panel_md",
]

#: 代码形状（面板里池选带 SH/SZ 前缀，榜外/榜内是裸 6 位）。
_CODE_RE = re.compile(r"^(?:(SH|SZ|BJ))?(\d{6})$", re.I)

#: `## 快照 YYYY-MM-DD HH:MM` 小节标题。
_SNAPSHOT_HEAD_RE = re.compile(r"^##\s*快照\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})")

#: 区标题：`◆ v1 池选 …` / `◆ 沪深飙升 · …`。段标题：`— 榜外异动（…）`。
_REGION_RE = re.compile(r"^\s*◆\s*(.+)$")
_SEGMENT_RE = re.compile(r"^\s*—\s*(\S+?)\s*[（(](.*)[)）]\s*$")

#: 区/段 → 列规格。`沪深飙升` 三段共用 `COLS_HOT`（列集不分叉）。
_POOL_KEYS = ("v1 池选", "回捞")
_HOT_KEYS = ("沪深飙升",)
_HOT_SEGMENTS = ("榜内飙升", "榜内异动", "榜外异动")

#: 数据行：前置缩进 + 序号 + 非空。只有这种行才会被尝试逐列解析。
_DATA_ROW_RE = re.compile(r"^\s{1,6}\d{1,3}\s+\S")

#: 行尾标记（不在列规格里，渲染时列在最后一列之后，例如 `稳` / `先强资弱` / `⚡`）。
_TRAILING_MARKS = ("先强资弱", "稳", "妖", "⚡", "▼", "★", "⚠")

# ── 横截面异动区（`≡` 区块，2026-11-16）───────────────────────────────────────
#
# 为什么单独一套：这一区的行**不是** `view/render._table_row` 生成的表格，
# 而是 `scanner/crosssection.format_terminal_block()` 手工拼的字符串
# （`1. 代码 名称 价 涨幅% | 1m .. 3m .. 5m .. | 额涌 .. 量比 .. 分位 .. | 判据·判据·N轮`），
# 列宽对齐切格那套**解不了**。
#
# ⚠ 它**已经**在 `股票池.md` 里（终端每轮整份覆盖写入 ⇒ 横截面块被一并写进去），
#   只是解析器此前不认 `≡` ⇒ 整块被**静默丢弃**。这��修。
_CROSSSECTION_REGION_RE = re.compile(r"^\s*≡\s*横截面异动(?:\s|$)(.*)$")
#: 数据行（2026-11-19 画像版）：`序号. 代码 名称 现价 涨幅% | 位置·持续N轮·动向·主力资金[·近K轮新增]`
#: 画像串由 `crosssection.profile_text` 单源拼，这里只拆段不重拼。
#: 缺值一律 `—`，所以取值用 `\S+?` 而不是数字类。
#: 尾段「近K轮新增」「重进M次」均可选（缺值/低于阈值时画像不追加），旧四段行仍须解析。
#: 2026-12-03：画像新增**相对强度**段（`领涨+2.3%`/`同步`/`逆势-4.1%`），位置在
#: 「持续N轮」之后、「动向」之前 —— 该段**可缺**（`mkt_median` 缺失时省略）。
#: 2026-12-08：画像新增**跨日活跃**段（`活跃3天`），位置在「持续N轮」之后、
#: 「相对强度」之前 —— 同样**可缺**（跨日历史不足窗口时省略）。
#: 2026-12-08 方案 A：画像新增**粘性标记**段（`掉榜3轮`），位置在「相对强度」之后 ——
#: 该票已不在当轮 p95+，展示的是它最后一次在榜时的快照（可缺）。
#: 画像分隔符：旧版用 `·`，2026-12-09 自然语言化后前半句 `，`、证据/尾句 `；/，`。
#: 两者都认 —— 存量面板文件不因格式切换而静默丢行（丢行 = 素材少票、无告警）。
_CS_SEP = r"[·，；]"

_CROSSSECTION_ROW_RE = re.compile(
    r"^\s{1,6}(?P<idx>\d{1,3})\.\s+"
    r"(?P<symbol>[A-Z]{2}\d{6})\s+"
    r"(?P<name>\S+)\s+"
    r"(?P<price>[\d.]+)\s+"
    r"(?P<percent>[+-]?[\d.]+)%\s*\|\s*"
    r"(?P<pos>[^·，；|\s]+?)(?:位置)?" + _CS_SEP + r"持续(?P<persist>\d+)轮"
    # 跨日活跃段（2026-12-08）：`活跃3天`。词表唯一（带「天」），不会与动向/资金词冲突。
    r"(?:" + _CS_SEP + r"(?P<act>活跃\d+天))?"
    # 粘性标记段（2026-12-08 方案 A）：`掉榜3轮`。词表唯一（带「轮」+「掉榜」）。
    r"(?:" + _CS_SEP + r"(?P<stale>掉榜\d+轮))?"
    # 相对强度段：**必须带符号+数字**（`领涨+2.3%`/`逆势-4.1%`）或是精确的 `同步`。
    # 动向词表（量价齐升/稳步走强/反复放量/放量滞涨/一致回落/动向不明）皆不含
    # 符号数字、也不等于「同步」⇒ 可选段不会把「动向」误读成「相对强度」
    # （否则画像缺该段但带「近K轮新增」时，贪婪匹配会整段错位一格）。
    r"(?:"
    + _CS_SEP
    + r"(?P<rel>[^·，；|\s]*[+\-]\d[^·，；|\s]*|同步))?"
    + _CS_SEP
    + r"(?P<motion>[^·，；|\s]+)"
    + _CS_SEP
    + r"(?P<flow>[^·，；|\s]+)"
    r"(?:" + _CS_SEP + r"近(?P<delta_rounds>\d+)轮(?P<delta>[^·，；|\s]+))?"
    r"(?:" + _CS_SEP + r"重进(?P<reentries>\d+)次)?\s*$"
)
#: 持续组内的分档行：`  · 顶部分位（2 只）`（2026-11-26 起；`crosssection.PCT_BAND_ORDER`
#: 单源出档，旧描述性分节 `  · 低位·资金强（2 只）` 同格式兼容）。
_CROSSSECTION_SECTION_RE = re.compile(r"^\s{1,6}·\s*(?P<section>\S+?)（(?P<cnt>\d+) 只）\s*$")
#: 新进组的一行摘要：`  新进（本轮首现 · N 只，…）：SZ300xxx 名 10.00 +1.00% / …`
_CROSSSECTION_NEW_RE = re.compile(r"^\s{1,6}新进（.*?）：(?P<tail>.*)$")
_CROSSSECTION_ENTRY_RE = re.compile(
    r"(?P<symbol>[A-Z]{2}\d{6})\s+(?P<name>\S+)\s+(?P<price>[\d.]+)\s+(?P<percent>[+-]?[\d.]+)%"
)
#: 横截面区的列（供素材构建与「一只票一行」的核对视图使用；与 `crosssection.COLS_CS`
#: 除 `#` 外同名 —— 数字列已撤出终端/面板，仍落库供离线回查）。
COLS_CROSSSECTION: tuple[str, ...] = (
    "代码",
    "名称",
    "现价",
    "涨幅",
    "轮次",
    "分节",
    "画像",
)


def _vis_width(s: str) -> int:
    """终端可见宽度（中文全角 2 列）。复用渲染侧同一依赖，不手写区间表。"""
    import wcwidth

    return sum(max(0, wcwidth.wcwidth(c)) for c in s)


def _cells(line: str, spec: tuple[tuple[str, int, str], ...]) -> tuple[list[str], str] | None:
    """按列规格把一行切成 `(cells, 行尾余量)`；宽度对不上返回 None。

    严格复刻 `view/render._table_row` 的布局：列前置两格缩进，列间单个空格。
    任何一列内容越界（本该是空格的位置出现非空格）即判该行不可解析 —— 宁可丢弃并
    上报，也不把错位数据塞给模型。
    """
    if not line.startswith("  "):
        return None
    idx = 2
    out: list[str] = []
    for _name, width, _align in spec:
        start, acc = idx, 0
        while idx < len(line):
            cw = max(0, _vis_width(line[idx]))
            if acc + cw > width:
                break
            acc += cw
            idx += 1
        out.append(line[start:idx])
        if idx < len(line):
            if line[idx] != " ":
                return None  # 列界处不是留白 ⇒ 整行错位，不猜
            idx += 1
    return out, line[idx:].strip()


def _code(raw: str) -> str | None:
    """面板代码单元格 → `SZ300310`；形状不对返回 None。"""
    m = _CODE_RE.match(raw.strip())
    if not m:
        return None
    prefix, digits = m.group(1), m.group(2)
    if prefix:
        return prefix.upper() + digits
    if digits[0] in "03":
        return "SZ" + digits
    if digits[0] == "6":
        return "SH" + digits
    return None


@dataclass(frozen=True)
class PanelSnapshot:
    """一次面板快照的结构化产物。"""

    date: str
    """快照日期（`YYYY-MM-DD`），来自 `## 快照` 小节标题。"""

    time: str
    """快照时刻（`HH:MM`，面板原文只有分钟精度）。"""

    regions: tuple[PanelRegion, ...] = ()
    """按面板顺序的分区（每区自带口径原文与列名）。"""

    dropped: int = 0
    """宽度对不上/代码形状不对而被丢弃的行数（**必须如实上报**，不静默）。"""

    @property
    def total(self) -> int:
        return sum(len(r.rows) for r in self.regions)


@dataclass(frozen=True)
class PanelRegion:
    """一个区（或区内一段）。"""

    title: str
    """`◆` 区标题原文，如 `v1 池选 — 新票优先·类别优先·排名升序·资金流降序`。"""

    columns: tuple[str, ...]
    """该区的列名（与行内 cells 逐项同序）。"""

    rows: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    """每行 `{字段名: 原文}` + `symbol` / `name` / `marks`（行尾标记）。"""

    note: str = ""
    """该段口径原文（市场/层级/排序键/未回测等），取自面板，不在本模块重写。"""


def limit_per_region(snap: PanelSnapshot, limit: int | None) -> PanelSnapshot:
    """`--limit N` → 每区取前 N 只（单源：CLI 显示侧与送进模型的截断必须同一口径）。

    按**每区**而不是全局截断：`v1 池选` 与 `沪深飙升` 三段是并列的独立观察段，
    全局截断会让靠后的区整段消失（那一段的存在本身是信息）。
    """
    if not limit or limit <= 0:
        return snap
    return PanelSnapshot(
        date=snap.date,
        time=snap.time,
        dropped=snap.dropped,
        regions=tuple(
            PanelRegion(title=r.title, columns=r.columns, rows=r.rows[:limit], note=r.note)
            for r in snap.regions
            if r.rows
        ),
    )


def exclude_regions(snap: PanelSnapshot, keywords: tuple[str, ...] | list[str]) -> PanelSnapshot:
    """按区标题关键字排除区（`load_panel_md` 剔除横截面区的单源实现）。

    区标题原文由面板解析得来，这里只做包含匹配，不重写区名/口径。
    """
    keys = tuple(k for k in keywords if k)
    if not keys:
        return snap
    return PanelSnapshot(
        date=snap.date,
        time=snap.time,
        dropped=snap.dropped,
        regions=tuple(r for r in snap.regions if not any(k in r.title for k in keys)),
    )


def parse_panel_text(text: str) -> PanelSnapshot | None:
    """面板原文（含 ```text 代码块）→ 结构化快照；找不到表格返回 None。"""
    lines = text.splitlines()

    date = time = ""
    for line in lines:
        m = _SNAPSHOT_HEAD_RE.match(line.strip())
        if m:
            date, time = m.group(1), m.group(2)
            break

    regions: list[PanelRegion] = []
    dropped = 0

    # 当前上下文：区标题 / 段标题 / 列规格 / 已收集的行
    cur_title = ""
    cur_note = ""
    cur_spec: tuple[tuple[str, int, str], ...] | None = None
    cur_cols: tuple[str, ...] = ()
    cur_rows: list[dict[str, Any]] = []
    #: 当前区类型：`table`（`◆` 区 + `#` 表头 + 对齐表格行）/ `cs`（`≡` 横截面区）。
    cur_kind = "table"
    cur_cs_section = ""

    def flush() -> None:
        nonlocal cur_title, cur_note, cur_spec, cur_cols, cur_rows, cur_kind, cur_cs_section
        if cur_kind == "cs":
            # 横截面区：列规格是固定的（不是从 `#` 表头行推出来的）。
            if cur_rows:
                regions.append(
                    PanelRegion(
                        title=cur_title or "横截面异动",
                        columns=COLS_CROSSSECTION,
                        rows=tuple(cur_rows),
                        note=cur_note,
                    )
                )
        elif cur_spec is not None and cur_rows:
            regions.append(
                PanelRegion(
                    title=cur_title or "（未标注区名）",
                    columns=cur_cols,
                    rows=tuple(cur_rows),
                    note=cur_note,
                )
            )
        cur_title, cur_note, cur_spec, cur_cols, cur_rows, cur_kind = "", "", None, (), [], "table"
        cur_cs_section = ""

    in_block = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_block:
                break  # 代码块结束，面板正文到头
            in_block = True  # 进入 ```text 代码块，面板正文从这里开始
            continue
        if not in_block:
            continue  # 卷头说明（标题/更新方式/数据来源）不是面板正文

        # 横截面异动区（`≡`）：**它已经在股票池.md 里**（终端每轮整份覆盖写入），
        # 但此前解析器只认 `◆`/`—` ⇒ 整块被静默丢弃。这里把它认成一个**并列区**。
        csm = _CROSSSECTION_REGION_RE.match(line)
        if csm:
            flush()
            cur_title = "横截面异动"
            # 捕获组带着「· 14:45:09 | …」的「· 」前缀（表头分隔符）⇒ 去掉，
            # 否则渲染进提示词会变成「本区口径（面板原文）：· 14:45:09 …」。
            cur_note = csm.group(1).strip().lstrip("·").strip()
            cur_kind = "cs"
            cur_rows = []
            continue

        rm = _REGION_RE.match(line)
        if rm:
            flush()
            cur_title = rm.group(1).strip()
            continue

        sm = _SEGMENT_RE.match(line)
        if sm and any(k in cur_title for k in _HOT_KEYS):
            # ⚠ 先取区名再 flush：flush() 会把 cur_title 清空，先算后清才不丢区名。
            region_head = cur_title.split("（")[0].strip()
            flush()
            seg = sm.group(1).strip()
            # 段标题自带口径：保留区名 + 段名，口径原文进 note。
            cur_title = f"{region_head} / {seg}"
            cur_note = sm.group(2).strip()
            continue

        # 表头行：首列是 `#` ⇒ 决定本段用哪份列规格（列宽/列名都来自渲染侧单源）。
        if stripped.startswith("#") and not stripped.startswith("##"):
            if any(k in cur_title for k in _HOT_KEYS):
                cur_spec, cur_cols = COLS_HOT, tuple(c[0] for c in COLS_HOT)
            elif cur_title:
                cur_spec, cur_cols = COLS_POOL, tuple(c[0] for c in COLS_POOL)
            else:
                continue
            cur_rows = []
            continue

        # 横截面区的数据行（2026-11-19 画像版）：分节行 / 新进摘要行 / 画像数据行。
        if cur_kind == "cs":
            secm = _CROSSSECTION_SECTION_RE.match(line)
            if secm:
                cur_cs_section = secm.group("section")
                continue
            newm = _CROSSSECTION_NEW_RE.match(line)
            if newm:
                for m in _CROSSSECTION_ENTRY_RE.finditer(newm.group("tail")):
                    g = m.groupdict()
                    cur_rows.append(
                        {
                            "symbol": g["symbol"],
                            "名称": g["name"],
                            "现价": g["price"],
                            "涨幅": f"{g['percent']}%",
                            "轮次": "1",
                            "分节": "新进",
                        }
                    )
                continue
            cm = _CROSSSECTION_ROW_RE.match(line)
            if cm is None:
                continue
            g = cm.groupdict()
            cur_rows.append(
                {
                    "symbol": g["symbol"],
                    "名称": g["name"],
                    "现价": g["price"],
                    "涨幅": f"{g['percent']}%",
                    "轮次": g["persist"],
                    "分节": cur_cs_section or "",
                    "位置": g["pos"],
                    "动向": g["motion"],
                    "资金": g["flow"],
                    "活跃": g["act"] or "",
                    "掉榜": g["stale"] or "",
                    "画像": f"{g['pos']}·持续{g['persist']}轮"
                    + (f"·{g['act']}" if g["act"] else "")
                    + (f"·{g['stale']}" if g["stale"] else "")
                    + f"·{g['motion']}·{g['flow']}"
                    + (f"·近{g['delta_rounds']}轮{g['delta']}" if g["delta"] else "")
                    + (f"·重进{g['reentries']}次" if g["reentries"] and int(g["reentries"]) > 0 else ""),
                }
            )
            continue

        # 数据行：首列是序号。**只有长得像数据行却解析失败才计 dropped** ——
        # 口径说明/分隔线那几行本来就不是表格行，算进 dropped 会把
        # 「解析器坏了」和「这行不是数据」混成一个数，告警就没人看了。
        if cur_spec is None or not _DATA_ROW_RE.match(line):
            continue
        parsed = _cells(line, cur_spec)
        if parsed is None:
            dropped += 1
            continue
        cells, trailing = parsed
        sym = _code(cells[1])
        if sym is None:
            dropped += 1
            continue
        row: dict[str, Any] = {"symbol": sym, "name": cells[2].strip()}
        for name, cell in zip(cur_cols, cells, strict=True):
            if name in ("#", "代码", "名称"):
                continue
            row[name] = cell.strip()
        row["marks"] = trailing
        cur_rows.append(row)

    flush()
    if not regions:
        return None
    return PanelSnapshot(date=date, time=time, regions=tuple(regions), dropped=dropped)


# ── 主板连板启动区（`◆` 区块，2026-12-24 重适配；2026-12-25 移除主力异动子段）──
#
# 该区不是表格，而是 `mainboard_launch_watch.format_terminal_block()` 手工拼的：
#
#     ◆ 主板连板启动 · 10:31:05 | 样本 画像池 350 只 · 命中 90 只 · 首板 3 …
#       — 首板启动（今日首板·画像匹配）
#         1. SZ002242 九阳股份 10.33 +10.01% | [B 涨停后回调] 首板·换手板·可买·前20日+12.7%…
#       — 待启动（画像匹配·今日未拉升）
#         1. SH600410 华胜天成 20.10 +4.98% | [C 深度调整] 待启动·前20日… · 启动画像池 · 人气 …
#       <note() 口径行>
#       形态分布 B 涨停后回调×5 E 假破位反包×1 …
#
# 列宽切格那套解不了 ⇒ 按行形态解析（与 `≡` 区同一思路）。
#
# ⚠ 面板**每轮整份覆盖**，故这里拿到的是**最近一轮**，不是全天累计。命中 0 时块里只有
#   首行 + 形态分布，必须能区分「块在、命中 0」与「块根本不在」（后者=扫描器没跑或
#   `RTS_MB_LAUNCH=0`）—— 前者是「今天没有启动点」，后者是「这层没在工作」。
_MBL_REGION_RE = re.compile(
    r"^\s*◆\s*主板连板启动(?:\s*·\s*主力异动)?\s*(?:·\s*(?P<time>\d{2}:\d{2}:\d{2}))?\s*\|?(?P<head>.*)$"
)
_MBL_STAGE_RE = re.compile(r"^\s*—\s*(?P<stage>首板启动|连板观察|已拉升|待启动|行情未就绪)")
_MBL_STAGE_MAP = {
    "首板启动": "首板",
    "连板观察": "连板",
    "已拉升": "拉升",
    "待启动": "待启动",
    "行情未就绪": "行情未就绪",
}
_MBL_ROW_RE = re.compile(
    r"^\s*\d{1,3}\.\s+(?P<symbol>(?:SH|SZ|BJ)?\d{6})\s+(?P<name>\S+)\s+"
    r"(?P<price>[\d.]+|—)\s+(?P<pct>[+-]?\d+(?:\.\d+)?%|—%)\s*\|\s*"
    r"\[(?P<form>[^\]]*)\]\s*(?P<profile>.*)$"
)
_MBL_HITS_RE = re.compile(r"命中\s*(\d+)\s*只")
_MBL_CHECKED_RE = re.compile(r"(?:核对|检查|画像池)\s*(\d+)\s*只")

#: 主板块的列（送进提示词的「本区列」，与 `_region_lines` 渲染逐项同序）。
_MBL_COLS: tuple[str, ...] = ("价格", "涨幅", "阶段", "形态", "画像")


@dataclass(frozen=True)
class MblBlock:
    """面板里 `◆ 主板连板启动` 一区的结构化产物（**最近一轮**）。"""

    date: str
    time: str
    checked: int
    """本轮检查过的候选票数（0 = 一只 K 线都没取到，本轮未判定）。"""

    hits: int
    """命中总数（可 > `len(rows)`：终端只展示前 `MBL_TOP_N` 只）。"""

    rows: tuple[dict[str, Any], ...] = ()
    header: str = ""
    note: str = ""
    form_histogram: str = ""

    @property
    def blind(self) -> bool:
        """本轮一只都没判定（K 线全废）—— 与「命中 0 只」不是一回事。"""
        return self.checked == 0

    def snapshot(self) -> PanelSnapshot:
        """→ `PanelSnapshot`（`research` 输入复用既有面板管线，不另写一套）。"""
        regions = (
            (
                PanelRegion(
                    title=f"主板连板启动 — 命中 {self.hits} 只",
                    columns=_MBL_COLS,
                    rows=self.rows,
                    note=self.note,
                ),
            )
            if self.rows
            else ()
        )
        return PanelSnapshot(date=self.date, time=self.time, regions=regions)


def parse_mbl_text(text: str) -> MblBlock | None:
    """面板原文 → 主板连板启动区；没有该块 ⇒ None（调用方据此报「这层没在工作」）。"""
    lines = text.splitlines()
    date = ""
    for line in lines:
        m = _SNAPSHOT_HEAD_RE.match(line.strip())
        if m:
            date = m.group(1)
            break

    for i, line in enumerate(lines):
        m = _MBL_REGION_RE.match(line)
        if not m:
            continue
        header = (m.group("head") or "").strip()
        time = (m.group("time") or "").strip()
        hits_m = _MBL_HITS_RE.search(header)
        checked_m = _MBL_CHECKED_RE.search(header)
        rows: list[dict[str, Any]] = []
        note = ""
        hist = ""
        stage = ""
        for raw in lines[i + 1 :]:
            if raw.strip().startswith("◆"):  # 下一区：停
                break
            st = _MBL_STAGE_RE.match(raw)
            if st:
                stage = _MBL_STAGE_MAP.get(st.group("stage"), st.group("stage"))
                continue
            rm = _MBL_ROW_RE.match(raw)
            if rm:
                rows.append(
                    {
                        "symbol": rm.group("symbol"),
                        "name": rm.group("name"),
                        "价格": rm.group("price"),
                        "涨幅": rm.group("pct"),
                        "阶段": stage or "—",
                        "形态": f"[{rm.group('form')}]",
                        "画像": rm.group("profile").strip(),
                    }
                )
                continue
            s = raw.strip()
            if s.startswith("形态分布 "):
                hist = s
            elif s.startswith("首板="):  # note() 口径原文
                note = s
        return MblBlock(
            date=date,
            time=time,
            # `画像池 N 只`（或旧版块头 `核对 N 只`）= 本轮画像池样本数
            checked=int(checked_m.group(1)) if checked_m else 0,
            hits=int(hits_m.group(1)) if hits_m else 0,
            rows=tuple(rows),
            header=header,
            note=note,
            form_histogram=hist,
        )
    return None


def load_mbl_md() -> tuple[MblBlock | None, str]:
    """按项目单源取面板存档路径 → `(主板块, 路径文案)`（文件不存在 ⇒ `(None, path)`）。"""
    from scanner.panel_md import panel_md_path

    path = panel_md_path()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except EXTERNAL_FAILURES:
        return None, str(path)
    return parse_mbl_text(text), str(path)


def parse_panel_md(path: str | Path) -> PanelSnapshot | None:
    """读 `股票池.md` 并解析。文件不存在/不可读 → None（fail-open，由调用方报）。"""
    p = Path(path)
    try:
        return parse_panel_text(p.read_text(encoding="utf-8"))
    except EXTERNAL_FAILURES:
        return None


def load_panel_md() -> tuple[PanelSnapshot | None, str]:
    """按项目单源取存档路径（`RTS_PANEL_MD_PATH` 优先）→ `(快照, 路径文案)`。

    ⚠ 横截面区（`≡`）在 AI 入口剔除（2026-11-24 用户决策）：面板原文仍会写它，
    但 AI 分析只看 `v1 池选` + `沪深飙升` 三段。这里是 AI 侧唯一读取入口，
    在此过滤即保证所有下游（提示词 / 素材 / 预取特征）都拿不到该区数据。
    """
    from scanner.panel_md import panel_md_path

    path = panel_md_path()
    snap = parse_panel_md(path)
    if snap is not None:
        snap = exclude_regions(snap, ("横截面",))
    return snap, str(path)
