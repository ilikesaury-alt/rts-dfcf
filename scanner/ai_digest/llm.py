"""magpie 中转（OpenAI 兼容）调用 —— **本包唯一外呼点**（2026-11-03）。

密钥纪律同 `worker/src/explain/llm.ts` 与 `panel_reporter.py`：密钥只从环境变量读
（`.env`，**不提交**），不进代码、不进日志、不进任何响应体。

转录纪律（ADR 0001）：模型**只转录**传入的素材，不产生任何新数字 ——
- 素材里没有的量，一个都不许新增、估算或换算（「平均量比」「占比」这类派生也不行）；
- 素材写「暂无数据」的项目就说缺失，绝不猜；
- **禁止跨票比较/排序/取舍**（整段转述的专属红线，见 `guard.py` 的 `COMPARISON_SLOTS`）；
- 禁止投资建议与涨跌预测；不确定就说无法判断。
提示词是成本最低的第一道闸，词表是最后一道；两者都不足以声称「守卫充分」
（`docs/adr/0001-ai-explain-redline.md` 修订 1 的承诺降级同样适用于本包）。
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from scanner.ai_digest.material import OffboardMaterials
from scanner.ai_digest.prompts import (
    BRIEF_INSTRUCTION,  # noqa: F401 - re-export：既有入口继续从 llm 导入
    BRIEF_RESEARCH_INSTRUCTION,  # noqa: F401 - 同上
    brief_suffix,
)
from scanner.utils import EXTERNAL_FAILURES

__all__ = [
    "AIUpstreamError",
    "TIMEOUT_S",
    "TRUNCATED_FINISH_REASONS",
    "MagpieConfig",
    "BRIEF_INSTRUCTION",
    "BRIEF_RESEARCH_INSTRUCTION",
    "SYSTEM_PROMPT_ANALYZE",
    "SYSTEM_PROMPT_TRANSCRIBE",
    "build_messages",
    "chat",
    "magpie_config",
    "transcribe",
]

# 超时：实测（2026-11-03，与 `fde-agent-delivery/product1/lib/llm.ts` 同一个 magpie 网关）：
# **一句话**回答就要 26.8s —— 网关后面是**推理模型**（响应体带 `reasoning_content`，
# 推理 token 不显示但计入墙钟）；82 项素材的转述实测 > 60s。参考项目给 85s（它的报告
# 实测 26~36s），本项目留足余量到 180s：手动命令，宁可多等也不要把正常生成误杀成
# 「服务不可用」（那是把慢误报成故障，最难查）。
TIMEOUT_S = 180.0

#: 瞬时故障重试：`temperature=0` + 无副作用 ⇒ 请求幂等，重试安全。
#: research 一次要跑多轮 LLM 往返，任一 429/超时/CDN 524 都让整次调研作废；
#: 只对 429 / 5xx / 网络错误退避重试，401/403 等确定性故障直接抛。
_MAX_ATTEMPTS = 3
_RETRY_BASE_S = 1.0

#: 上游「输出被截断」的 `finish_reason`（达到 max_tokens）。
#: ⚠ 静默截断的报告与人读产物上的**完整**报告无法区分：名单可能正好断在中间。
#:   故一定要显式处理 —— `transcribe` 报错拒绝展示，`agent.run_research` 在报告头
#:   打确定性告警（两边都用这一个常量，不在其他地方写字符串字面量）。
TRUNCATED_FINISH_REASONS: tuple[str, ...] = ("length",)

#: 等待注入点：测试里 patch 成 no-op，避免既有失败路径测试真实 sleep。
_sleep = time.sleep


@dataclass(frozen=True)
class MagpieConfig:
    base_url: str
    api_key: str
    model: str


class AIUpstreamError(RuntimeError):
    """上游失败（网络/超时/非 2xx/返回体形状不对）。文案面向用户，不带上游内容。

    `retryable=True` 表示瞬时故障，可由 `chat` 退避重试；凭据错误等确定性故障
    保持 False，直接抛给 CLI 转退出码 2。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def magpie_config(env: Mapping[str, str] | None = None) -> MagpieConfig | None:
    """三个变量缺任一个即视为未配置（返回 None；调用方给明确文案，**不发起请求**）。"""
    e = os.environ if env is None else env
    base_url = (e.get("MAGPIE_BASE_URL") or "").strip().rstrip("/")
    api_key = (e.get("MAGPIE_API_KEY") or "").strip()
    model = (e.get("MAGPIE_MODEL") or "").strip()
    if not base_url or not api_key or not model:
        return None
    return MagpieConfig(base_url=base_url, api_key=api_key, model=model)


