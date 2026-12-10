"""报告输出 / 归档编排（2026-12-09 从 `__main__.py` 拆出）。

只做「模型文本 → 终端/JSON 出口 + `logs/ai_digest/` 档案」，不读库、不取数、不拼提示词。
归档刻意不接收任何**本轮绩效字段**（`ArchivePayload` 没有 `next_day_pct` 之类的槽位），
但 `materials` 是模型当时看到的原文，可能含**历史标签**（如「系统史」的次日涨幅）——
那是当时可见的历史记录（as-of），不是本轮信号的绩效；两者不可混读。
`__main__.py` re-export 全部名字，CLI 编排与测试入口路径不变。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from scanner.ai_digest.archive import RULE as _RULE
from scanner.ai_digest.archive import (
    ArchivePayload,
    render_archive,
    write_archive,
)
from scanner.config import now_beijing

#: 每种模式的标签（命令侧保证，**不是模型给的**）。
LABELS = {
    "research": "AI 市场调研 · 模型自行查真实数据后的判断 · 含主观成分，不构成投资建议",
    "analyze": "AI 综合分析 · 含模型主观判断 · 非系统结论，不构成投资建议",
    "transcribe": "仅解读，非投资建议",
}


def _unverified_note(unverified: list[str]) -> str:
    """幻觉巡检未通过时的用户可见文案（**单源**：三处出口逐字一致）。

    为什么要写这么细：这个告警有两类正当来源，不说清就会变成噪声 ——
    ① **模型自己做的算术**（把工具给的几个数相加/相减，如「此前 4 日合计 721 万」）；
    ② **概括四舍五入**（把 33.35 写成 33.4）。两者都不是编造。
    真正的编造是第三个特征：**基准里根本没有那个量级**。

    ⚠ 刻意**不**为 ① 做自动豁免（2026-11-11 实测）：判定「这个数 = 某几项之和」需要
    0.1% 容差才认得出 721（实际和 721.50，差 0.069%），而该容差下**真编造数字的
    误放率达 53.8%**（逐行组合枚举，400 个随机编造数实测）—— 守卫会从「偶尔误报」
    退化成「基本不设防」。宁可偶尔误报一次让人扫一眼，也不能把闸门焊死。
    """
    return (
        f"[!] 幻觉巡检：以下数字在基准里找不到（{chr(12289).join(unverified)}）。\n"
        "    常见无害情形：模型自己把几个数相加/相减（如「前几项合计」），或四舍五入；\n"
        "    需要警惕的是：这些数字在证据里**根本没有对应量级**时，即为编造。\n"
        "    核对方式：上面报告里凡出现这些数字的句子，回到「模型自己查了这些」的工具输出里找一眼。"
    )


def _save_report(
    out_path: str,
    symbols: list[str],
    names: dict[str, str],
    result: Any,
    unverified: list[str],
) -> None:
    """报告落盘（纯文本，同终端内容去掉 ANSI；不进库、不进飞书）。"""
    lines = [
        _RULE,
        "自选清单 · AI 调研",
        LABELS["research"],
        _RULE,
        f"清单：{'、'.join(f'{s} {names.get(s, s)}' for s in symbols)}"
        f" · {len(result.tool_calls)} 次工具调用 / {result.rounds} 轮",
        "",
        result.text,
    ]
    if unverified:
        lines += ["", _unverified_note(unverified)]
    if result.tool_calls:
        lines += ["", f"模型查询记录（{result.tool_summary()}）"]
    Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _archive_report(
    args: argparse.Namespace,
    *,
    title: str,
    mode: str,
    source: str,
    source_desc: str,
    model: str,
    total: int,
    shown: int,
    text: str,
    unverified: list[str],
    tool_summary: str = "",
    redlined: bool = False,
    materials: str = "",
) -> str:
    """渲染归档全文并按开关写盘（返回全文，便于测试与调用方复用）。

    ⚠ 刻意**不接收** `next_day_pct` / 任何**本轮**绩效字段（结构上就没有槽位）：档案只记
    「当时说了什么」，不记「后来涨没涨」。注意 `materials` 是模型实际看到的原文，
    里面可能包含**历史**标签（「系统史」中的次日涨幅，as-of 当时可见）—— 那是历史记录，
    不是本轮结果，不能当成本轮绩效回灌。
    `demo` / `materials` / `no_archive` 时只渲染不写盘（`--out` 仍需这份全文兜底）。

    ⚠ `materials` = **模型实际看到的素材**（2026-11-16）：输入源若是「只保留最近一次
    快照」的文件（`股票池.md`），面板一被下一轮覆盖，那份报告的输入就再也找不回来
    ⇒ 报告成了无法核对的孤本。把素材存进档案 ⇒ 任何时候都能拿同一份输入复算。
    """
    payload = ArchivePayload(
        title=title,
        label=LABELS[mode],
        mode=mode,
        source=source,
        source_desc=source_desc,
        model=model,
        total=total,
        shown=shown,
        text=text,
        generated_at=now_beijing(),
        unverified=tuple(unverified),
        tool_summary=tool_summary,
        redlined=redlined,
        materials=materials,
    )
    body = render_archive(payload)
    skip = getattr(args, "demo", False) or getattr(args, "materials", False) or getattr(args, "no_archive", False)
    if not skip:
        path = write_archive(payload, root=getattr(args, "archive_dir", None), rendered=body)
        if path is None:
            print("[归档] 写盘失败（已跳过；不影响本次报告与退出码）", file=sys.stderr)
        else:
            print(f"[归档] {path}", file=sys.stderr)
    return body


def _force_utf8_stdout() -> None:
    """win32 控制台默认 GBK：输出含 ⚠ / · / ─ 等非 GBK 字符，直接 print 会抛。

    只在本命令 `main()` 里调（不入模块顶层）：测试捕获的 stdout 不应被改写。
    `getattr` 模式同 `scripts/offboard_nextday.py` —— `sys.stdout` 静态类型是 TextIO
    （无 `reconfigure`），运行时的 TextIOWrapper 才有；pythonw 下 stdout 可能为 None。
    stderr 同改：`[i]` 进度行都走 stderr，不改就是一屏乱码。
    """
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


__all__ = [
    "LABELS",
    "_archive_report",
    "_emit",
    "_force_utf8_stdout",
    "_save_report",
    "_unverified_note",
    "_RULE",
]
