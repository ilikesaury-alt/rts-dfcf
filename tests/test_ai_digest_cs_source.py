"""横截面 → AI 调研素材（`scanner/ai_digest/cs_source.py`）测试。

守三类契约：
  1. 口径：按当日累计在榜轮数降序取前 N、稳定锚点、不套今日优选门槛；
  2. 防前视：只读 `v_cs_intraday`（物理无 next_day_pct），画像全走 crosssection_view 单源；
  3. 幻觉巡检同源：构造出的 PanelSnapshot 直接喂 `build_research_prompt`，CLI 不再另拼。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.ai_digest.agent import build_research_prompt
from scanner.ai_digest.cs_source import build_cs_panel
from scanner.ai_digest.panel import COLS_CROSSSECTION
from scanner.crosssection_view import profile_text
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


def _row(conn, date, seq, sym, *, pct=3.0, rank=0.98, net=5e6):
    conn.execute(
        "INSERT OR REPLACE INTO crosssection_signal "
        "(date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, main_net, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (date, seq, sym, f"票{sym[-3:]}", 10.0, pct, 0.3, 0.6, 0.9, 1.2, 1.5, rank, net, "x"),
    )


class TestSelection:
    def test_sorted_by_persist_desc_with_stable_symbol_tiebreak(self, db):
        # 最新轮 4 只都在；累计轮数 3/2/1/1，同轮数按代码序锚定
        for seq in (100000, 100100, 100200):
            _row(db, "2026-12-07", seq, "SZ300001")
        for seq in (100100, 100200):
            _row(db, "2026-12-07", seq, "SZ300002")
        _row(db, "2026-12-07", 100200, "SZ300003")
        _row(db, "2026-12-07", 100200, "SZ300004")  # 同轮数按代码序靠后
        snap = build_cs_panel(db, limit=3)
        rows = snap.regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001", "SZ300002", "SZ300003"]
        assert [r["轮次"] for r in rows] == ["3", "2", "1"]

    def test_limit_and_no_threshold(self, db):
        """不套 30 轮/8%/资金闸：1 轮的票也能进（这是给 AI 看的快照，不是今日优选）。"""
        for sym in ("SZ300001", "SZ300002", "SZ300003", "SZ300004"):
            _row(db, "2026-12-07", 100000, sym, pct=12.0, net=-5e7)
        snap = build_cs_panel(db, limit=2)
        assert len(snap.regions[0].rows) == 2
        assert snap.regions[0].rows[0]["轮次"] == "1"

    def test_latest_day_and_round_only(self, db):
        """取库里最新交易日的最新一轮；旧日轮次不混进来。"""
        for seq in (100000, 100100):
            _row(db, "2026-12-06", seq, "SZ300001")
        _row(db, "2026-12-07", 100000, "SZ300002")
        snap = build_cs_panel(db, limit=5)
        assert snap.date == "2026-12-07"
        assert [r["symbol"] for r in snap.regions[0].rows] == ["SZ300002"]

    def test_empty_db_returns_empty_regions(self, db):
        snap = build_cs_panel(db)
        assert snap.regions == ()
        assert snap.total == 0

    def test_persist_prefers_stored_process_count(self, db):
        """m032：落库进程内计数优先于行数（老行 NULL 才回退逐轮数行数）。"""
        db.execute(
            "INSERT OR REPLACE INTO crosssection_signal "
            "(date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
            "amount_surge, vol_ratio, pct_rank, main_net, persist, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-07", 100000, "SZ300001", "票001", 10.0, 3.0, 0.3, 0.6, 0.9,
             1.2, 1.5, 0.99, 5e6, 9, "x"),
        )
        snap = build_cs_panel(db, limit=1)
        assert snap.regions[0].rows[0]["轮次"] == "9"


class TestNoLookaheadAndSingleSource:
    def test_view_has_no_next_day_label(self, db):
        """v_cs_intraday 物理无 next_day_pct —— 误用会直接 no such column。"""
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT next_day_pct FROM v_cs_intraday LIMIT 1").fetchall()

    def test_view_exposes_stored_persist(self, db):
        """m032 重建视图后 persist 可见；老库 check 也守两视图列，不能只加表列。"""
        for view in ("v_cs_intraday", "v_cs_labeled"):
            cols = {str(r[1]) for r in db.execute(f"PRAGMA table_info({view})").fetchall()}
            assert "persist" in cols

    def test_profile_is_single_source(self, db):
        """画像串必须等于 crosssection.profile_text 的输出，本模块不重拼。"""
        _row(db, "2026-12-07", 100000, "SZ300001", pct=4.2, rank=0.99, net=4.213e7)
        snap = build_cs_panel(db, limit=1)
        assert "持续1轮" in snap.regions[0].rows[0]["画像"]
        assert snap.regions[0].rows[0]["画像"] == profile_text(
            {
                "percent": 4.2,
                "persist": 1,
                "pct_rank": 0.99,
                "main_net": 4.213e7,
                "consistency": "全正",
                "volume_price": "配合",
                "mkt_median": 4.2,  # 单票当轮中位=自身 ⇒ 「同步」段
            }
        )

    def test_columns_match_panel_spec(self, db):
        _row(db, "2026-12-07", 100000, "SZ300001")
        region = build_cs_panel(db, limit=1).regions[0]
        assert region.columns == COLS_CROSSSECTION
        assert set(region.rows[0]) >= {"symbol", "name", "名称", "现价", "涨幅", "轮次", "分节", "画像"}

    def test_prompt_uses_same_panel_and_is_hallucination_baseline(self, db):
        """CLI 把这份 panel 交给 build_research_prompt —— 巡检基准天然同源。"""
        _row(db, "2026-12-07", 100000, "SZ300001")
        snap = build_cs_panel(db, limit=1)
        prompt = build_research_prompt(
            [dict(r) for r in snap.regions[0].rows], "横截面盘中快照", panel=snap
        )
        assert "横截面异动 · 盘中快照" in prompt
        assert "无次日标签" in prompt
        assert "SZ300001" in prompt
