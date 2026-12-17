"""`--source mbl`：主板连扳启动点**最近一轮** → AI 调研输入（2026-12-17 口径变更）。

三件事：
① 数据源是**存档表**（m033），按 `last_seen` 取最后一轮，字段与终端相同；
② 提示词如实写明「最近一轮 · 读存档」，不把历史冻结值当当下展示；
③ 空候选**不调模型**（没有输入就没有分析），且如实说明可能原因。
"""

from __future__ import annotations

import argparse
import json
import sqlite3

import pytest

import scanner.ai_digest.__main__ as cli
import scanner.ai_digest.agent as agent_mod
import scanner.ai_digest.features as feats_mod
import scanner.ai_digest.sources as sources
from scanner.ai_digest.source import OffboardSourceError
from scanner.db.migrations import run_migrations


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    run_migrations(conn, verbose=False)
    conn.commit()
    return conn


def _insert(conn, symbol="SH600410", name="华胜天成", first_stage="待启动", last_stage="已启动"):
    conn.execute(
        "INSERT INTO mainboard_launch_hit(date, symbol, name, round_time, first_stage, first_percent,"
        " price, form, form_note, profile, main_net, last_stage, last_percent, last_price,"
        " last_main_net, last_seen, updated_at)"
        " VALUES('2026-12-11',?,'华胜天成','10:00:00',?,4.98,13.88,'C','低点破位后收回',"
        "'洗盘后企稳·11-24 -8.50% → 11-25 -1.20%企稳·主力+5.37亿',5.37e8,?,9.98,14.9,"
        "6.1e8,'2026-12-11 13:48:33','x')",
        (symbol, first_stage, last_stage),
    )
    conn.commit()


def _file_db(tmp_path):
    """文件库（生产每次新开只读连接；`:memory:` 会在 close 后丢数据）。

    ⚠ `get_conn` 只建连接、**不**跑迁移（那是 `init_db`）⇒ 这里显式跑一次，
    与 `tests/test_mainboard_launch_watch.py` 的 db fixture 同款。
    """
    path = tmp_path / "scanner.db"
    conn = sqlite3.connect(str(path))
    # 迁移清单会 ALTER 这几张既有表（m001/m002…）⇒ 先按最小 schema 建好
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    run_migrations(conn, verbose=False)
    conn.commit()
    conn.close()
    return path


def _args(**kw):
    base = {
        "source": "mbl",
        "date": "2026-12-11",
        "limit": None,
        "brief": False,
        "prefetch_features": False,
        "mode": "research",
        "max_rounds": 8,
        "max_calls": 30,
        "max_seconds": 240.0,
        "max_age_min": 0.0,
        "json": True,
        "materials": False,
        "demo": False,
        "no_archive": True,
        "summarize_always": False,
        "rounds": 5,
    }
    base.update(kw)
    return argparse.Namespace(**base)


