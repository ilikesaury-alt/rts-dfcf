"""P0 可靠性：LLM 幂等重试 / 工具成功标记 / 巡检基准完整性（2026-12-09）。"""

from __future__ import annotations

import json

import pytest

from scanner.ai_digest.llm import AIUpstreamError, MagpieConfig, chat
from scanner.ai_digest.research import ToolOutput, ToolSpec, run_tool

CFG = MagpieConfig("https://magpie.test/v1", "k-test", "m-test")


class _Resp:
    def __init__(self, status: int, raw: bytes = b"") -> None:
        self.status_code = status
        self._raw = raw

    def iter_lines(self, decode_unicode: bool = False):  # type: ignore[no-untyped-def]
        yield from self._raw.split(b"\n")


def _sse(content: str) -> _Resp:
    payload = json.dumps({"choices": [{"delta": {"content": content}}]}, ensure_ascii=False)
    return _Resp(200, f"data: {payload}\n\ndata: [DONE]\n\n".encode("utf-8"))


def _mock_post(monkeypatch: pytest.MonkeyPatch, outcomes: list[object]) -> list[object]:
    import requests

    calls: list[object] = []
    seq = iter(outcomes)

    def fake_post(url: str, **kwargs: object) -> object:
        calls.append(kwargs)
        item = next(seq)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr("scanner.ai_digest.llm._sleep", lambda _s: None)
    return calls


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": "hi"}]


class TestIdempotentRetry:
    def test_429_then_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _mock_post(monkeypatch, [_Resp(429), _sse("最终答案")])
        assert chat(CFG, _messages())["content"] == "最终答案"
        assert len(calls) == 2

    def test_5xx_then_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _mock_post(monkeypatch, [_Resp(524), _sse("ok")])
        assert chat(CFG, _messages())["content"] == "ok"
        assert len(calls) == 2

    def test_network_error_then_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import requests

        calls = _mock_post(monkeypatch, [requests.Timeout("timeout"), _sse("ok")])
        assert chat(CFG, _messages())["content"] == "ok"
        assert len(calls) == 2

    def test_401_never_retries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _mock_post(monkeypatch, [_Resp(401)])
        with pytest.raises(AIUpstreamError, match="凭据无效"):
            chat(CFG, _messages())
        assert len(calls) == 1

    def test_exhausted_raises_last_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _mock_post(monkeypatch, [_Resp(503), _Resp(503), _Resp(503)])
        with pytest.raises(AIUpstreamError, match="503"):
            chat(CFG, _messages())
        assert len(calls) == 3

    def test_max_attempts_one_disables_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _mock_post(monkeypatch, [_Resp(500), _sse("ok")])
        with pytest.raises(AIUpstreamError, match="500"):
            chat(CFG, _messages(), max_attempts=1)
        assert len(calls) == 1


class TestToolOutput:
    def test_ok_flag_is_structural_and_backward_compatible(self) -> None:
        spec = ToolSpec("ok", "", {}, lambda args, ctx: "真实数据")
        out = run_tool(spec, {}, object())  # type: ignore[arg-type]
        assert isinstance(out, str)
        assert isinstance(out, ToolOutput)
        assert out == "真实数据" and out.ok is True

    def test_failure_carries_ok_false(self) -> None:
        def boom(args: dict[str, object], ctx: object) -> str:
            raise OSError("boom")

        spec = ToolSpec("bad", "", {}, boom)  # type: ignore[arg-type]
        out = run_tool(spec, {}, object())  # type: ignore[arg-type]
        assert out.ok is False
        assert "查询失败" in out


def test_symbols_benchmark_includes_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object, capsys: pytest.CaptureFixture[str]
) -> None:
    """自选清单巡检基准必须含提示词——引用候选代码数字不该被误判成编造。"""
    import argparse as _argparse

    import scanner.ai_digest.__main__ as cli
    import scanner.ai_digest.agent as agent_mod
    from scanner.db.schema import get_conn

    db = tmp_path / "scanner.db"  # type: ignore[operator]
    prod = get_conn(str(db))
    prod.close()
    lst = tmp_path / "list.txt"  # type: ignore[operator]
    lst.write_text("SZ300319\n", encoding="utf-8")

    def fake_chat(cfg: object, messages: list[dict[str, object]], tools: object = None, timeout: object = None) -> dict[str, object]:
        return {"content": "300319 证据不足。", "tool_calls": []}

    monkeypatch.setattr("scanner.ai_digest.__main__._load_env", lambda: None)
    monkeypatch.setenv("MAGPIE_BASE_URL", "https://magpie.test/v1")
    monkeypatch.setenv("MAGPIE_API_KEY", "k-test")
    monkeypatch.setenv("MAGPIE_MODEL", "m-test")
    monkeypatch.setattr(agent_mod, "chat", fake_chat)
    monkeypatch.setattr(cli, "resolve_db_path", lambda: str(db))
    monkeypatch.setattr(cli, "_resolve_names", lambda syms: {s: s for s in syms})

    args = _argparse.Namespace(
        symbols=None, symbols_file=str(lst), clipboard=False, out=None,
        mode="research", max_rounds=8, max_calls=30, json=True,
    )
    assert cli._run_symbols(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["unverified_numbers"] == []


class TestTruncation:
    """上游 `finish_reason=length`（max_tokens 截断）不得静默通过。

    截断的报告与完整报告在人读产物上无法区分（名单可能正好断在中间），是审计
    2026-11-12 M2 的同一族问题 —— 必须由代码显式处理。
    """

    def test_finish_reason_is_captured_from_last_chunk(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """流式最后一个 chunk 只带 `finish_reason`、`delta` 为空 —— 也必须采到。"""
        payload = json.dumps({"choices": [{"delta": {}, "finish_reason": "length"}]})
        _mock_post(monkeypatch, [_Resp(200, f"data: {payload}\n\ndata: [DONE]\n\n".encode())])
        assert chat(CFG, _messages())["finish_reason"] == "length"

    def test_transcribe_refuses_truncated_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scanner.ai_digest import llm as llm_mod
        from scanner.ai_digest.material import OffboardMaterials

        mats = OffboardMaterials(date="2026-12-10", items=(), missing=(), symbols=())
        monkeypatch.setattr(
            llm_mod,
            "chat",
            lambda *a, **kw: {"content": "半份清单", "tool_calls": [], "finish_reason": "length"},
        )
        with pytest.raises(AIUpstreamError, match="截断"):
            llm_mod.transcribe(CFG, mats)

    def test_short_timeout_does_not_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """按剩余预算压短超时时重试会把总时长放大成多倍 —— 必须只打一次。"""
        calls = _mock_post(monkeypatch, [_Resp(429), _sse("ok")])
        with pytest.raises(AIUpstreamError, match="429"):
            chat(CFG, _messages(), timeout=5.0)
        assert len(calls) == 1