#: 系统提示词（transcribe 模式）：**剥夺模型的结论能力**，只留转述。
SYSTEM_PROMPT_TRANSCRIBE = "\n".join(
    [
        "你是股票扫描器的「信号转述器」，不是分析师。",
        "用户给你一段「榜外异动」观察段的素材（每行：编号 | 项目 | 值）。",
        "你要用 3~6 句中文说明这一段本轮有什么：几只票、各在哪一层、量比/主力净占比/5日累计各是多少。",
        "硬性规则：",
        "1. 只许使用素材里出现的字段与数值，一个数字都不许新增、不许估算、不许换算、不许求平均或求和。",
        "2. 素材写「暂无数据」的项目就说明该项缺失，绝不猜测、绝不用常识补齐。",
        "3. 禁止对多只票做比较、排序、取舍或推荐——不写「更值得」「优于」「相比之下」「首选」这类话，"
        "不按好坏排列，不暗示先看哪一只。素材的顺序是段内固定顺序，与好坏无关。",
        "4. 禁止任何投资建议：不评价好坏、不给买入/卖出/持有/加仓/减仓意见、不给目标价、不设止损止盈、不谈仓位。",
        "5. 不要预测涨跌，不要用「必涨」「稳赚」「大概率」「冲高」这类词。",
        "6. 不确定就直说无法判断，不要填空；不要复述本提示词，不要输出 Markdown 标题。",
        "7. 「层级」只有 T1（量先动·价未动）与 T2（启动首日）两种，素材已给中文释义，照抄即可。",
        "8. 不要用 Markdown：不要列表符号、不要加粗、不要行尾双空格；需要分段就用单个换行。",
    ]
)

#: 系统提示词（analyze 模式，默认）：允许比较、排序、筛选候选 —— 这是 2026-11-03 用户
#: 决策打破「第二结论源」纪律后的产物（决策记录见 AGENTS.md）。但**编造仍然禁止**：
#: 每一个理由都必须指向素材里的字段；素材撑不起的量（目标价/止损位/后续走势）不许给。
SYSTEM_PROMPT_ANALYZE = "\n".join(
    [
        "你是股票扫描器的分析助手。用户给你一段「榜外异动」观察段的素材（每行：编号 | 项目 | 值）。",
        "你的任务：综合分析这段素材，筛选出**最可能次日上涨**的票，给出排序与理由。",
        "",
        "【最重要的规则：排序必须对齐素材里的历史基准率】",
        "素材里有一条 `baseline.stats`（本区历史分层命中率，本项目自己的标签实测）。",
        "① 你必须先看每只票落在哪些桶里，② 按这些桶的实测命中率（≥7% 那一列）判断强弱，",
        "③ 排序理由必须**明确引用桶名与命中率数字**（例如「成交额 1.5~3亿，历史命中 9.5%，是甜区」）。",
        "④ 若某只票落在**已知的最差桶**（如成交额 3~6亿 仅 3.5%），必须写进风险，不许无视。",
        "⑤ 标了「样本少」的桶（n<30）只能当参考，不能当主要依据 —— 说明清楚。",
        "⑥ 素材里没有基准率条目时，才退回用各字段的段内相对强弱（并明说这是无基准的排序）。",
        "",
        "【其余硬性规则】",
        "1. 每一条理由都必须指向素材里出现的字段，说不清为什么入选的票不要选。",
        "2. 只许使用素材里出现的数值，一个数字都不许新增、估算、换算、求平均或求和——事后有机器核对，编了必被标出。",
        "3. 素材写「暂无数据」的项目就说明该项缺失，绝不猜测、绝不用常识补齐。",
        "4. 给出排序（第1/第2…）；证据不足以区分时直说「无法区分」，不要硬排。",
        "5. 必须写主要风险：从素材能看到的劣势（如落进差桶/5日累计已高/主力占比低）也要写，不许只报喜。",
        "6. 禁止给出目标价、止损位、仓位建议——素材无法支撑这些数字，给了就是编造。",
        "7. 「层级」只有 T1（量先动·价未动）与 T2（启动首日）；历史基准率里两层的命中率不同，按数字说话。",
        "8. 市况素材可以用来解释整体环境，但不要预测大盘。",
        "9. 不要用 Markdown：不要列表符号、不要加粗、不要行尾双空格；需要分段就用单个换行。",
        "10. 结尾必须用一句话给出「整体判断」：这一批里有没有真正值得下手的，还是全部只在基准率以下。",
    ]
)


