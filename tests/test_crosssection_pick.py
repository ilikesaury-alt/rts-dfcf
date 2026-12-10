"""「今日优选」每轮实时选股的展示层守卫（2026-12-04 用户重定义；2026-12-08 加跨日活跃带）。

用户原话：「横切面异动每轮数据刷新，它有脉冲特点，我担心买入后回落，所以很多时候
就犹豫不决。今日优选：每轮扫描今日进入横切面的所有数据，找出其中最值得**此时**
买入的票。」

⚠ 口径（2026-12-08 用户澄清）：用户真实操作是「当日买入 + 次日卖」，次日冲高
不可判定 ⇒ 用「**盘中入场 → 今日收盘**」代理。本组守的就是这个**日内口径**，
不是次日 hit。纪律：
- 只读盘中字段，不读 `next_day_pct`；不写库、不进飞书主卡片、不改回测口径；
- 准入 = 稳档（在榜轮数≥60 ∧ 涨幅<8% ∧ 近期活跃3~6天 ∧ 主力净额≥-1000万），
  排序 = 在榜轮数降序；
- **只出稳档、不足不硬凑**（回退档实测均值为负 ⇒ 稀释名单）。

实测依据见 `scanner/config_crosssection.py` 的 CS_PICK_* 注释。
"""

from __future__ import annotations

import sqlite3

import pytest

from scanner.config import (
    CS_ACT_WINDOW_DAYS,
    CS_PICK_ACT_MAX,
    CS_PICK_ACT_MIN,
    CS_PICK_ENABLED,
    CS_PICK_MAX_N,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
)
from scanner.crosssection_daily import (
    PICK_TIERS,
    is_pick_candidate,
    pick_gate_note,
    pick_note,
    select_pick,
)
from scanner.crosssection_view import pick_display_row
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


def _sig(symbol="SZ300001", *, percent=5.0, persist=40, seq=100000, act_days=4):
    """构造一条「当轮在榜信号」（字段与 `crosssection.observe` 产出的同形）。"""
    return {
        "symbol": symbol,
        "name": "测试票",
        "price": 10.0,
        "percent": percent,
        "amount": 1e8,
        "vol_ratio": 1.5,
        "pct_rank": 0.99,
        "persist": persist,
        "round_seq": seq,
        "speed_1": 0.2,
        "speed_3": 0.5,
        "speed_5": 0.9,
        "amount_surge": 1.2,
        "main_net": 5e6,
        "act_days_10": act_days,
    }


class TestConfigSingleSource:
    def test_thresholds_are_the_agreed_values(self):
        # 2026-12-07 用户决策改为默认展示（RTS_CS_PICK=0 可关闭）
        assert CS_PICK_ENABLED is True
        # 2026-12-08：在榜门槛曾 30→60（池级收益略优），但**展示口径打平而供给差很多**
        # （≥30 候选池/轮中位 1 只 vs ≥60 中位 0 只）⇒ 用户决策**改回 30**
        assert CS_PICK_MIN_SEEN == 30
        assert CS_PICK_MAX_PCT == 8.0
        assert CS_PICK_MAX_N == 5  # 2026-12-09 用户决策 3→5
        assert CS_PICK_MIN_MAIN_NET == -1e7
        # 跨日活跃（近 N 个交易日在 p95+ 出现的天数）：**默认关闭**的准入闸
        # 2026-12-08 实测：act 天数在横截面层退化成「常态高波动」标签（76% 的票 act≥7），
        # 与主判据互斥，展示口径无稳定增益（+1.35% vs +1.47% = 噪声），
        # 实测代价是 2026-12-08 末轮把 5 只候选卡成 0 只
        # ⇒ 闸默认关（99 = 不限），**画像标签保留**
        assert CS_ACT_WINDOW_DAYS == 10
        assert CS_PICK_ACT_MIN == 0
        assert CS_PICK_ACT_MAX == 99  # 99 = 不限 ⇒ 闸默认关闭

    def test_retired_constants_are_gone(self):
        """旧口径（相对强度/量比/11:30 定格）已下线，勿复活。"""
        import scanner.config_crosssection as cc

        for gone in ("CS_PICK_MIN_REL", "CS_PICK_MAX_VOL_RATIO", "CS_PICK_CUTOFF"):
            assert not hasattr(cc, gone), f"{gone} 应已删除（旧次日口径）"


