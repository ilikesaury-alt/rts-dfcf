"""`agent.py` 的三项工程纪律守卫（2026-11-11）。

守的都是「省 LLM 往返」这件事的**行为**，不是实现细节：
① **并行执行**同一轮的多个工具调用（往返次数才是 <60 秒预算里的瓶颈）；
② **软闸**在预算将尽时提醒收敛，而不是让硬闸突然掐断（白花一轮 20~30 秒）；
③ **两阶段**：预算用尽后的收尾走独立总结器（上下文小、报告聚焦），
且**不额外增加调用次数**。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.ai_digest import agent as agent_mod
from scanner.ai_digest.agent import (
    SUMMARY_SYSTEM_PROMPT,
    build_summary_messages,
    run_research,
)
from scanner.ai_digest.llm import MagpieConfig
from scanner.ai_digest.research import ResearchContext, ToolSpec

CFG = MagpieConfig("https://x/v1", "k", "m")


def _ctx(path=None):
    conn = sqlite3.connect(":memory:")
    ctx = ResearchContext(conn=conn)
    return conn, ctx


# ── ① 并行执行 ────────────────────────────────────────────────────────────────


def _slow_tool(name: str, sleep: float, calls: list[str]) -> ToolSpec:
    def handler(args, ctx):
        import time

        time.sleep(sleep)
        calls.append(name)
        return f"{name} ok"

    return ToolSpec(name=name, description=name, parameters={"type": "object", "properties": {}}, handler=handler)


def test_parallel_execution_overlaps_slow_tools():
    """3 个各睡 0.4s 的工具并行跑应远快于串行 1.2s。"""
    import time

    calls: list[str] = []
    tools = [_slow_tool(f"t{i}", 0.4, calls) for i in range(3)]
    # ⚠ 并行只在**文件库**上启用（`:memory:` 反查不到路径）。这里用临时文件库。
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "t.db"
        f.write_bytes(b"")
        c2 = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
        ctx = ResearchContext(conn=c2)
        assert ctx.can_parallelize(), "文件库应支持并行"
        t0 = time.time()
        out = agent_mod._run_calls_parallel([(t, {}) for t in tools], ctx)
        dt = time.time() - t0
        c2.close()
    assert len(out) == 3 and all("ok" in o for o in out)
    assert dt < 1.0, f"并行应明显快于串行 1.2s，实测 {dt:.2f}s"


def test_parallel_falls_back_to_serial_for_memory_db():
    """:memory: 拿不到路径 ⇒ 不硬闯，退回串行且结果不变。"""
    conn, ctx = _ctx()
    try:
        assert not ctx.can_parallelize()
        calls: list[str] = []
        tools = [_slow_tool(f"m{i}", 0.0, calls) for i in range(3)]
        out = agent_mod._run_calls_parallel([(t, {}) for t in tools], ctx)
        assert out == ["m0 ok", "m1 ok", "m2 ok"]
        assert ctx.conn_for_thread() is conn, "非文件库必须返回原连接"
    finally:
        conn.close()


def test_run_research_executes_all_calls_from_one_round():
    """一轮里模型发出多个调用 ⇒ 全部执行、全部回灌（不能只跑第一个）。"""
    seen: list[list[dict]] = []

    def fake_chat(cfg, messages, tools=None, timeout=None):
        if len(seen) == 0:
            seen.append(list(messages))
            return {
                "content": None,
                "tool_calls": [
                    {"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'},
                    {"id": "b", "name": "get_fund_flow", "arguments": '{"symbols":["SZ300001"]}'},
                ],
            }
        seen.append(list(messages))
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, []), _slow_tool("get_fund_flow", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        res = run_research(CFG, [{"symbol": "SZ300001", "name": "x"}], ctx, tools=tools, summarize=False)
    finally:
        agent_mod.chat = orig
        conn.close()
    assert len(res.tool_calls) == 2, res.tool_calls
    tool_msgs = [m for m in seen[1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 2, "两个调用都要回 tool 消息"
    assert {m["tool_call_id"] for m in tool_msgs} == {"a", "b"}


def test_assistant_turn_replays_tool_calls():
    """assistant 轮次必须带 tool_calls 回放 —— 不带时模型会重复发起同一批查询。"""
    seen: list[list[dict]] = []

    def fake_chat(cfg, messages, tools=None, timeout=None):
        seen.append(list(messages))
        if len(seen) == 1:
            return {
                "content": None,
                "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, summarize=False)
    finally:
        agent_mod.chat = orig
        conn.close()
    assistant = [m for m in seen[1] if m.get("role") == "assistant"]
    assert assistant and assistant[0].get("tool_calls"), "assistant 消息必须回放 tool_calls"
    assert assistant[0]["tool_calls"][0]["function"]["name"] == "get_kline"


# ── ② 软闸 ───────────────────────────────────────────────────────────────────


def test_soft_stop_warns_before_hard_cap():
    """到软闸阈值就注入「请收敛」，且硬闸未触发。"""
    seen: list[list[dict]] = []

    def fake_chat(cfg, messages, tools=None, timeout=None):
        seen.append(list(messages))
        if len(seen) <= 2:  # 前两轮：各要一个工具，把调用数推到软闸之上
            return {
                "content": None,
                "tool_calls": [{"id": f"c{len(seen)}", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        # max_calls=2 ⇒ 软闸阈值 = max(1, int(2*0.7)) = 1 ⇒ 第一次调用后应提醒
        res = run_research(
            CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, max_calls=2, summarize=False, max_rounds=5
        )
    finally:
        agent_mod.chat = orig
        conn.close()
    all_text = "\n".join(str(m.get("content") or "") for msgs in seen for m in msgs)
    assert "请不要再扩大查询范围" in all_text, "软闸提醒未注入"
    assert len(res.tool_calls) <= 2


def test_soft_stop_warns_only_once():
    """软闸只说一次 —— 反复念叨会挤占上下文。"""
    seen: list[list[dict]] = []
    n = {"i": 0}

    def fake_chat(cfg, messages, tools=None, timeout=None):
        seen.append(list(messages))
        n["i"] += 1
        if n["i"] <= 4:
            return {
                "content": None,
                "tool_calls": [{"id": f"c{n['i']}", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        # max_calls=4 ⇒ 软闸阈值 = max(1, int(4*0.7)) = 2 ⇒ 第 2 次调用后提醒；
        # 之后第 3、4 次调用仍会过这个判断，但 warned 标志保证只注入一次。
        run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, max_calls=4, summarize=False, max_rounds=6)
    finally:
        agent_mod.chat = orig
        conn.close()
    # ⚠ 每一轮 `seen` 存的是**当时累积的** messages，同一条提醒会在后续每轮快照里各出现一次。
    #    故只在**最后一轮**的快照里计数（那才是「最终注入了几条」）。
    hits = sum(1 for m in seen[-1] if "请不要再扩大查询范围" in str(m.get("content") or ""))
    assert hits == 1, f"软闸应只提醒一次，实际 {hits} 次"


# ── ③ 两阶段总结 ─────────────────────────────────────────────────────────────


def test_summary_prompt_forbids_new_numbers_and_repetition():
    """总结器的纪律（数字只能来自证据 / 简洁 / 不给目标价）是硬要求，别被改没。"""
    for token in ("一个都不许新增", "证据不足", "目标价", "简洁是硬要求", "不要复述"):
        assert token in SUMMARY_SYSTEM_PROMPT, token


def test_summary_messages_carry_candidates_and_evidence():
    msgs = build_summary_messages("候选清单原文", "[get_kline] xxx", brief=False)
    assert msgs[0]["role"] == "system"
    user = msgs[1]["content"]
    assert "候选清单原文" in user and "[get_kline] xxx" in user
    assert msgs[1]["role"] == "user"


def test_budget_exhausted_uses_summarizer_not_study_context():
    """预算用尽 → 收尾走**独立总结器**：消息里只有 system(总结) + user(清单+证据)，无工具。"""
    seen: list[list[dict]] = []
    n = {"i": 0}

    def fake_chat(cfg, messages, tools=None, timeout=None):
        seen.append((list(messages), tools))
        n["i"] += 1
        if n["i"] <= 2:  # 只有前 2 轮要工具；第 3 次就是收尾的总结调用
            return {
                "content": None,
                "tool_calls": [{"id": f"c{n['i']}", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
            }
        return {"content": "总结报告", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        res = run_research(
            CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, max_calls=2, max_rounds=8, summarize=True
        )
    finally:
        agent_mod.chat = orig
        conn.close()

    final_msgs, final_tools = seen[-1]
    assert final_tools is None, "总结阶段不得再给工具"
    assert final_msgs[0]["content"] == SUMMARY_SYSTEM_PROMPT, "收尾必须用总结器提示词，而非调研上下文"
    assert res.summarized is True
    # 预算用尽（恰好把 2 次调用用完、没有任何「被挡下」的调用）也必须带确定性告警——
    # 以前 `budget_exhausted = bool(skipped)` 在这条路上是 False，报告与模型自收尾无法区分。
    assert res.budget_exhausted is True
    assert res.stop_reason == "budget_calls"
    assert res.text.startswith("⚠ 工具调用预算耗尽"), res.text[:40]
    assert res.text.endswith("总结报告")
    # 工具输出全文仍是幻觉巡检基准
    assert "get_kline" in res.tool_output_blob


def test_summarize_off_returns_without_extra_call():
    """`--summarize-always` 默认关：模型自己写了结论就直接用，不额外多花一轮。"""
    calls = {"n": 0}

    def fake_chat(cfg, messages, tools=None, timeout=None):
        calls["n"] += 1
        return {"content": "模型自己的结论", "tool_calls": []}

    conn, ctx = _ctx()
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        res = run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=[], summarize_always=False)
    finally:
        agent_mod.chat = orig
        conn.close()
    assert calls["n"] == 1, "默认不得为了排版多花一轮调用"
    assert res.summarized is False
    # 正文 = 模型原话（banner 是代码写的，见 `ResearchResult.body`）；
    # 一次工具都没调 ⇒ 必须标「零取证」（否则与真调研过的报告无法区分）。
    assert res.body == "模型自己的结论"
    assert res.text.startswith("⚠ 本次没有调用任何工具")


def test_summarize_always_adds_exactly_one_call():
    """开了开关才多一次 —— 且**只多一次**，不是每轮都总结。"""
    calls = {"n": 0}

    def fake_chat(cfg, messages, tools=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "content": None,
                "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    orig = agent_mod.chat
    agent_mod.chat = fake_chat
    try:
        res = run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, summarize_always=True)
    finally:
        agent_mod.chat = orig
        conn.close()
    # 轮1: 要工具 / 轮2: 给结论 / 轮3: 总结器
    assert calls["n"] == 3, f"应是「2 轮调研 + 1 次总结」，实际 {calls['n']}"
    assert res.summarized is True


# ── 提示词：批量优先 ─────────────────────────────────────────────────────────


def test_system_prompt_tells_model_to_batch_and_be_fast():
    """提示词必须明确要求合并调用、限制轮次 —— 否则模型会一票一次地调（最慢的做法）。"""
    p = agent_mod.RESEARCH_SYSTEM_PROMPT
    assert "symbols" in p and "数组" in p, "必须告诉模型可以用数组批量查"
    assert "2~3 轮" in p or "2-3 轮" in p, "必须给出轮次期望"
    assert "一起发出" in p, "必须说明同一轮可并发发出多个调用"
    assert "不要一票一次" in p


@pytest.mark.parametrize("tool_name", ["get_kline", "get_concepts", "get_announcements"])
def test_batchable_tools_put_symbols_first_in_schema(tool_name):
    """可批量工具的 schema 里 `symbols` 必须排在 `symbol` 前面。

    模型按 schema 顺序写参数 —— `symbol` 排前面就会习惯性只给单票，批量改造白做。
    """
    from scanner.ai_digest.research import build_tools

    spec = next(t for t in build_tools() if t.name == tool_name)
    props = list(spec.parameters.get("properties", {}))
    assert "symbols" in props, f"{tool_name} 缺 symbols 参数"
    assert props.index("symbols") < props.index("symbol"), f"{tool_name} 的 symbols 应排在 symbol 前"


# ── ④ 缓存锁粒度 / 总时长预算 / 失败门（2026-12-10） ─────────────────────────


def test_cached_parallelizes_different_keys():
    """异 key 必须并发：缓存锁曾是**一把全局锁**，把并行的网络调用重新串起来。

    实测旧实现 3 个异 key、各睡 0.4s 耗 1.21s（与串行同）⇒ 并行只对非缓存部分有效。
    """
    import time
    from concurrent.futures import ThreadPoolExecutor

    conn, ctx = _ctx()

    def work(k: str) -> str:
        return ctx.cached(k, lambda: (time.sleep(0.4), k)[1])

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=3) as ex:
        out = list(ex.map(work, [f"k{i}" for i in range(3)]))
    dt = time.time() - t0
    conn.close()
    assert out == ["k0", "k1", "k2"]
    assert dt < 1.0, f"异 key 应并行（串行 ~1.2s），实测 {dt:.2f}s"


def test_cached_same_key_runs_once():
    """同 key 并发仍只跑一次 producer（否则重复外呼）。"""
    import time
    from concurrent.futures import ThreadPoolExecutor

    conn, ctx = _ctx()
    hits: list[int] = []

    def work(_: int) -> str:
        return ctx.cached("same", lambda: (hits.append(1), time.sleep(0.1), "v")[2])

    with ThreadPoolExecutor(max_workers=3) as ex:
        out = list(ex.map(work, range(3)))
    conn.close()
    assert out == ["v", "v", "v"] and len(hits) == 1, hits


def test_time_budget_stops_new_rounds(monkeypatch):
    """`max_seconds` 到点后不再开新一轮，用已有证据收尾，并在报告头**确定性**标注。

    用**假时钟**（每次调用 +25s）而不是真 sleep：真 sleep 在满载 CI 上会抖，
    测试本身成为噪声源（首版就这样红过一次）。
    预算 100s、预留 min(75, 50%)=50s ⇒ 轮次可用 50s ⇒ 第 1 轮后剩余用尽，不开第 2 轮；
    同时校验「剩余预算被当作单次调用的 timeout」—— 否则名义预算不是墙钟上限。
    """
    clock = {"t": 0.0}

    def tick() -> float:
        clock["t"] += 25.0
        return clock["t"]

    calls = {"n": 0}
    timeouts: list[float] = []

    def fake_chat(cfg, messages, tools=None, timeout=None):
        calls["n"] += 1
        timeouts.append(timeout)
        return {
            "content": None,
            "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
        }

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    monkeypatch.setattr(agent_mod.time, "monotonic", tick)
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        res = run_research(
            CFG,
            [{"symbol": "SZ300001"}],
            ctx,
            tools=tools,
            max_rounds=8,
            max_calls=30,
            max_seconds=100.0,
            summarize=True,
        )
    finally:
        conn.close()
    assert res.time_exhausted is True
    assert res.rounds == 1, f"到点后不得开第二轮，实际 {res.rounds} 轮"
    assert res.text.startswith("⚠ 已到时间预算"), res.text[:40]
    assert calls["n"] == 2, "1 轮调研 + 1 次总结器"
    # 第 1 轮拿到的超时必须 ≤ 轮次剩余预算（否则单轮可以随意跑满 180s）
    assert 0 < timeouts[0] <= 30.0, timeouts


def test_tool_failure_gets_deterministic_banner(monkeypatch):
    """工具查询失败 ⇒ 报告头必须有机器写的警示（不依赖模型自觉）。"""
    from scanner.ai_digest.research import ToolSpec

    def boom(args, ctx):
        raise OSError("net down")

    tools = [ToolSpec(name="get_kline", description="", parameters={}, handler=boom)]

    def fake_chat(cfg, messages, tools=None, timeout=None):
        if any(m.get("role") == "tool" for m in messages):
            return {"content": "结论：无明显风险。", "tool_calls": []}
        return {
            "content": None,
            "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
        }

    conn, ctx = _ctx()
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        res = run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, summarize=False)
    finally:
        conn.close()
    assert res.tool_failures == ("get_kline",)
    assert res.text.startswith("⚠ 本轮 1 个工具查询失败（get_kline）"), res.text[:60]
    assert "相关结论缺少证据" in res.text


def test_max_seconds_flag_parsed():
    from scanner.ai_digest.__main__ import _parse_args

    assert _parse_args([]).max_seconds == 240.0
    assert _parse_args(["--max-seconds", "30"]).max_seconds == 30.0


def test_repeated_tool_failures_reduce_parallelism(monkeypatch):
    """同一轮 ≥2 个工具失败 ⇒ 后续并发减半（限频/反爬时越挫越凶只会更糟）。"""
    from scanner.ai_digest.research import ToolOutput

    seen: list[int] = []
    n = {"round": 0}

    def fake_parallel(jobs, ctx, *, max_workers=4):
        seen.append(max_workers)
        return [ToolOutput("boom", False) for _ in jobs]

    def fake_chat(cfg, messages, tools=None, timeout=None):
        n["round"] += 1
        if n["round"] == 1:
            return {
                "content": None,
                "tool_calls": [
                    {"id": "a", "name": "get_kline", "arguments": "{}"},
                    {"id": "b", "name": "get_fund_flow", "arguments": "{}"},
                ],
            }
        if n["round"] == 2:
            return {
                "content": None,
                "tool_calls": [{"id": "c", "name": "get_kline", "arguments": "{}"}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, []), _slow_tool("get_fund_flow", 0.0, [])]
    monkeypatch.setattr(agent_mod, "_run_calls_parallel", fake_parallel)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, summarize=False)
    finally:
        conn.close()
    assert seen == [4, 2], f"失败后应减半，实际 {seen}"


# ── ④ 三条预算出口 / 截断 / 非法参数 ────────────────────────────────────────────


def test_rounds_exhausted_gets_deterministic_banner(monkeypatch):
    """轮数用尽（非次数、非时间）也必须有代码写的告警。

    此前 `budget_exhausted = bool(skipped)`：模型把轮次跑光却没有任何「被挡下」的调用时，
    报告与「模型自己收尾」在任何出口上都不可区分（审计 M2 同族）。
    """
    def fake_chat(cfg, messages, tools=None, timeout=None):
        return {
            "content": None,
            "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
        }

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        res = run_research(
            CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, max_rounds=1, max_calls=30
        )
    finally:
        conn.close()
    assert res.rounds == 1
    assert res.stop_reason == "budget_rounds"
    assert res.budget_exhausted is True
    assert res.text.startswith("⚠ 轮数预算耗尽"), res.text[:50]
    assert "总结器" in res.text.splitlines()[0], "轮数用尽时报告出自总结器，必须如实说明"


def test_malformed_tool_arguments_are_not_executed(monkeypatch):
    """参数不是合法 JSON ⇒ 不执行、回执说清、计为失败（进报告头告警）。

    此前静默按空参执行并记 `ok=True`：模型只看到「请给代码」，以为已经查过。
    """
    executed: list[str] = []

    def fake_chat(cfg, messages, tools=None, timeout=None):
        n = len([m for m in messages if m.get("role") == "tool"])
        if n == 0:
            return {
                "content": None,
                "tool_calls": [{"id": "a", "name": "get_kline", "arguments": "{不是 JSON"}],
            }
        return {"content": "结论", "tool_calls": []}

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, executed)]
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        res = run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=tools, summarize=False)
    finally:
        conn.close()
    assert executed == [], "参数非法时不得执行工具"
    assert res.tool_calls and res.tool_calls[0]["ok"] is False
    assert "get_kline" in res.tool_failures
    assert "不是合法 JSON" in res.tool_output_blob
    assert res.text.startswith("⚠ 本轮 1 个工具查询失败"), res.text[:50]


def test_truncated_final_report_is_flagged(monkeypatch):
    """上游在 max_tokens 处截断 ⇒ 报告头必须标注（名单可能正好断在中间）。"""
    def fake_chat(cfg, messages, tools=None, timeout=None):
        return {"content": "现在能买\nSZ300001 甲：证据强", "tool_calls": [], "finish_reason": "length"}

    conn, ctx = _ctx()
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    try:
        res = run_research(CFG, [{"symbol": "SZ300001"}], ctx, tools=[], summarize=False)
    finally:
        conn.close()
    assert res.truncated is True
    assert res.text.startswith("⚠ 模型输出在上游被截断"), res.text[:50]


def test_small_time_budget_still_runs_one_round(monkeypatch):
    """小预算不得被「收尾预留」吃光：`--max-seconds 45` 至少要跑一轮调研。

    实测（真实网关）：旧实现固定预留 75s ⇒ 45s 预算下 **0 轮**，报告头写着「0 轮」，
    但正文看起来仍像一份正常调研报告。预留随预算封顶（≤ 一半）才符合直觉。
    """
    def fake_chat(cfg, messages, tools=None, timeout=None):
        return {
            "content": None,
            "tool_calls": [{"id": "a", "name": "get_kline", "arguments": '{"symbols":["SZ300001"]}'}],
        }

    timeouts: list[float] = []

    def fake_chat_rec(cfg, messages, tools=None, timeout=None):
        timeouts.append(timeout)
        return fake_chat(cfg, messages, tools=tools, timeout=timeout)

    conn, ctx = _ctx()
    tools = [_slow_tool("get_kline", 0.0, [])]
    monkeypatch.setattr(agent_mod, "chat", fake_chat_rec)
    try:
        res = run_research(
            CFG, [{"symbol": "SZ300001"}], ctx, tools=tools,
            max_rounds=1, max_calls=30, max_seconds=45.0, summarize=False,
        )
    finally:
        conn.close()
    assert res.rounds == 1, "小预算也必须跑一轮（预留不得超过总预算一半）"
    assert timeouts and timeouts[0] < agent_mod.TIMEOUT_S, "单轮超时必须被预算压住"


def test_banner_numbers_are_not_treated_as_model_output():
    """报告头里代码写的秒数/轮数不得被当成模型编造的数字。

    实测：`--max-seconds 45` 的报告头含「45s / 0 轮」，拿整份 text 去巡检时这两个数字
    每次都查无出处 ⇒ 每次误报「编造数字」。守卫变噪声 = 没有守卫（AGENTS.md 同款纪律）。
    """
    from scanner.ai_digest.agent import ResearchResult
    from scanner.ai_digest.material import unverified_numbers

    banner = "⚠ 已到时间预算（45s / 0 轮），以下基于已取得的证据，可能有未查项："
    res = ResearchResult(
        text=f"{banner}\n\nSZ300001 量比 2.31", rounds=0, banner=banner, stop_reason="time"
    )
    basis = "SZ300001 量比 2.31"
    assert unverified_numbers(res.text, basis) == ["0", "45"], "整份 text 会误判 banner"
    assert unverified_numbers(res.body, basis) == [], "正文里的数字都在基准里"