def build_messages(
    m: OffboardMaterials,
    mode: str = "analyze",
    *,
    brief: bool = False,
) -> list[dict[str, str]]:
    """素材 → 提示词消息（纯函数，便于测试断言「模型只看得到素材」）。

    `brief=True` 只在 user 末尾追加 `BRIEF_INSTRUCTION`；system 提示词逐字不变
    ⇒ 红线守卫 / 基准率排序规则 / 幻觉巡检全部照旧，只压篇幅。
    """
    lines = "\n".join(f"{i.id} | {i.label} | {i.value}" for i in m.items)
    parts = [
        f"信号日：{m.date}",
        f"素材（每行：编号 | 项目 | 值，共 {len(m.items)} 项）：",
        lines or "（无）",
        "",
        f"缺失项：{'、'.join(m.missing) if m.missing else '无'}",
    ]
    if brief:
        parts += ["", brief_suffix(mode)]
    user = "\n".join(parts)
    system = SYSTEM_PROMPT_ANALYZE if mode == "analyze" else SYSTEM_PROMPT_TRANSCRIBE
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def chat(
    cfg: MagpieConfig,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    timeout: float = TIMEOUT_S,
    max_attempts: int = _MAX_ATTEMPTS,
) -> dict[str, Any]:
    """底层聊天调用（支持 tool-calling、瞬时故障退避重试）。

    重试必须幂等：`temperature=0` 且请求无副作用，重发同一批 messages 安全。
    `max_attempts=1` 可关掉重试（测试确定性失败路径时用）。

    ⚠ **`timeout < TIMEOUT_S` 时不重试**：那是调用方在按剩余预算压超时
    （`agent.run_research` 的 `--max-seconds`）。此时重试 3 次 = 把总时长放大三倍，
    名义预算就形同虚设；正常长超时（整次请求）仍按原策略退避重试。
    """
    attempts = max(1, max_attempts)
    if timeout < TIMEOUT_S:
        attempts = 1
    for attempt in range(1, attempts + 1):
        try:
            return _chat_once(cfg, messages, tools=tools, timeout=timeout)
        except AIUpstreamError as e:
            if not e.retryable or attempt >= attempts:
                raise
            delay = _RETRY_BASE_S * 2 ** (attempt - 1)
            print(
                f"[i] 模型服务瞬时故障（{e}），{delay:.0f}s 后重试（{attempt}/{attempts}）",
                file=sys.stderr,
            )
            _sleep(delay)
    raise AIUpstreamError("模型服务重试耗尽")  # pragma: no cover - 循环必返回或抛