class TestAdmission:
    """准入 = 稳档：在榜轮数够 ∧ 涨幅不追高 ∧ 非天天异动。"""

    def test_qualified(self):
        assert is_pick_candidate(_sig(percent=5.0, persist=70)) is True

    def test_boundary_seen(self):
        # 阈值是「≥」，正好 30 轮必须放行
        assert is_pick_candidate(_sig(persist=CS_PICK_MIN_SEEN)) is True
        assert is_pick_candidate(_sig(persist=CS_PICK_MIN_SEEN - 1)) is False

    def test_boundary_pct(self):
        # 阈值是「<」，正好 8% 必须挡掉
        assert is_pick_candidate(_sig(percent=CS_PICK_MAX_PCT - 0.01)) is True
        assert is_pick_candidate(_sig(percent=CS_PICK_MAX_PCT)) is False
        assert is_pick_candidate(_sig(percent=12.0)) is False

    def test_new_stock_is_rejected(self):
        """刚上榜的票 = 脉冲所在，必须挡掉（用户核心顾虑）。"""
        assert is_pick_candidate(_sig(percent=1.0, persist=1)) is False
        assert is_pick_candidate(_sig(percent=1.0, persist=5)) is False

    def test_large_outflow_is_rejected(self):
        """大额流出排除：严格小于阈值才剔；主力净额缺值 fail-open（排除型闸）。"""
        assert is_pick_candidate({**_sig(), "main_net": CS_PICK_MIN_MAIN_NET - 1}) is False
        assert is_pick_candidate({**_sig(), "main_net": CS_PICK_MIN_MAIN_NET}) is True
        assert is_pick_candidate({**_sig(), "main_net": -4.466e7}) is False  # 正丹股份当日
        s = _sig()
        s.pop("main_net")
        assert is_pick_candidate(s) is True

    def test_missing_fields_fail_closed(self):
        """缺值判不了 ⇒ 不进稳档（准入口径，不是排除闸）。"""
        s = _sig()
        s.pop("persist")
        assert is_pick_candidate(s) is False
        s2 = _sig()
        s2["percent"] = None
        assert is_pick_candidate(s2) is False
        assert is_pick_candidate({**_sig(), "persist": None}) is False


class TestActGate:
    """**跨日活跃闸**（2026-12-08）：**默认关闭**（`CS_PICK_ACT_MAX=99` = 不限）。

    关闭理由（完整证据见 `config_crosssection.CS_PICK_ACT_MAX`）：
    act 天数在横截面层退化成「常态高波动」标签（p95 是横截面相对排名，高波动股
    几乎必然天天在前 5% ⇒ 全库 76% 的票 act≥7），且与主判据「在榜久」互斥；
    实测展示口径无稳定增益（+1.35% vs +1.47% = 噪声），实测代价是 2026-12-08
    末轮把 5 只候选卡成 0 只。
    ⇒ 闸默认恒放行；**画像标签保留**（零风险，满足「最近几日活跃有辨识度」的可见性）。
    """

    def test_gate_is_off_by_default(self):
        """默认不限 ⇒ 任何 act 值都放行（含天天异动）。"""
        assert CS_PICK_ACT_MAX >= 99
        for v in (0, 2, 5, 8, 10):
            assert is_pick_candidate(_sig(act_days=v)) is True

    def test_missing_act_fails_open(self):
        """`act_days_10` 缺失 = **判据不适用**（跨日历史不足窗口）⇒ 放行。

        与 `persist`/`percent` 缺失 ⇒ 不进稳档**故意不同**：那两条是「这只票判不了」，
        这里是「整层都算不出」（判据不适用），不能因此静默清空优选池。
        """
        s = _sig()
        s.pop("act_days_10")
        assert is_pick_candidate(s) is True
        assert is_pick_candidate({**_sig(), "act_days_10": None}) is True

    def test_gate_still_honours_explicit_bounds(self):
        """闸的代码路径保留：把上界调小即启用「非天天异动」排除。"""
        import scanner.crosssection_view as view

        orig_max, orig_min = view.CS_PICK_ACT_MAX, view.CS_PICK_ACT_MIN
        try:
            view.CS_PICK_ACT_MAX = 6
            view.CS_PICK_ACT_MIN = 0
            assert view._act_band_ok({"act_days_10": 6}) is True
            assert view._act_band_ok({"act_days_10": 7}) is False
        finally:
            view.CS_PICK_ACT_MAX, view.CS_PICK_ACT_MIN = orig_max, orig_min


