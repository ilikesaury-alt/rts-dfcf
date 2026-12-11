"""终端展示规则跨轮投影（`build_cs_terminal_panel`）测试。

守四类契约：
  1. 入组口径 = 终端持续组：persist≥门槛 ∧ 资金/涨幅/噪音闸 ∧ signal_sort_key 前 CS_TOP_PERSIST；
  2. 顶/中口径 = 窗口内任一轮 pct_rank≥CS_PCT_BAND_MID（_pct_band 单源）；
  3. 交集跨轮、不必同一轮；展示值取最新轮快照；
  4. 防前视/单源画像：只读 v_cs_intraday，画像走 profile_text。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.ai_digest.agent import build_research_prompt
from scanner.ai_digest.cs_source import COLS_CS_TERMINAL, build_cs_terminal_panel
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


def _row(conn, seq, sym, *, pct=3.0, rank=0.995, net=5e6, speed=0.3, persist=None):
    cols = (
        "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, main_net, updated_at"
    )
    values = (("2026-12-07", seq, sym, f"票{sym[-3:]}", 10.0, pct, speed, speed, speed, 1.2, 1.5, rank, net, "x"),)
    if persist is not None:  # m032：模拟落库的进程内过滤前计数
        cols = cols.replace(", updated_at", ", persist, updated_at")
        values = (values[0][:-1] + (persist, "x"),)
    conn.execute(
        f"INSERT OR REPLACE INTO crosssection_signal ({cols}) "
        f"VALUES ({','.join(['?'] * len(values[0]))})",
        values[0],
    )


class TestTerminalRules:
    def test_entered_requires_persist_gate_and_top3(self, db):
        """入组轮数只算：persist≥5 ∧ 过闸 ∧ 排序前 CS_TOP_PERSIST 的轮次。"""
        # 票 A：6 轮全在、顶部、资金够、涨幅<5 ⇒ 后 2 轮（persist 5,6）进组
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", pct=3.0, rank=0.995, net=5e6)
        snap = build_cs_terminal_panel(db, limit=5, rounds=6)
        row = snap.regions[0].rows[0]
        assert row["symbol"] == "SZ300001"
        assert row["入组轮数"] == str(6 - CS_PERSIST_MIN + 1)
        assert row["高分位轮数"] == "6"

    def test_fund_gate_blocks_entry(self, db):
        """资金闸：main_net 不足 ⇒ 不进终端持续组（但仍可能算顶/中分位）。"""
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", net=1e6)  # < 300 万
        snap = build_cs_terminal_panel(db, limit=5, rounds=6)
        # 没进过终端持续组 ⇒ 交集为空 ⇒ 0 行
        assert snap.regions[0].rows == ()

    def test_pct_gate_blocks_entry(self, db):
        """涨幅闸：percent > CS_DISPLAY_MAX_PERCENT ⇒ 不进组（样本 8% 高于闸值）。"""
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", pct=8.0)
        snap = build_cs_terminal_panel(db, limit=5, rounds=6)
        assert snap.regions[0].rows == ()

    def test_high_band_and_entry_can_be_different_rounds(self, db):
        """跨轮交集不必同一轮：前几轮顶部、后几轮才达标进组，仍入选。"""
        for i in range(8):
            # 顶部只在第 1 轮（rank 后期降到边缘 0.95，不计顶/中），进组在最后几轮
            _row(db, 100000 + i * 100, "SZ300001", rank=0.995 if i == 0 else 0.95)
        snap = build_cs_terminal_panel(db, limit=5, rounds=8)
        row = snap.regions[0].rows[0]
        assert row["高分位轮数"] == "1"
        assert int(row["入组轮数"]) >= 1

    def test_sorted_by_entry_desc(self, db):
        """按入组轮数降序：A 全程 10 轮进组，B 后 6 轮（达标后 2 轮进组）。"""
        for i in range(10):
            _row(db, 100000 + i * 100, "SZ300001", rank=0.995)
            if i >= 4:
                _row(db, 100000 + i * 100, "SZ300002", rank=0.995)
        rows = build_cs_terminal_panel(db, limit=5, rounds=10).regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001", "SZ300002"]
        assert int(rows[0]["入组轮数"]) > int(rows[1]["入组轮数"])

    def test_no_high_band_ever_means_empty(self, db):
        """窗口内从未进过顶/中分位 ⇒ 即使进过组也不在交集。"""
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", rank=0.95)  # 边缘（<0.97）
        snap = build_cs_terminal_panel(db, limit=5, rounds=6)
        assert snap.regions[0].rows == ()

    def test_mid_band_counts_as_high_band(self, db):
        """中部（0.97≤pct<0.99）现计入高分位：进过组且中部 ⇒ 入选。"""
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", rank=0.98)  # 中部
        rows = build_cs_terminal_panel(db, rounds=6).regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300001"]
        assert rows[0]["高分位轮数"] == "6"

    def test_snapshot_is_last_entry_round_not_latest(self, db):
        """核心修复：最后进组后掉出 p95+，仍入选，展示值=最后进组那轮，不是最新轮。

        票 A：前 6 轮进组（persist 5,6 达标），第 7~8 轮消失（最新轮无它）。
        """
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", pct=1.0 + i * 0.5, rank=0.995)  # <5%
        # 第 7、8 轮只有票 B，A 掉出
        _row(db, 100600, "SZ300002", rank=0.995)
        _row(db, 100700, "SZ300002", rank=0.995)
        rows = build_cs_terminal_panel(db, limit=5, rounds=8).regions[0].rows
        a = next(r for r in rows if r["symbol"] == "SZ300001")
        assert a["涨幅"] == "+3.50%"  # i=5（最后进组轮）的值，不是「最新轮」
        assert a["快照轮次"] == "10:05"  # 100500 = 10:05:00
        assert "持续6轮" in a["画像"]  # 快照轮的 persist=6

    def test_no_latest_requirement_keeps_all(self, db):
        """交集票即使最新轮不在，也全部给出（去重后取前 limit），不被 latest 砍掉。"""
        # B：前 6 轮在（persist 5,6 进组），后 2 轮消失 —— 不在最新轮
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300002", rank=0.995)
        # A：后 6 轮在（最新轮 100700 有它）
        for i in range(6):
            _row(db, 100200 + i * 100, "SZ300001", rank=0.995)
        rows = build_cs_terminal_panel(db, limit=10, rounds=8).regions[0].rows
        assert len(rows) == 2  # A + B，B 虽不在最新轮仍在名单
        b = next(r for r in rows if r["symbol"] == "SZ300002")
        assert b["快照轮次"] == "10:05"  # 快照=最后进组轮，不是最新轮 10:07

    def test_stored_persist_beats_row_count(self, db):
        """m032 回归：终端进程内计数 5/6/7（2 轮被过滤未落库）仍进持续组。

        2026-12-10 北鼎股份：终端显示持续5轮进顶部分位，DB 仅 3 行 ⇒ 旧投影漏票。
        """
        for i, p in enumerate((5, 6, 7)):
            _row(db, 100000 + i * 100, "SZ300824", rank=0.995, persist=p)
        rows = build_cs_terminal_panel(db, limit=5, rounds=3).regions[0].rows
        assert [r["symbol"] for r in rows] == ["SZ300824"]
        assert rows[0]["入组轮数"] == "3"
        assert "持续7轮" in rows[0]["画像"]  # 展示落库进程内计数，不是行数 3

    def test_null_persist_falls_back_to_row_count(self, db):
        """存量老行 persist 为 NULL ⇒ 回退数行数，行数不足门槛(现 3)则不进组。"""
        from scanner.config import CS_PERSIST_MIN
        # 用 CS_PERSIST_MIN-1 行（低于门槛）验证回退后仍不达标；门槛随配置变也不脆。
        for i in range(CS_PERSIST_MIN - 1):
            _row(db, 100000 + i * 100, "SZ300824", rank=0.995)
        assert build_cs_terminal_panel(db, limit=5, rounds=CS_PERSIST_MIN - 1).regions[0].rows == ()

    def test_no_truncate_by_default(self, db):
        """2026-12-11 决策：最近 N 轮所有进过组且顶部/中部的票全量展示，不取前 10。

        3 批 × 4 只，每只连续 3 轮在榜（persist 达标），每轮≤5 只进组 ⇒ 12 只进组∩顶/中。
        """
        for batch in range(3):
            for i in range(4):
                sym = f"SZ30{batch * 4 + i:04d}"
                for k in range(3):
                    _row(db, 100000 + (batch * 3 + k) * 100, sym, rank=0.995)
        assert len(build_cs_terminal_panel(db, rounds=9).regions[0].rows) == 12
        # 显式给 limit 才截断（CLI --limit 语义保留）。
        assert len(build_cs_terminal_panel(db, limit=5, rounds=9).regions[0].rows) == 5

    def test_empty_db(self, db):
        snap = build_cs_terminal_panel(db)
        assert snap.regions == ()


class TestDiscipline:
    def test_no_next_day_label(self, db):
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT next_day_pct FROM v_cs_intraday LIMIT 1").fetchall()

    def test_columns_and_prompt(self, db):
        for i in range(6):
            _row(db, 100000 + i * 100, "SZ300001", rank=0.995)
        snap = build_cs_terminal_panel(db, limit=1, rounds=6)
        region = snap.regions[0]
        assert region.columns == COLS_CS_TERMINAL
        assert "入组轮数" in region.columns and "高分位轮数" in region.columns
        assert set(region.rows[0]) >= {
            "symbol", "name", "现价", "涨幅", "快照轮次", "入组轮数", "高分位轮数", "分节", "画像"
        }
        assert "快照轮次" in region.columns and "当日轮次" not in region.columns
        # ③④：note 原样进提示词，模型必须看到数据龄期 + 快照历史值声明。
        assert "非实时报价" in region.note
        assert "未必是最新轮" in region.note
        prompt = build_research_prompt(
            [dict(r) for r in region.rows], "横截面终端持续组投影", panel=snap
        )
        assert "横截面终端持续组投影" in prompt
        assert "无次日标签" in prompt
        assert "SZ300001" in prompt
