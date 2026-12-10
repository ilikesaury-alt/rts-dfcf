"""横截面**跨轮持续组** → AI 素材（`build_cs_persist_panel`）测试。

守四类契约：
  1. 持续判定单源：persist≥CS_PERSIST_MIN（_display_group），不另造阈值；
  2. 跨轮聚合：跨轮持续次数 = 窗口内进入持续组的轮数，降序 + 稳定锚点；
  3. 与单轮快照入口并列：旧 build_cs_panel 行为不变；
  4. 防前视/单源画像：只读 v_cs_intraday（无 next_day_pct），画像走 profile_text。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.ai_digest.agent import build_research_prompt
from scanner.ai_digest.cs_source import (
    COLS_CS_PERSIST,
    build_cs_panel,
    build_cs_persist_panel,
)
from scanner.config import CS_PERSIST_MIN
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


def _row(conn, seq, sym, *, pct=3.0, rank=0.995):  # 默认顶部(rank≥0.99)，配合 top_only
    conn.execute(
        "INSERT OR REPLACE INTO crosssection_signal "
        "(date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, main_net, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("2026-12-07", seq, sym, f"票{sym[-3:]}", 10.0, pct, 0.3, 0.6, 0.9, 1.2, 1.5, rank, 5e6, "x"),
    )


class TestAggregation:
    def test_cross_round_count_desc_and_stable_anchor(self, db):
        """10 轮窗口：A 全程、B 后 8 轮、C 后 5 轮。

        persist 达门槛(≥CS_PERSIST_MIN, 现 3)后才算进持续组 ⇒ 跨轮持续 8/6/3，
        按降序排。门槛变化时期望值随之变（动态算：10-3+1 / 8-3+1 / 5-3+1）。
        """
        for i in range(10):
            seq = 100000 + i * 100
            _row(db, seq, "SZ300001")
            if i >= 2:
                _row(db, seq, "SZ300002")
            if i >= 5:
                _row(db, seq, "SZ300003")
        snap = build_cs_persist_panel(db, limit=3, rounds=10)
        rows = snap.regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001", "SZ300002", "SZ300003"]
        assert [r["跨轮持续"] for r in rows] == [str(10 - CS_PERSIST_MIN + 1), str(8 - CS_PERSIST_MIN + 1), str(5 - CS_PERSIST_MIN + 1)]
        # 当日累计轮次（persist）另列，不与跨轮次数混。
        assert [r["当日轮次"] for r in rows] == ["10", "8", "5"]

    def test_only_persist_group_counts(self, db):
        """persist < CS_PERSIST_MIN 的轮次不计入跨轮持续次数。"""
        # 6 轮：persist 1..6，达标的是 persist≥CS_PERSIST_MIN 的轮次
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001")
        snap = build_cs_persist_panel(db, limit=5, rounds=6)
        row = snap.regions[0].rows[0]
        assert row["跨轮持续"] == str(sum(1 for i in range(6) if i + 1 >= CS_PERSIST_MIN))
        assert row["跨轮持续"] == str(6 - CS_PERSIST_MIN + 1)
        assert row["当日轮次"] == "6"

    def test_window_limits_rounds(self, db):
        """rounds=N 只看最近 N 轮；更早的在榜不算进跨轮次数。"""
        for i in range(8):
            _row(db, 100000 + i * 100, "SZ300001")
        snap2 = build_cs_persist_panel(db, limit=5, rounds=2)
        snap8 = build_cs_persist_panel(db, limit=5, rounds=8)
        r2 = snap2.regions[0].rows[0]
        r8 = snap8.regions[0].rows[0]
        assert r2["跨轮持续"] == "2"  # 最近 2 轮都在（persist 7,8 ≥ 门槛）
        assert r8["跨轮持续"] == str(8 - CS_PERSIST_MIN + 1)  # persist 1..8，达标的是门槛..8
        assert "最近 2 轮" in snap2.regions[0].note or "最近2轮" in snap2.regions[0].title

    def test_uses_latest_round_snapshot_for_profile(self, db):
        """画像取最新一轮快照（不是历史轮），涨幅/价格都是当轮值。"""
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", pct=3.0 + i)
        snap = build_cs_persist_panel(db, limit=1, rounds=6)
        row = snap.regions[0].rows[0]
        assert row["涨幅"] == "+8.00%"  # 最新轮 i=5
        assert row["现价"] == "10.00"

    def test_empty_db_returns_empty(self, db):
        snap = build_cs_persist_panel(db)
        assert snap.regions == ()
        assert snap.total == 0

    def test_top_only_filters_latest_round(self, db):
        """默认只留最新轮顶部；--no-top(top_only=False) 才给全部持续组票。

        A 最新轮顶部、B 最新轮中部（此前轮次顶部）→ 默认只有 A。
        """
        for i in range(6):
            seq = 100000 + i * 100
            _row(db, seq, "SZ300001", rank=0.995)  # 全程顶部
            _row(db, seq, "SZ300002", rank=0.998 if i < 5 else 0.98)  # 最新轮掉到中部
        only = build_cs_persist_panel(db, limit=5, rounds=6, top_only=True)
        all_ = build_cs_persist_panel(db, limit=5, rounds=6, top_only=False)
        assert [r["symbol"] for r in only.regions[0].rows] == ["SZ300001"]
        assert {r["symbol"] for r in all_.regions[0].rows} == {"SZ300001", "SZ300002"}
        assert "顶部" in only.regions[0].title
        assert "0.99" in only.regions[0].note


class TestDiscipline:
    def test_no_next_day_label_in_view(self, db):
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT next_day_pct FROM v_cs_intraday LIMIT 1").fetchall()

    def test_columns_are_explicit(self, db):
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001")
        region = build_cs_persist_panel(db, limit=1, rounds=6).regions[0]
        assert region.columns == COLS_CS_PERSIST
        assert "当日轮次" in region.columns and "跨轮持续" in region.columns
        row = region.rows[0]
        assert set(row) >= {"symbol", "name", "名称", "现价", "涨幅", "当日轮次", "跨轮持续", "分节", "画像"}

    def test_prompt_is_same_source_as_hallucination_baseline(self, db):
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001")
        snap = build_cs_persist_panel(db, limit=1, rounds=6)
        prompt = build_research_prompt(
            [dict(r) for r in snap.regions[0].rows], "横截面持续组跨轮快照", panel=snap
        )
        assert "横截面持续组跨轮快照" in prompt
        assert "无次日标签" in prompt
        assert "SZ300001" in prompt

    def test_single_round_entry_unchanged(self, db):
        """旧入口 build_cs_panel 仍是单轮快照、按 persist 降序，不受新函数影响。"""
        for i in range(3):
            _row(db, 100000 + i * 100, "SZ300001")
        _row(db, 100200, "SZ300002")
        snap = build_cs_panel(db, limit=2)
        assert snap.regions[0].columns[4] == "轮次"  # 单列，不是拆分的双列
        assert snap.regions[0].rows[0]["symbol"] == "SZ300001"