class TestOrdering:
    """排序 = 在榜轮数降序（稳的在前）。"""

    def test_sorted_by_persist_desc(self):
        sigs = [
            _sig("SZ300001", persist=35),
            _sig("SZ300002", persist=120),
            _sig("SZ300003", persist=60),
        ]
        rows = select_pick(sigs)
        assert [r["symbol"] for r in rows] == ["SZ300002", "SZ300003", "SZ300001"]

    def test_not_sorted_by_percent(self):
        """明确不按涨幅排（实测池内「涨幅降序」弱于「在榜轮数降序」）。"""
        sigs = [
            _sig("SZ300001", persist=100, percent=1.0),
            _sig("SZ300002", persist=40, percent=7.0),
        ]
        rows = select_pick(sigs)
        assert rows[0]["symbol"] == "SZ300001", "在榜久但涨幅小的必须排前面"

    def test_tie_broken_by_symbol_for_stability(self):
        sigs = [_sig("SZ300009", persist=50), _sig("SZ300001", persist=50)]
        rows = select_pick(sigs)
        assert [r["symbol"] for r in rows] == ["SZ300001", "SZ300009"]


class TestNoPadding:
    """不足 3 只时**如实少给**，不硬凑（回退档实测均值为负）。"""

    def test_returns_fewer_when_pool_small(self):
        rows = select_pick([_sig("SZ300001", persist=40)])
        assert len(rows) == 1

    def test_returns_empty_when_early(self):
        """早盘全部是新票 ⇒ 0 只（正当结果，不是故障）。"""
        assert select_pick([_sig(percent=3.0, persist=3)]) == []

    def test_fallback_is_opt_in_and_marks_tier(self):
        """`allow_fallback=True` 仅供回放对照，且必须如实标档位。"""
        sigs = [_sig("SZ300001", persist=40), _sig("SZ300002", persist=40, percent=12.0)]
        assert len(select_pick(sigs)) == 1, "默认只出稳档"
        rows = select_pick(sigs, allow_fallback=True)
        assert len(rows) == 2
        assert {r["pick_tier"] for r in rows} == {"稳", "次"}

    def test_default_never_emits_weak_tiers(self):
        sigs = [_sig(f"SZ30000{i}", persist=2, percent=1.0) for i in range(5)]
        assert select_pick(sigs) == []
        assert all(t != "弱" for _, t in [(t[0], t[0]) for t in PICK_TIERS[:1]])

    def test_max_n_cap(self):
        sigs = [_sig(f"SZ30000{i}", persist=40) for i in range(9)]
        assert len(select_pick(sigs)) == CS_PICK_MAX_N
        assert len(select_pick(sigs, top_n=2)) == 2


class TestDisplayRow:
    def test_row_carries_tier_and_persist(self):
        rows = select_pick([_sig("SZ300001", persist=77)])
        row = pick_display_row(rows[0])
        assert row["pick_tier"] == "稳"
        assert row["persist"] == 77
        assert row["symbol"] == "SZ300001"

    def test_row_has_no_next_day_field(self):
        """展示行不得带次日标签（本层不产结论）。"""
        row = pick_display_row(select_pick([_sig()])[0])
        assert "next_day_pct" not in row


class TestSourceIsIntradayOnly:
    def test_no_next_day_pct_reference(self):
        """特征层物理上不得触碰次日标签（m029 语义隔离）。

        只检查**代码里的实际引用**（带引号的字面量 / SQL 视图名），
        不挡 docstring 里「不读 next_day_pct」这类纪律声明。
        """
        import inspect

        from scanner import crosssection_daily as cd

        src = inspect.getsource(cd)
        assert "v_cs_labeled" not in src
        assert '"next_day_pct"' not in src
        assert "'next_day_pct'" not in src


class TestNotes:
    def test_pick_note_states_thresholds(self):
        n = pick_note()
        assert f"{CS_PICK_MIN_SEEN}" in n
        assert f"{CS_PICK_MAX_PCT:g}" in n
        assert f"{CS_PICK_MIN_MAIN_NET/1e4:g}" in n
        assert "不进飞书" in n

    def test_gate_note_mentions_no_padding(self):
        n = pick_gate_note(3)
        assert "3" in n
        assert "不硬凑" in n
