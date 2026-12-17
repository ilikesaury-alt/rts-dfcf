"""AI 分析与调研层（`python -m scanner.ai_digest`，**手动触发**，2026-11-03 起）。

三种模式，默认 `research`：
- `research`（默认）：吃终端面板原文（或 `--symbols` 自选清单），模型用工具自查真实
  市场数据，最后按**行动三分组**（现在能买 / 再等等 / 不要碰）给判断。
- `analyze`：只对榜外异动段（B 段）冻结素材，按项目历史分层命中率算账。
- `transcribe`：同素材纯转述 —— 这是 ADR 0001 的原始形态。

硬边界（改前必读）
------------------
1. **输出不落库、不进任何计算路径、不进主循环/飞书**；`research` 的判断是模型主观
   意见，标签如实写「非系统结论」（个人使用的有意例外，决策记录见 AGENTS.md）。
2. **手动触发，不轮询**：主循环 60s 一轮，自动出网会让刷新频率变成计费频率。
3. **红线不是全局的**：`guard.is_redlined` 只在 `transcribe` 生效。`research` 的确定性
   闸只有幻觉巡检（正文数字必须出现在「提示词 + 全部工具输出」基准里）。
   ⇒ 读报告前先确认模式，勿把 research 的输出当纯转述。两层划分与非保证见
   `docs/adr/0002-ai-research-decision-layer.md`（L1 解读层 / L2 决策辅助层）。
4. **巡检基准必须 == 模型实际收到的提示词 + 工具输出**（单源
   `agent.build_research_prompt`）：任何第二处拼装都会漂移，放过模型从未见过的数字。
5. `guard.py` 与 worker 侧 `explain/guard.ts` 是两份实现，词表漂移守卫只改一侧即红。

用法
----
    python -m scanner.ai_digest                   # 默认 research：终端面板 → 行动分组
    python -m scanner.ai_digest --brief           # 一屏
    python -m scanner.ai_digest --materials       # 只打模型实际收到的提示词（零出网）
    python -m scanner.ai_digest --source mbl      # 主板连扳启动点**最近一轮**（读 m033 存档，字段同终端）
    python -m scanner.ai_digest --mode analyze    # B 段按历史基准率算账
    python -m scanner.ai_digest --mode transcribe # B 段纯转述（过全部红线）
    python -m scanner.ai_digest --demo            # 内置样例（零库零网）

凭据：`MAGPIE_BASE_URL` / `MAGPIE_API_KEY` / `MAGPIE_MODEL`（放 `.env`，勿提交）。

退出码：0 成功 / 1 未配置凭据 / 2 上游失败 / 3 触红线（仅 transcribe）/ 4 读库失败 /
5 幻觉巡检发现编造数字。
"""

from __future__ import annotations

# 本包刻意不在 __init__ 里 re-export 子模块：`from .material import ...` 会把
# `scanner.offboard_watch` 拉进来（排序键单源），而只想用 `guard.is_redlined` 的调用方
# 不该为此付这笔导入代价。子模块各自可 import：
#     from scanner.ai_digest.guard import is_redlined
#     from scanner.ai_digest.material import build_materials, render_materials_block