class TestResolve:
    def test_empty_day_is_not_an_error(self) -> None:
        """当天确实没有记录 ⇒ rows 空、不抛（「今天没启动点」是正常结果）。"""
        conn = _db()
        try:
            info = sources._resolve_mbl(conn, _args())
        finally:
            conn.close()
        assert info["source"] == "mbl" and info["rows"] == []
        assert info["panel"].regions == ()

    def test_unreadable_store_raises_instead_of_reporting_zero(self) -> None:
        """表未应用/库异常 ⇒ 报错，**不许**当成「今天没有启动点」（本项目的经典坑）。"""
        conn = sqlite3.connect(":memory:")  # 干净库：没有 mainboard_launch_hit
        try:
            with pytest.raises(OffboardSourceError, match="存档不可读"):
                sources._resolve_mbl(conn, _args())
        finally:
            conn.close()

    def test_rows_match_terminal_columns(self) -> None:
        conn = _db()
        _insert(conn)
        try:
            info = sources._resolve_mbl(conn, _args())
        finally:
            conn.close()
        row = info["rows"][0]
        assert info["source"] == "mbl"
        # 与终端行同字段：价格 / 涨幅 / 阶段 / 形态 / 画像 / 来源
        assert row["价格"] == "14.90"
        assert row["涨幅"] == "+9.98%"
        assert row["阶段"] == "已启动"
        assert row["形态"] == "[C 深度调整]"
        assert row["来源"] == "洗盘池"
        assert row["人气"].startswith("榜"), "人气画像列与终端同文案"
        assert "洗盘后企稳" in row["画像"]
        assert row["画像"].endswith("主力+6.10亿"), "主力金额取最近一轮，不用首写冻结值"
        reg = info["panel"].regions[0]
        assert "最近一轮" in reg.title
        assert "T-2≤-7%" in reg.note, "区内口径原文要随行（不是重写的摘要）"

    def test_only_latest_round_is_returned(self) -> None:
        """存档整日累加；按 `last_seen` 取最后一轮，掉出展示的票不进素材。"""
        conn = _db()
        _insert(conn, symbol="SH600410")
        conn.execute(
            "UPDATE mainboard_launch_hit SET last_seen='2026-12-11 13:49:33' WHERE symbol='SH600410'"
        )
        conn.execute(
            "INSERT INTO mainboard_launch_hit(date,symbol,name,round_time,first_stage,first_percent,"
            "last_stage,last_percent,last_seen)"
            " VALUES('2026-12-11','SZ000158','常山北明','10:00:00','待启动',4.98,"
            "'待启动',0.5,'2026-12-11 13:48:33')"
        )
        conn.commit()
        try:
            info = sources._resolve_mbl(conn, _args())
        finally:
            conn.close()
        assert [r["symbol"] for r in info["rows"]] == ["SH600410"]
        assert info["time"] == "13:49:33"

    def test_flow_surge_region_is_rendered(self, monkeypatch) -> None:
        """资金异动单独成区，与终端告警段同源。"""
        conn = _db()
        _insert(conn)
        conn.execute(
            "UPDATE mainboard_launch_hit SET flow_surge=4e7, flow_surge_at='2026-12-11 13:50:00'"
        )
        conn.commit()
        try:
            info = sources._resolve_mbl(conn, _args())
            monkeypatch.setattr(feats_mod, "build_features", lambda *a, **k: {})
            _p, _r, _f, prompt = sources._prepare_research_inputs(conn, info, _args())
        finally:
            conn.close()
        assert len(info["panel"].regions) == 2
        assert info["panel"].regions[1].title == "资金异动（相邻快照增量）"
        assert "资金异动（相邻快照增量）" in prompt
        assert "增量+4000万" in prompt and "累计+6.10亿" in prompt

    def test_limit_truncates(self) -> None:
        conn = _db()
        _insert(conn, symbol="SH600410")
        _insert(conn, symbol="SZ000158", name="常山北明")
        try:
            info = sources._resolve_mbl(conn, _args(limit=1))
        finally:
            conn.close()
        assert len(info["rows"]) == 1


class TestPrompt:
    @staticmethod
    def _prompt(monkeypatch, conn, **kw) -> str:
        monkeypatch.setattr(feats_mod, "build_features", lambda *a, **k: {})
        info = sources._resolve_mbl(conn, _args(**kw))
        _panel, _rows, _feats, prompt = sources._prepare_research_inputs(conn, info, _args(**kw))
        return prompt

    def test_prompt_states_universe_and_terminal_scope(self, monkeypatch) -> None:
        conn = _db()
        _insert(conn)
        try:
            prompt = self._prompt(monkeypatch, conn)
        finally:
            conn.close()
        # 主板池子 + 最近一轮 + 与终端同字段，三条都必须在**模型实际收到的提示词**里
        for token in ("主板连扳启动点", "最近一轮", "创业板指", "已启动"):
            assert token in prompt, token
        # 存档 ≠ 面板原文：措辞必须如实
        for token in ("存档", "本区口径（存档"):
            assert token in prompt, token
        assert "终端面板最近一次打印的原文" not in prompt
        assert "主力主力" not in prompt, "列名与值的前缀不得重复"
        # 行内容按终端列渲染（价格/涨幅/阶段/形态/画像/来源）
        for token in ("SH600410", "华胜天成", "[C 深度调整]", "14.90", "+9.98%", "洗盘后企稳"):
            assert token in prompt, token

    def test_default_sources_do_not_get_mbl_head(self) -> None:
        """`extra_head` 默认空 ⇒ 其余源的提示词逐字不变（不污染既有口径）。"""
        assert sources._extra_head("panel") == ()
        assert sources._extra_head("cs-pick") == ()
        assert sources._extra_head("mbl")


