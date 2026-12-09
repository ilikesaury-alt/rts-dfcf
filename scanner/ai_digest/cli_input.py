"""`--symbols / --clipboard / --symbols-file` 的**输入解析**（2026-12-09 拆出）。

从 `__main__.py` 拆出的第一块：只做「用户给的文本 → 规范化代码列表 + 说明行」，
不读库、不出网（除 `_resolve_names` 的 fail-open 报价解名）、不碰提示词与输出。

`__main__.py` re-export 本模块全部公开名字 —— 既有测试 monkeypatch `cli._resolve_names`
等入口继续生效（它们查的是 `__main__` 模块全局，而 CLI 编排仍直接调这些名字）。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from scanner.terminal_copy import PANEL_ROW_RE
from scanner.utils import EXTERNAL_FAILURES

#: 自选清单单只代码的形状：可选 SZ/SH 前缀 + 6 位数字。
_SYMBOL_RE = re.compile(r"^(SZ|SH)?(\d{6})$")

#: 自由文本里抽代码（剪贴板/文件/粘贴板）：可选 SZ/SH 前缀 + 6 位数字。
#: ⚠ 不带前缀时只认 30/00/60/68 开头 —— 否则日期（202611）、涨跌幅（6.4400）
#:   之类会被当成代码抽出来。
_CODE_RE = re.compile(r"(?<!\d)(?:(SZ|SH)\s*)?(\d{6})(?!\d)", re.I)

#: 单次调研的代码上限。
#: ⚠ 以前是 20 —— 那是**单次工具调用的入参上限**（报价/资金流工具一次最多 20 个），
#:   被误当成「整个清单上限」了。而模型本来就能分批调用工具（每次 20 只），
#:   面板三段加起来常常超 20 只 ⇒ 以前直接报错退出，用户根本用不了。
#:   现在放开到 50；真的太多时用 `--limit N` 取面板顺序的前 N 只。
MAX_SYMBOLS = 50


def normalize_user_symbols(text: str) -> list[str]:
    """『300319, sz300666 600519』→ ['SZ300319', 'SZ300666', 'SH600519']。

    裸 6 位码按首位推交易所：30/00 → SZ、60/68 → SH（本系统是沪深主板+创业板口径）；
    带前缀的只校验形状。去重保序，上限 20 只（报价批量接口与提示词都按 20 封顶）。
    """
    tokens = [t for t in re.split(r"[\s,，、;；]+", text or "") if t]
    out: list[str] = []
    for tok in tokens:
        m = _SYMBOL_RE.match(tok.upper())
        if not m:
            raise ValueError(f"看不懂的代码「{tok}」——要 6 位数字，或 SZ/SH 前缀 + 6 位数字")
        prefix, digits = m.groups()
        if prefix is None:
            if digits[0] in "03":
                prefix = "SZ"
            elif digits[0] == "6":
                prefix = "SH"
            else:
                raise ValueError(f"代码「{tok}」不在沪深主板/创业板口径内（30/00/60/68 开头）")
        sym = prefix + digits
        if sym not in out:
            out.append(sym)
    if not out:
        raise ValueError("没解析到任何代码")
    if len(out) > MAX_SYMBOLS:
        raise ValueError(f"一次最多 {MAX_SYMBOLS} 只")
    return out


def extract_symbols_from_text(text: str) -> tuple[list[str], list[str]]:
    """自由文本 → (代码列表, 被跳过的数字串)。

    给剪贴板 / 文件 / 粘贴板用：文本里常混着股票名字、日期、涨跌幅。
    只认 30/00/60/68 开头的 6 位码（或带 SZ/SH 前缀的）—— 否则 `20261104`
    这类日期会被当成代码抽走。其余 6 位数字串记为「跳过」报给用户看。

    ⚠ 完整面板（终端按 `c` 复制的两区原文）走**表格行代码列**专用通道：
    每行除代码外还有成交量/市值等 16 列数字，宽松扫全文会把「300000手」
    误读成 SZ300000。识别到 `# / 代码 / 名称` 列序的行时只读代码列，
    区内其它数字既不当代码也不报「跳过」（否则每行都是噪声）。
    """
    out: list[str] = []
    skipped: list[str] = []

    def _take(m: re.Match[str]) -> None:
        prefix, digits = m.group(1), m.group(2)
        if prefix:
            sym = prefix.upper() + digits
        elif digits[0] in "03":
            sym = "SZ" + digits
        elif digits[0] == "6":
            sym = "SH" + digits
        else:
            skipped.append(digits)
            return
        if sym not in out:
            out.append(sym)

    panel_codes = [m.group(1) for line in (text or "").splitlines() if (m := PANEL_ROW_RE.match(line))]
    if panel_codes:
        for code in panel_codes:
            cm = _CODE_RE.fullmatch(code)
            if cm:
                _take(cm)
            else:
                skipped.append(code)
        return out, skipped

    for m in _CODE_RE.finditer(text or ""):
        _take(m)
    return out, skipped


def _read_clipboard_text() -> str:
    """读 Windows 剪贴板文本（PowerShell `Get-Clipboard`）。

    ⚠ 走临时文件而不是管道：PowerShell 重定向到管道时用控制台代码页编码，
    中文名单会乱码；让 PS 自己写 UTF-8 文件最稳。非 Windows / 失败 → 空串。
    """
    if sys.platform != "win32":
        return ""
    with tempfile.TemporaryDirectory() as td:
        out_path = os.path.join(td, "clip.txt")
        ps = f"$t = Get-Clipboard -Raw; [IO.File]::WriteAllText('{out_path}', [string]$t, [Text.Encoding]::UTF8)"
        try:
            # noqa 组：命令是我们写死的固定串（剪贴板文本不进命令行，走临时文件传递），
            # 不存在不可信输入；Windows 上 powershell 必在 PATH。
            subprocess.run(  # noqa: S603
                ["powershell", "-NoProfile", "-Command", ps],  # noqa: S607
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        try:
            return Path(out_path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""


def _read_text_file(path: str) -> str:
    """读清单文件（UTF-8 优先，GBK 兼底）。读不到 → 抛 `OSError` 给调用方报。"""
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return Path(path).read_text(encoding="gbk", errors="ignore")


def _interactive_symbols() -> tuple[list[str], list[str]]:
    """交互粘贴：多行输入，空行（或 EOF）结束。"""
    print("粘贴或输入股票代码（逗号/空格/换行分隔；空行或 Ctrl-D 结束）：")
    chunks: list[str] = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            break
        chunks.append(line)
    if not chunks:
        return [], []
    return extract_symbols_from_text(" ".join(chunks))


def _resolve_input_symbols(args: argparse.Namespace) -> tuple[list[str], list[str]]:
    """按来源解析用户清单 → (代码列表, 说明行)。

    来源优先级：`--symbols-file` > `--clipboard` > `--symbols`（有值=严格解析；
    无值=交互粘贴）。代码来自剪贴板/文件/粘贴板时用宽松抽码（容忍名字/日期混在里面）。
    """
    if getattr(args, "symbols_file", None):
        text = _read_text_file(args.symbols_file)
        syms, skipped = extract_symbols_from_text(text)
        return syms, [f"清单文件 {args.symbols_file}", *_skip_note(skipped)]
    if getattr(args, "clipboard", False):
        text = _read_clipboard_text()
        if not text.strip():
            raise ValueError("读不到剪贴板文本（剪贴板为空，或不在 Windows 上）")
        syms, skipped = extract_symbols_from_text(text)
        return syms, ["剪贴板", *_skip_note(skipped)]
    if args.symbols is None:
        raise ValueError("没给清单（用 --symbols / --clipboard / --symbols-file）")
    if args.symbols == "":
        syms, skipped = _interactive_symbols()
        return syms, ["交互输入", *_skip_note(skipped)]
    return normalize_user_symbols(args.symbols), []


def _skip_note(skipped: list[str]) -> list[str]:
    """被跳过的数字串说明（让人知道「为什么少了几个」）。"""
    if not skipped:
        return []
    head = "、".join(skipped[:8])
    more = f"…共 {len(skipped)} 个" if len(skipped) > 8 else ""
    return [f"跳过 {len(skipped)} 个非 A 股 6 位数字串（{head}{more}）"]


def _resolve_names(symbols: list[str]) -> dict[str, str]:
    """雪球批量报价解名字。fail-open：拿不到就用代码本身（不挡调研）。"""
    try:
        from scanner.api import fetch_hot_quotes_batch, make_session

        quotes = fetch_hot_quotes_batch(make_session(), symbols)
        return {s: str((quotes.get(s) or {}).get("name") or s) for s in symbols}
    except EXTERNAL_FAILURES:
        return {s: s for s in symbols}


__all__ = [
    "MAX_SYMBOLS",
    "extract_symbols_from_text",
    "normalize_user_symbols",
    "_interactive_symbols",
    "_read_clipboard_text",
    "_read_text_file",
    "_resolve_input_symbols",
    "_resolve_names",
    "_skip_note",
]
