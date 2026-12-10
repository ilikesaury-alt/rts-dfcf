"""ADR 0002（L1/L2 分层）的文档守卫（2026-12-10）。

为什么守文档：L2（research）的「红线不生效」是**有意例外**，不能只活在代码里 ——
一旦 ADR 被删/被改写成「L2 也过红线」，下一任维护者会把默认模式当安全默认。
同理，ADR 0001 必须保持「只转录」，不能与 0002 互相覆盖。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADR2 = ROOT / "docs" / "adr" / "0002-ai-research-decision-layer.md"
ADR1 = ROOT / "docs" / "adr" / "0001-ai-explain-redline.md"


def test_adr_0002_exists_and_states_the_split() -> None:
    text = ADR2.read_text(encoding="utf-8")
    for token in ("L1", "L2", "research", "transcribe", "行动三分组"):
        assert token in text, f"ADR 0002 缺关键要素：{token}"


def test_adr_0002_keeps_the_honest_non_guarantees() -> None:
    """四类非保证必须写死在 ADR 里，否则「守卫充分」的说法会回流。"""
    text = ADR2.read_text(encoding="utf-8")
    assert "红线词表在 L2 不生效" in text
    assert "不是充分守卫" in text or "不是「守卫充分」" in text
    assert "as-of" in text and "前视" in text
    assert "只统计" in text and "不给结论" in text
    assert "何时必须重开此 ADR" in text


def test_adr_0001_still_covers_transcribe_only() -> None:
    """0001 的承诺（只转录）不得被 0002 悄悄扩大。"""
    text = ADR1.read_text(encoding="utf-8")
    assert "LLM 不产生任何数字与判断" in text
    assert "只转录" in text or "只转述" in text


def test_package_docstring_links_both_adrs() -> None:
    """包文档必须同时指向两层，否则只改一处就会留下「只转述」的旧叙事。"""
    import scanner.ai_digest as pkg

    doc = pkg.__doc__ or ""
    assert "0001" in doc and "0002" in doc, doc[:200]
    assert "L1" in doc and "L2" in doc, doc[:200]