class TestCLI:
    @staticmethod
    def _wire(monkeypatch, db_path) -> None:
        """把两个模块的 `connect_readonly`/`resolve_db_path` 都指到同一个**文件库**。

        ⚠ 必须 patch `sources` 模块的属性：`_resolve_rows` 用的是它自己那份引用
        （patch `cli.connect_readonly` 对它无效 —— 早版测试就踩了这个）。
        """

        def _open(_path):
            return sqlite3.connect(str(db_path))

        for mod in (cli, sources):
            monkeypatch.setattr(mod, "connect_readonly", _open)
            monkeypatch.setattr(mod, "resolve_db_path", lambda: str(db_path))

    def test_empty_candidates_do_not_call_the_model(self, monkeypatch, capsys, tmp_path) -> None:
        db_path = _file_db(tmp_path)
        called: list[int] = []

        def _boom(*a, **k):  # pragma: no cover - 调用了就是错
            called.append(1)
            raise AssertionError("无候选时不得调用模型")

        monkeypatch.setattr(cli, "_load_env", lambda: None)
        monkeypatch.setattr(agent_mod, "chat", _boom)
        self._wire(monkeypatch, db_path)
        assert cli.main(["--source", "mbl", "--date", "2026-12-11", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["candidates"] == 0 and payload["source"] == "mbl"
        assert "今日无主板连扳启动点" in payload["note"]
        assert called == []

    def test_json_output_carries_source_and_rows(self, monkeypatch, capsys, tmp_path) -> None:
        db_path = _file_db(tmp_path)
        conn = sqlite3.connect(str(db_path))
        _insert(conn)
        conn.close()

        seen: dict = {}

        def fake_chat(cfg, messages, tools=None, timeout=None):
            seen["user"] = next(m for m in messages if m["role"] == "user")["content"]
            return {"content": "再等等\nSH600410 华胜天成：结构成立但已拉升。", "tool_calls": []}

        monkeypatch.setattr(cli, "_load_env", lambda: None)
        monkeypatch.setenv("MAGPIE_BASE_URL", "https://magpie.test/v1")
        monkeypatch.setenv("MAGPIE_API_KEY", "k-test")
        monkeypatch.setenv("MAGPIE_MODEL", "m-test")
        monkeypatch.setattr(agent_mod, "chat", fake_chat)
        # 本地特征预取会联网补取（主板票不在榜外 K 线池里）⇒ 测试里置空即可：
        # 提示词/巡检基准仍走真实的 `_prepare_research_inputs` 单源。
        monkeypatch.setattr(feats_mod, "build_features", lambda *a, **k: {})
        self._wire(monkeypatch, db_path)
        assert cli.main(["--source", "mbl", "--date", "2026-12-11", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["source"] == "mbl" and payload["ok"] is True
        assert payload["decisions"][0]["symbol"] == "SH600410"
        assert "主板连扳启动点" in seen["user"], "模型必须看到池子口径"


def test_mbl_source_origin_is_known_to_agent() -> None:
    """`sources._RESEARCH_ORIGIN["mbl"]` 必须命中 `agent._ORIGIN_LABELS`。

    不在表里就会被静默改写成「终端面板最近一次打印的原文」—— 存档被当成实时面板，
    而它的数字可能是几小时前的（cs-terminal 2026-12-08 踩过同款）。
    """
    origin = sources._research_origin("mbl")
    assert origin in agent_mod._ORIGIN_LABELS, origin


def test_mbl_source_rejects_non_research_modes(monkeypatch, capsys) -> None:
    """analyze/transcribe 的素材模板是 B 段字段 ⇒ 显式拒绝，不硬跑出一份空分析。"""
    monkeypatch.setattr(cli, "_load_env", lambda: None)
    assert cli.main(["--source", "mbl", "--mode", "analyze"]) == 3
    assert "--source mbl 只支持 --mode research" in capsys.readouterr().out
