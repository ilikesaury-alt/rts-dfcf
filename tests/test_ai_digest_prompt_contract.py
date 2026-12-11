"""提示词契约守卫（2026-12-10）。

三件事：
① `--brief` 只有 `prompts.brief_suffix` 一个入口（research 拼两段，其余一段）；
② 跨模式共用纪律（只用证据 / 缺项说缺 / 禁目标价 / 禁 Markdown）在每个模式都出现；
③ 行动分组只给 research —— analyze/transcribe 的红线恰好禁止排序取舍，
   把分组要求塞进它们会变成「同一条纪律既是要求又是禁令」。
"""

from __future__ import annotations

from scanner.ai_digest import agent, llm
from scanner.ai_digest.prompts import (
    BRIEF_INSTRUCTION,
    BRIEF_RESEARCH_INSTRUCTION,
    SHARED_RULES,
    brief_suffix,
)

MODES = {
    "research": agent.RESEARCH_SYSTEM_PROMPT,
    "analyze": llm.SYSTEM_PROMPT_ANALYZE,
    "transcribe": llm.SYSTEM_PROMPT_TRANSCRIBE,
}


def test_shared_rules_present_in_every_mode() -> None:
    """共用纪律不丢：哪个模式漏一条，守卫直接指名。"""
    for mode, prompt in MODES.items():
        for rule, tokens in SHARED_RULES.items():
            assert any(t in prompt for t in tokens), f"{mode} 缺「{rule}」"


def test_action_groups_only_belong_to_research() -> None:
    assert "现在能买" in agent.RESEARCH_SYSTEM_PROMPT
    assert "现在能买" in BRIEF_RESEARCH_INSTRUCTION
    # analyze / transcribe 过红线：不得出现行动分组（否则「要求」与「禁令」冲突）。
    assert "现在能买" not in llm.SYSTEM_PROMPT_ANALYZE
    assert "现在能买" not in llm.SYSTEM_PROMPT_TRANSCRIBE
    assert "现在能买" not in BRIEF_INSTRUCTION


def test_brief_suffix_is_the_only_entry() -> None:
    assert brief_suffix("analyze") == BRIEF_INSTRUCTION
    assert brief_suffix("transcribe") == BRIEF_INSTRUCTION
    research = brief_suffix("research")
    assert research.startswith(BRIEF_INSTRUCTION)
    assert BRIEF_RESEARCH_INSTRUCTION in research
    # 确定性：同参数必须同文本（否则归档跟模型收到的会漂移）。
    assert brief_suffix("research") == research


def test_llm_reexports_are_the_same_objects() -> None:
    """既有入口 `from scanner.ai_digest.llm import BRIEF_*` 必须仍可用且同源。"""
    assert llm.BRIEF_INSTRUCTION is BRIEF_INSTRUCTION
    assert llm.BRIEF_RESEARCH_INSTRUCTION is BRIEF_RESEARCH_INSTRUCTION


def test_research_brief_uses_the_single_suffix() -> None:
    briefed = agent.build_research_prompt([], "内置样例", brief=True)
    plain = agent.build_research_prompt([], "内置样例", brief=False)
    assert BRIEF_RESEARCH_INSTRUCTION in briefed and BRIEF_INSTRUCTION in briefed
    assert BRIEF_INSTRUCTION not in plain
    summary = agent.build_summary_messages("候选清单", "", brief=True)[1]["content"]
    assert BRIEF_RESEARCH_INSTRUCTION in summary


def test_research_report_format_requires_the_code() -> None:
    """每票必须以 6 位代码开头 —— 决策账本（`decisions.parse_decisions`）按代码入账。

    实测（2026-12-11 真跑）：模型把三只票全写成「七彩化学：…」不带代码 ⇒
    `decision_audit` 报「未覆盖 3」、对账脚本记 0 只票。两个出报告的地方（调研阶段直出
    与总结器）都要写死这条。
    """
    for prompt in (agent.RESEARCH_SYSTEM_PROMPT, agent.SUMMARY_SYSTEM_PROMPT):
        assert "6 位代码" in prompt
