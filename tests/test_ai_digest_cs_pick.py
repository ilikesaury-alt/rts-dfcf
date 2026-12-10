"""``--source cs-pick``：终端今日优选**离线回放** → AI 素材测试。

守四类契约：
  1. **复用单源**：准入/排序/截断必须走 `crosssection_daily.select_pick`，本模块不重写判据；
  2. 粘性窗口：掉榜票用最后一次在榜快照、标「掉榜N轮」，不在当轮 p95+ 也能入选；
  3. 与终端同准入/排序口径：在榜轮数降序、只出稳档、不足不硬凑；AI 默认看 10 只；
  4. 提示词同源：origin 不能被 agent 白名单静默改写成「终端面板原文」。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.ai_digest import cs_source
from scanner.ai_digest.agent import build_research_prompt
from scanner.ai_digest.cs_source import CS_PICK_AI_DEFAULT, build_cs_pick_panel
from scanner.ai_digest.panel import COLS_CROSSSECTION
from scanner.ai_digest.sources import _RESEARCH_ORIGIN
from scanner.config_crosssection import CS_PICK_MAX_N, CS_PICK_MIN_SEEN
from scanner.db.migrations import run_migrations


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


def _row(
    conn,
    date,
    seq,
    sym,
    *,
    pct=3.0,
    rank=0.98,
    net=5e6,
    persist=None,
):
    cols = (
        "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, main_net, updated_at"
    )
    vals = [date, seq, sym, f"票{sym[-3:]}", 10.0, pct, 0.3, 0.6, 0.9, 1.2, 1.5, rank, net, "x"]
    if persist is not None:
        cols += ", persist"
        vals.append(persist)
    conn.execute(
        f"INSERT OR REPLACE INTO crosssection_signal ({cols}) VALUES ({','.join('?' * len(vals))})",  # noqa: S608 - 测试构造
        vals,
    )


def _durable(db, seqs, sym, *, pct=3.0, net=5e6, persist=CS_PICK_MIN_SEEN + 1):
    """在每轮都放一条合格票（在榜轮数由 persist 列直接给，避免插 30 轮）。"""
    for s in seqs:
        _row(db, "2026-12-10", s, sym, pct=pct, net=net, persist=persist)


class TestReuseSelectPick:
    def test_admission_gates_applied(self, db):
        """在榜<30 / 涨幅≥8% / 主力净额<-1000万 的票全被剔 —— 由 select_pick 单源判。"""
        seqs = [100000, 100100, 100200, 100300]
        _durable(db, seqs, "SZ300001")  # 合格
        _durable(db, seqs, "SZ300002", pct=9.0)  # 涨幅闸
        _durable(db, seqs, "SZ300003", net=-2e7)  # 资金闸
        _durable(db, seqs, "SZ300004", persist=CS_PICK_MIN_SEEN - 1)  # 轮数闸
        rows = build_cs_pick_panel(db).regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001"]

    def test_calls_select_pick_with_cap_and_candidates(self, db, monkeypatch):
        """🔴 复用契约：准入/排序/截断都交给 select_pick，不在这里重写。"""
        seqs = [100000, 100100]
        _durable(db, seqs, "SZ300001")
        seen: dict = {}
        # 包一层记录调用，真实行为仍走原函数。
        real = cs_source.select_pick
        monkeypatch.setattr(
            cs_source,
            "select_pick",
            lambda cands, top_n=None: (seen.update(cands=cands, top_n=top_n), real(cands, top_n=top_n))[1],
        )
        build_cs_pick_panel(db)
        assert seen["top_n"] == CS_PICK_AI_DEFAULT
        assert {c["symbol"] for c in seen["cands"]} == {"SZ300001"}
        assert seen["cands"][0]["pick_stale_rounds"] == 0

    def test_no_hardcoded_fallback(self, db):
        """不足 top_n 不硬凑：只有 1 只合格 ⇒ 只出 1 只（与终端一致）。"""
        _durable(db, [100000, 100100], "SZ300001")
        rows = build_cs_pick_panel(db).regions[0].rows
        assert len(rows) == 1


class TestStickyWindow:
    def test_dropped_symbol_included_with_tag(self, db):
        """掉榜票（最近 3 轮内曾进 p95+）仍可入选，画像标「掉榜N轮」。"""
        seqs = [100000, 100100, 100200, 100300]
        _durable(db, seqs, "SZ300001")  # 每轮都在 ⇒ 当轮候选
        # SZ300002 在 100100 出现（距最新轮 2 轮），之后掉榜
        _row(db, "2026-12-10", 100100, "SZ300002", persist=60, pct=2.5)
        rows = build_cs_pick_panel(db).regions[0].rows
        by_sym = {r["symbol"]: r for r in rows}
        assert {"SZ300001", "SZ300002"} <= set(by_sym)
        assert "掉榜2轮" in by_sym["SZ300002"]["画像"]
        assert "掉榜" not in by_sym["SZ300001"]["画像"]

    def test_stale_beyond_window_excluded(self, db):
        """超过 CS_PICK_STICKY_ROUNDS 轮的掉榜票不进候选。"""
        seqs = [100000, 100100, 100200, 100300, 100400, 100500]
        _durable(db, seqs, "SZ300001")
        _row(db, "2026-12-10", 100000, "SZ300002", persist=60)  # 距最新 5 轮
        rows = build_cs_pick_panel(db).regions[0].rows
        assert "SZ300002" not in {r["symbol"] for r in rows}


class TestTerminalParity:
    def test_sorted_by_persist_desc(self, db):
        """在榜轮数降序（终端今日优选同款排序键）。"""
        seqs = [100000, 100100]
        _durable(db, seqs, "SZ300001", persist=70)
        _durable(db, seqs, "SZ300002", persist=50)
        _durable(db, seqs, "SZ300003", persist=35)
        rows = build_cs_pick_panel(db).regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001", "SZ300002", "SZ300003"]
        assert [r["轮次"] for r in rows] == ["70", "50", "35"]

    def test_default_cap_and_limit(self, db):
        """默认 10 只（AI 口径），--limit 可收窄；note 如实标注终端只展示 5 只。"""
        seqs = [100000, 100100]
        for i in range(CS_PICK_AI_DEFAULT + 3):
            _durable(db, seqs, f"SZ30{i:04d}", persist=40 + i)
        snap = build_cs_pick_panel(db)
        assert len(snap.regions[0].rows) == CS_PICK_AI_DEFAULT
        assert f"终端展示 {CS_PICK_MAX_N} 只" in snap.regions[0].note
        assert len(build_cs_pick_panel(db, limit=2).regions[0].rows) == 2

    def test_columns_and_profile_single_source(self, db):
        _durable(db, [100000, 100100], "SZ300001")
        region = build_cs_pick_panel(db).regions[0]
        assert region.columns == COLS_CROSSSECTION
        assert "持续" in region.rows[0]["画像"]  # profile_text 单源

    def test_no_next_day_label(self, db):
        """防前视：只读 v_cs_intraday，提示词不出现 next_day_pct。"""
        _durable(db, [100000, 100100], "SZ300001")
        snap = build_cs_pick_panel(db)
        assert "无次日标签" in snap.regions[0].note
        prompt = build_research_prompt(
            [dict(r) for r in snap.regions[0].rows],
            _RESEARCH_ORIGIN["cs-pick"],
            panel=snap,
        )
        assert "横截面今日优选回放" in prompt
        assert "终端面板最近一次打印的原文" not in prompt


class TestEmptyAndDate:
    def test_no_data(self, db):
        snap = build_cs_pick_panel(db)
        assert snap.regions == ()
        assert snap.date == "（无数据）"

    def test_date_filter(self, db):
        _durable(db, [100000, 100100], "SZ300001")
        _row(db, "2026-12-09", 100000, "SZ300002", persist=60)
        snap = build_cs_pick_panel(db, date="2026-12-09")
        assert {r["symbol"] for r in snap.regions[0].rows} == {"SZ300002"}