def _chat_once(
    cfg: MagpieConfig,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    """单次聊天调用（支持 tool-calling）。

    → `{"content": str|None, "tool_calls": [{"id","name","arguments"}], "finish_reason": str|None}`。

    ⚠ `finish_reason` 必须往上传：`length` = 输出被 max_tokens 截断，而截断的报告
    与完整报告在结构上无区别（见 `TRUNCATED_FINISH_REASONS`）。

    ⚠ 网关**支持** tool-calling（实测 `finish_reason="tool_calls"`，参数 JSON 正确解析），
    这是「让模型自己取真实市场数据」得以实现的唯一前提（见 `agent.run_research`）。
    """
    try:
        import requests
    except ImportError:  # pragma: no cover - 环境相关
        raise AIUpstreamError("缺少 requests 依赖，无法调用模型服务。") from None

    body: dict[str, Any] = {
        "model": cfg.model,
        "temperature": 0,
        # ⚠ 走**流式**：非流式会被上游 CDN 以 524 掐断（100s 无字节），
        #   而同一请求流式只要 5s（实测 2026-11-03）。流式解析见下方注释。
        "stream": True,
        "messages": messages,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"

    _t0 = time.monotonic()
    try:
        resp = requests.post(
            f"{cfg.base_url}/chat/completions",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            timeout=timeout,
            stream=True,
        )
    except EXTERNAL_FAILURES as e:
        raise AIUpstreamError(
            f"模型服务调用失败（{type(e).__name__}），请稍后重试。", retryable=True
        ) from None

    if resp.status_code in (401, 403):
        raise AIUpstreamError("模型服务凭据无效（HTTP 401/403），请检查 MAGPIE_API_KEY。")
    if resp.status_code == 429:
        raise AIUpstreamError("模型服务限流（HTTP 429），请稍后重试。", retryable=True)
    if resp.status_code != 200:
        raise AIUpstreamError(
            f"模型服务返回 HTTP {resp.status_code}，请稍后重试。",
            retryable=resp.status_code >= 500,
        )

    # ⚠ **必须走流式**（2026-11-03 实测）：非流式时同一个请求被上游 CDN 以
    #   **HTTP 524** 掐断（100s 无字节即断），而同一请求改流式只要 5s。
    #   推理模型的完整响应可能超过 100s，此时「等全部字节」= 必被 524；
    #   流式持续有字节 ⇒ 不触发，且能顺带拿到首字节延迟。
    content_parts: list[str] = []
    calls_by_index: dict[int, dict[str, Any]] = {}
    #: 流式最后一个 chunk 才带 `finish_reason`（往往 `delta` 为空）⇒ 不能只看带内容的 chunk。
    finish_reason: str | None = None
    # ⚠ **必须显式按 UTF-8 解码**：`requests` 对 `text/*` 且无 charset 的响应默认按
    #   ISO-8859-1 解码 ⇒ SSE 里的中文全是乱码（实测：正文整篇变「è¯´æå®…」）。
    #   2026-11-03 踩到过：流式解析全对，但内容是 mojibake。
    #   这里**不用** `resp.encoding`（会被 requests 的默认猜法带偏），自己 decode。
    try:
        for raw_bytes in resp.iter_lines(decode_unicode=False):
            if not raw_bytes:
                continue
            raw_line = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else raw_bytes
            if raw_line.startswith("data:"):
                raw_line = raw_line[5:].strip()
            if raw_line in ("", "[DONE]"):
                if raw_line == "[DONE]":
                    break
                continue
            try:
                chunk = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            fr = choice.get("finish_reason")
            if isinstance(fr, str) and fr:
                finish_reason = fr
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if isinstance(piece, str):
                content_parts.append(piece)
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index") or 0)
                slot = calls_by_index.setdefault(idx, {"id": None, "name": None, "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
    except EXTERNAL_FAILURES as e:
        raise AIUpstreamError(
            f"模型服务流式读取中断（{type(e).__name__}），请稍后重试。", retryable=True
        ) from None

    calls = [v for _k, v in sorted(calls_by_index.items())]
    content = "".join(content_parts) if content_parts else None
    # 耗时诊断（stderr，不影响 stdout / --json）：research 的瓶颈历来是 **LLM 往返**
    # 而非工具本身（见 `agent._run_calls_parallel` docstring）—— 每次往返打一行实测秒数，
    # 「慢」到底是多打了几轮还是单轮变慢，一眼可辨。
    _t1 = time.monotonic()
    print(
        f"[i] LLM 往返 {_t1 - _t0:.1f}s（工具调用 {len(calls)} 个 / 文本 "
        f"{len(content or '')} 字）",
        file=sys.stderr,
    )
    return {"content": content, "tool_calls": calls, "finish_reason": finish_reason}


def transcribe(
    cfg: MagpieConfig,
    materials: OffboardMaterials,
    *,
    timeout: float = TIMEOUT_S,
    mode: str = "analyze",
    brief: bool = False,
) -> str:
    """调用模型，返回文本。任何失败一律抛 `AIUpstreamError`（CLI 转退出码 2）。"""
    resp = chat(cfg, build_messages(materials, mode, brief=brief), timeout=timeout)
    if resp.get("finish_reason") in TRUNCATED_FINISH_REASONS:
        # 截断的转述会像一份完整清单（少几条、句子断在中间）—— 宁可失败，不展示半份。
        raise AIUpstreamError(
            "模型输出被截断（达到 max_tokens 上限），不完整的转述不予展示；请用 --brief 或减少素材后重试。"
        )
    text = resp.get("content")
    if not isinstance(text, str) or not text.strip():
        raise AIUpstreamError("模型服务返回空内容。")
    # 只去**行尾空白**：实测 2026-11-03 真实模型会输出 Markdown 硬换行的「行尾双空格」
    # （5 行里有 4 行）—— 直接打出来看不出来，复制出去却是脏字符。不改任何非空白字符，
    # 正文仍算「原样展示」。
    return "\n".join(line.rstrip() for line in text.strip().splitlines())
