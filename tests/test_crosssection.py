"""横截面异动观察层测试（`scanner/crosssection.py`，2026-11-13）。

全离线：东财取数用 monkeypatch 顶替，时钟用假 `_clock`，库用 `:memory:` +
生产迁移单源 `run_migrations`。覆盖设计要求的 8 类行为：差分口径/有效行过滤/
榜内排除/跨源价差/陈旧轮/预热/落库淘汰/开关接线，外加 `force=True` 缓存语义。
"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime
from datetime import timedelta as _td

import pytest

import scanner.crosssection as cs
import scanner.crosssection_store as cs_store
import scanner.crosssection_view as cs_view
import scanner.market_extra as me
import scanner.offboard_watch as cs_offboard
from scanner.config import BEIJING_TZ, CS_PICK_STICKY_ROUNDS, now_beijing
from scanner.db.migrations import run_migrations
from scanner.offboard_watch import _save_klines
from scanner.trading_session import is_trading_day

# 假时钟起点：2026-11-13（周五）10:00:00 北京时间；每轮 +60s。
_T0 = datetime(2026, 11, 13, 10, 0, 0, tzinfo=BEIJING_TZ).timestamp()

STABLE = [f"30{i:04d}" for i in range(1, 20)]  # 300001..300019（19 只横盘票）
ROCKET = "300999"  # 每轮 +1%、成交额增量递增的「异动票」

_INITIAL_STATE = copy.deepcopy(cs._state)


@pytest.fixture
def db():
    """内存库：生产迁移单源（m027 会建 crosssection_signal）。

    先建迁移清单会 ALTER 的既有表（与 tests/test_offboard_watch.py 同款），
    否则 m001/m002 等会因表不存在而失败。
    """
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE appearances (symbol TEXT, name TEXT, date TEXT)")
    conn.execute("CREATE TABLE market_extra_cache (symbol TEXT, data_type TEXT, date TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE recommendations (symbol TEXT, date TEXT)")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    run_migrations(conn, verbose=False)
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _offline(monkeypatch, db):
    """每个用例：清进程状态 + 交易时段恒真 + 时钟可推进。"""
    cs._ring.clear()
    cs._state.clear()
    cs._state.update(copy.deepcopy(_INITIAL_STATE))
    monkeypatch.setattr(cs, "is_trading_time", lambda now=None: True)
    monkeypatch.setattr(cs, "CS_ENABLED", True)
    # 现有用例全部针对「东财全量 + 环形缓冲差分」这条路径（测的是差分/分位/陈旧判定），
    # 故强制走 eastmoney 源；雪球源有独立的类单独覆盖（TestXueqiuSource）。
    monkeypatch.setattr(cs, "CS_SOURCE", "eastmoney")
    yield
    cs._ring.clear()


def _payload(stable_volume_base: int, round_no: int) -> dict[str, dict]:
    """构造一轮东财全集 payload（6 位码 → 报价快照同结构）。"""
    out: dict[str, dict] = {}
    for i, code in enumerate(STABLE):
        out[code] = {
            "price": 10.0,
            "percent": 0.0,
            # volume 每轮都变 ⇒ 正常轮不会被陈旧判定误伤
            "volume": stable_volume_base + round_no * 1000 + i * 10,
            "amount": 1e8 + round_no * 1e6 + i,
            "vol_ratio": 1.0 + i * 0.01,
            "name": f"稳{i}",
            "main_pct": 1.0,
            "main_net": 1.0e6 + i,
        }
    price = 10.0 * (1.01 ** (round_no - 1))
    out[ROCKET] = {
        "price": price,
        "percent": (price / 10.0 - 1) * 100,
        "volume": 2_000_000 + round_no * 5000,
        # 增量 = 1e6 * round_no（递增 ⇒ amount_surge > 1）
        "amount": 5e7 + 1e6 * round_no * (round_no + 1) / 2,
        "vol_ratio": 3.0,
        "name": "火箭",
        "main_pct": 5.0,
        "main_net": 8.0e7,
    }
    return out


class _Feed:
    """按轮次产出 payload；`freeze=True` 时重复上一轮（模拟上游快照未更新）。"""

    def __init__(self):
        self.round_no = 0
        self.freeze = False
        self.last: dict[str, dict] | None = None

    def next(self) -> dict[str, dict]:
        if not self.freeze:
            self.round_no += 1
            self.last = _payload(1_000_000, self.round_no)
        assert self.last is not None
        return copy.deepcopy(self.last)


def _install_feed(monkeypatch, feed: _Feed, calls: list[int] | None = None):
    def _fake(*, force: bool = False):
        if calls is not None:
            calls.append(1)
        return feed.next()

    monkeypatch.setattr(me, "fetch_fund_flow_rank", _fake)


def _advance(monkeypatch, round_idx: int) -> None:
    monkeypatch.setattr(cs, "_clock", lambda: _T0 + round_idx * 60)


def _run_rounds(monkeypatch, db, feed: _Feed, n: int, board=None, start: int = 0) -> dict:
    health = {}
    for i in range(n):
        _advance(monkeypatch, start + i)
        health = cs.observe(db, board or [])
    return health


def _rows(db):
    return db.execute("SELECT symbol, round_seq, pct_rank FROM crosssection_signal").fetchall()


# ── 1. 差分口径 + p95 ──


class TestSpeedAndPercentile:
    def test_speed_windows_match_60s_rounds(self, monkeypatch, db):
        feed = _Feed()
        calls: list[int] = []
        _install_feed(monkeypatch, feed, calls)
        h = _run_rounds(monkeypatch, db, feed, 6)

        assert calls == [1] * 6, "每轮都应强制取一次新快照（TTL 60s > 55s）"
        assert h["warmup"] is True and h["signals"] == 1
        assert cs._state["last_signals"][0]["amount"] > 0, "画像占额的分母必须进信号（只展示、不落库）"

        rows = db.execute(
            "SELECT symbol, price, speed_1, speed_3, speed_5, amount_surge, pct_rank FROM crosssection_signal"
        ).fetchall()
        assert len(rows) == 1
        sym, _price, s1, s3, s5, surge, pct = rows[0]
        assert sym == "SZ" + ROCKET
        # 60s 一轮 ⇒ 折算到每分钟后 = 原始涨跌幅
        assert s1 == pytest.approx(1.0, rel=1e-9)
        assert s3 == pytest.approx((1.01**3 - 1) * 100, rel=1e-9)
        assert s5 == pytest.approx((1.01**5 - 1) * 100, rel=1e-9)
        assert surge == pytest.approx(1.5, rel=1e-6)  # 6e6 ÷ avg(5e6,4e6,3e6)
        assert pct >= cs.CS_P95

    def test_invalid_rows_do_not_enter_cross_section(self, monkeypatch, db):
        feed = _Feed()

        def _fake(*, force: bool = False):
            p = feed.next()
            # 停牌 / 未发行 / 无成交：三种 0 值都不得进入有效行，也不当分位分母
            p["300901"] = {"price": 0.0, "percent": 0.0, "volume": 0.0, "amount": 0.0, "vol_ratio": 99.0}
            p["300902"] = {"price": 12.0, "percent": 5.0, "volume": 0.0, "amount": 1e8, "vol_ratio": 99.0}
            p["300903"] = {"price": 12.0, "percent": 5.0, "volume": 1e6, "amount": 0.0, "vol_ratio": 99.0}
            return p

        monkeypatch.setattr(me, "fetch_fund_flow_rank", _fake)
        h = _run_rounds(monkeypatch, db, feed, 6)

        assert h["valid_rows"] == 20, "只有 20 只有效行（19 横盘 + 火箭）"
        symbols = {r[0] for r in _rows(db)}
        assert not symbols & {"SZ300901", "SZ300902", "SZ300903"}

    def test_st_rows_are_excluded(self, monkeypatch, db):
        feed = _Feed()

        def _fake(*, force: bool = False):
            p = feed.next()
            for code, name in (
                ("300904", "ST华测"),
                ("300905", "*ST凯撒"),
                ("300906", "天龙退"),
            ):
                p[code] = {
                    "price": 12.0,
                    "percent": 9.0,
                    "volume": 9e6,
                    "amount": 9e8,
                    "vol_ratio": 9.0,
                    "name": name,
                }
            return p

        monkeypatch.setattr(me, "fetch_fund_flow_rank", _fake)
        h = _run_rounds(monkeypatch, db, feed, 6)

        assert h["valid_rows"] == 20, "ST/*ST/退市票不算有效行，也不占分位分母"
        assert h["signals"] == 1
        symbols = {r[0] for r in _rows(db)}
        assert not symbols & {"SZ300904", "SZ300905", "SZ300906"}
        assert all(s["name"] != "ST华测" for s in cs._state["last_signals"])


# ── 2. 榜内排除 + 跨源价差 ──


class TestBoardAndDivergence:
    def _six_rounds(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 5)
        return feed

    def test_board_symbol_is_excluded_from_signals(self, monkeypatch, db):
        self._six_rounds(monkeypatch, db)
        row = _payload(1_000_000, 6)["300999"]
        board = [{"symbol": "300999", "current": row["price"], "percent": row["percent"]}]
        _advance(monkeypatch, 5)
        h = cs.observe(db, board)

        assert h["signals"] == 0, "榜内票只作跨源校验样本，不产出「榜外异动」"
        assert _rows(db) == []
        assert h["divergence"] == pytest.approx(0.0, abs=1e-9)
        assert h["divergence_ok"] is True

    def test_cross_source_divergence_over_tolerance_reported(self, monkeypatch, db):
        self._six_rounds(monkeypatch, db)
        row = _payload(1_000_000, 6)["300999"]
        board = [{"symbol": "300999", "current": row["price"] * 1.05, "percent": row["percent"] + 4.0}]
        _advance(monkeypatch, 5)
        h = cs.observe(db, board)

        assert h["divergence"] > cs.CS_DIVERGENCE_TOL
        assert h["divergence_ok"] is False
        assert h["signals"] == 0


# ── 3. 陈旧轮 ──


class TestStale:
    def test_identical_round_skips_signals(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 6)
        before = _rows(db)
        assert len(before) == 1

        feed.freeze = True  # 第 7 轮与第 6 轮逐字段相同
        _advance(monkeypatch, 6)
        h = cs.observe(db, [])

        assert h["state"] == "stale" and h["stale_round"] is True
        assert h["stale_rounds"] == 1
        assert _rows(db) == before, "陈旧轮不得产出新信号"
        assert "陈旧轮" in cs.format_terminal_block()


# ── 4. 预热 ──


class TestWarmup:
    def test_no_signal_before_six_rounds(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        h = _run_rounds(monkeypatch, db, feed, 5)

        assert h["warmup"] is False and h["signals"] == 0
        assert _rows(db) == []
        block = cs.format_terminal_block()
        assert "预热中 5/6" in block
        assert block.startswith("≡")

    def test_signal_on_sixth_round(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 5)
        feed.freeze = False
        _advance(monkeypatch, 5)
        h = cs.observe(db, [])
        assert h["warmup"] is True and h["signals"] == 1


# ── 5. 落库 + 轮次淘汰 ──


class TestPersistence:
    def test_keep_days_prunes_old_dates(self, monkeypatch, db):
        """淘汰按**天**保留（2026-11-19 从「50 轮」改）：整日轮次全留，跨日历史不再截断。"""
        monkeypatch.setattr(cs_store, "CS_KEEP_DAYS", 1)  # 写侧已拆到 store 模块
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 8)  # 第 6/7/8 轮各产出一轮信号（同一天）

        # 同属一天的 3 轮全部保留（轮级淘汰已废）
        rounds = [
            r[0] for r in db.execute("SELECT DISTINCT round_seq FROM crosssection_signal ORDER BY round_seq").fetchall()
        ]
        assert rounds == [100500, 100600, 100700]

        # 超出保留天数的旧日期**整日**淘汰
        db.execute(
            "INSERT INTO crosssection_signal(date, round_seq, symbol, updated_at) "
            "VALUES('2026-08-01', 1, 'SZ300001', 'x')"
        )
        db.commit()
        _run_rounds(monkeypatch, db, feed, 1, start=8)  # 再跑一轮触发淘汰
        dates = [r[0] for r in db.execute("SELECT DISTINCT date FROM crosssection_signal").fetchall()]
        assert "2026-08-01" not in dates, "超出 CS_KEEP_DAYS 的日期必须整日淘汰"

    def test_main_net_persisted(self, monkeypatch, db):
        """m028：快照自带的 main_net 落库（画像「主力资金」段的离线回放依据）。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 6)
        row = db.execute("SELECT main_net FROM crosssection_signal WHERE symbol=?", ("SZ" + ROCKET,)).fetchone()
        assert row is not None and row[0] == pytest.approx(8.0e7)

    def test_main_net_filled_from_f62_when_screener_omits_it(self, monkeypatch, db):
        """主力资金单源（2026-11-20）：雪球快照不带资金字段 ⇒ 从 market_extra_cache 的 f62 补。

        回归哨兵：曾把 screener 的 main_net_inflows 当净额，实测 42% 符号相反。
        """
        _advance(monkeypatch, 0)  # 先锁假时钟，否则 _now() 用真实日期与 observe 的 today 错位
        day = cs._now().date().isoformat()
        db.execute(
            "INSERT INTO market_extra_cache(symbol,date,data_type,payload_json) VALUES(?,?,?,?)",
            ("SZ" + ROCKET, day, "fund_flow", json.dumps({"main_net": -8.0e6})),
        )
        db.commit()

        feed = _Feed()

        def _fake_snapshot(*, force: bool = False):
            payload = feed.next()
            payload[ROCKET]["main_net"] = None  # 模拟雪球路径：只有 main_net_inflows，未映射
            return payload

        monkeypatch.setattr(cs, "fetch_crosssection_snapshot", _fake_snapshot)
        for i in range(6):
            _advance(monkeypatch, i)
            cs.observe(db, [])
        row = db.execute("SELECT main_net FROM crosssection_signal WHERE symbol=?", ("SZ" + ROCKET,)).fetchone()
        assert row is not None and row[0] == pytest.approx(-8.0e6), "必须从 f62 取净额（含符号）"

    def test_merge_main_net_f62_keeps_snapshot_value_and_fails_open(self, db):
        """已有值保留（东财路径），缺失 fail-open（雪球路径且 DB 无该票）。"""
        day = cs._now().date().isoformat()
        db.execute(
            "INSERT INTO market_extra_cache(symbol,date,data_type,payload_json) VALUES(?,?,?,?)",
            ("SZ300001", day, "fund_flow", json.dumps({"main_net": 1.5e6})),
        )
        db.commit()
        symbols = {
            "SZ300001": {"main_net": None},  # 空 ⇒ 从 f62 补
            "SZ300002": {"main_net": 7.0e6},  # 东财快照自带 ⇒ 保留
            "SZ300003": {"main_net": None},  # DB 也没 ⇒ fail-open 留 None
        }
        filled = cs._merge_main_net_f62(db, symbols, day)
        assert filled == 1
        assert symbols["SZ300001"]["main_net"] == pytest.approx(1.5e6)
        assert symbols["SZ300002"]["main_net"] == pytest.approx(7.0e6)
        assert symbols["SZ300003"]["main_net"] is None

    def test_persist_hydrates_after_restart(self, monkeypatch, db):
        """重启后 persist 从 DB 恢复（2026-11-19 修）：不恢复则每次重启持续组都空，
        要重新攒满 CS_PERSIST_MIN 轮才出现（用户实测的问题）。

        m032 起恢复值优先取落库的进程内计数（NULL 老行回退行数），与写侧同源 ——
        本例每轮都落库 ⇒ 两者相等；差额场景见 test_hydrate_persist_prefers_stored_count。
        """
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)  # 展示闸已拆到 view 模块
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 10)  # 6~10 轮产出信号 ⇒ persist=5

        # 模拟重启：进程内状态全清（环形缓冲 / persist / 当日标记）
        cs._ring.clear()
        cs._state["persist"] = {}
        cs._state["date"] = ""
        cs._state["last_signals"] = []

        # 东财路径重启后仍有 6 轮预热（生产走雪球原生涨速无预热，首轮即恢复）；
        # 轮数控在 ROCKET 封板（≈第 18 轮 +19.5%）之前，否则会被封板剔除。
        _run_rounds(monkeypatch, db, feed, 6, start=10)
        block = cs.format_terminal_block()
        assert "持续 " in block, f"重启后持续组该直接出现（persist 已从 DB 恢复）：\n{block}"
        assert f"SZ{ROCKET}" in block
        # 不恢复则本轮 persist=1（中间带不展示）；恢复后串联为 5+1=6
        assert "持续6轮" in block, "恢复值与新一轮累计应串联（5+1=6）"

    def test_hydrate_persist_prefers_stored_count(self, db):
        """m032：落库 3 行但进程内计数 5/6/7 ⇒ 重启恢复必须用 7，不能用行数 3。

        2026-12-10 北鼎股份：若按行数恢复，重启后偏小基数会继续落库、永久带偏新数据。
        """
        day = "2026-12-10"
        db.executemany(
            "INSERT OR REPLACE INTO crosssection_signal "
            "(date, round_seq, symbol, name, price, percent, persist, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (day, 100000 + i * 100, "SZ300824", "北鼎", 9.2, 0.5, p, "x")
                for i, p in enumerate((5, 6, 7))
            ],
        )
        db.commit()
        assert cs_store._hydrate_persist(db, day) == {"SZ300824": 7}

    def test_hydrate_persist_falls_back_when_stored_null(self, db):
        """存量老行 persist 为 NULL ⇒ 回退 COUNT(DISTINCT round_seq)，不停摆。"""
        day = "2026-12-10"
        db.executemany(
            "INSERT OR REPLACE INTO crosssection_signal "
            "(date, round_seq, symbol, name, price, percent, persist, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(day, 100000 + i * 100, "SZ300824", "北鼎", 9.2, 0.5, None, "x") for i in range(3)],
        )
        db.commit()
        assert cs_store._hydrate_persist(db, day) == {"SZ300824": 3}

    def test_hydrate_persist_fail_open_without_table(self):
        """表未建（m027 未应用）/查询失败 ⇒ {}（退化为从零计数，不阻断 observe）。"""
        bare = sqlite3.connect(":memory:")
        try:
            assert cs._hydrate_persist(bare, "2026-11-13") == {}
        finally:
            bare.close()

    def test_rows_carry_required_columns(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 6)
        row = db.execute(
            "SELECT date, round_seq, symbol, name, price, percent, speed_1, speed_3, "
            "speed_5, amount_surge, vol_ratio, pct_rank, updated_at FROM crosssection_signal"
        ).fetchone()
        assert row is not None
        assert row[0] == "2026-11-13"
        assert row[1] == 100500  # 第 6 轮（时钟 10:05）
        assert row[2] == "SZ" + ROCKET
        assert row[3] == "火箭"
        assert all(v is not None for v in row[4:12])
        assert row[12].startswith("2026-11-13T10:05:00")


# ── 6. 开关 / 接线 fail-open ──


class TestWiring:
    def test_disabled_switch_does_not_call_observe(self, monkeypatch):
        import unified_scanner as us

        calls: list[int] = []
        monkeypatch.setattr(us.crosssection, "CS_ENABLED", False)
        monkeypatch.setattr(us.crosssection, "observe", lambda *a, **k: calls.append(1))
        us._observe_crosssection(None, None, [])
        assert calls == []

    def test_enabled_switch_calls_observe(self, monkeypatch):
        import unified_scanner as us

        calls: list[int] = []
        monkeypatch.setattr(us.crosssection, "CS_ENABLED", True)
        monkeypatch.setattr(us.crosssection, "observe", lambda *a, **k: calls.append(1))
        monkeypatch.setattr(us.crosssection, "backfill_next_day", lambda *a, **k: 0)
        us._observe_crosssection(None, None, [{"symbol": "SZ300001"}])
        assert calls == [1]

    def test_observe_failure_is_swallowed_at_wiring(self, monkeypatch):
        import unified_scanner as us

        def _boom(*a, **k):
            raise OSError("eastmoney down")

        monkeypatch.setattr(us.crosssection, "CS_ENABLED", True)
        monkeypatch.setattr(us.crosssection, "observe", _boom)
        us._observe_crosssection(None, None, [])  # 不得抛出

    def test_disabled_observe_is_noop(self, monkeypatch):
        monkeypatch.setattr(cs, "CS_ENABLED", False)
        calls: list[int] = []
        monkeypatch.setattr(me, "fetch_fund_flow_rank", lambda **k: calls.append(1) or {})
        h = cs.observe(None, [])
        assert calls == [] and h["state"] == "disabled"
        assert cs.format_terminal_block() == ""


# ── 7. fetch_fund_flow_rank(force=True) 语义 ──


class TestForceFetch:
    def _fake_fetch(self, monkeypatch, calls):
        def _f(timeout, codes=None):
            calls.append(1)
            return {"300001": {"price": 10.0}}, False, ""

        monkeypatch.setattr(me, "_fetch_fund_flow_bounded", _f)

    def test_force_skips_ttl_and_still_writes_cache(self, monkeypatch):
        me.reset_extra_cache()
        calls: list[int] = []
        self._fake_fetch(monkeypatch, calls)
        try:
            me.fetch_fund_flow_rank()
            assert len(calls) == 1
            me.fetch_fund_flow_rank()  # 300s TTL 命中，不再请求
            assert len(calls) == 1
            me.fetch_fund_flow_rank(force=True)  # 跳过 TTL
            assert len(calls) == 2
            me.fetch_fund_flow_rank()  # force 的结果已写回缓存 ⇒ 仍命中
            assert len(calls) == 2
        finally:
            me.reset_extra_cache()


# ── 8. CLI（离线只读）──


class TestCLI:
    def test_health_runs_offline(self, monkeypatch, db, capsys):
        import scanner.db.schema as schema_mod

        monkeypatch.setattr(schema_mod, "get_conn", lambda *a, **k: db)
        assert cs.main(["--health", "--date", "2026-11-13"]) == 0
        out = capsys.readouterr().out
        # 进程内字段属**本 CLI 进程**（新进程 ⇒ 初始值），必须写明，否则会被读成
        # 「运行中的扫描器 state=no_data」这种假故障。
        assert "本 CLI 进程状态" in out
        assert "≠ 运行中扫描器" in out

    def test_default_prints_latest_round(self, monkeypatch, db, capsys):
        db.execute(
            "INSERT INTO crosssection_signal("
            "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
            "amount_surge, vol_ratio, pct_rank, main_net, next_day_pct, updated_at) VALUES("
            "'2026-11-13', 100600, 'SZ300999', '火箭', 10.5, 5.0, 1.0, 3.0, 5.0, 1.5, 3.0, 1.0, "
            "8.0e7, NULL, 'x')"
        )
        db.commit()
        import scanner.db.schema as schema_mod

        monkeypatch.setattr(schema_mod, "get_conn", lambda *a, **k: db)
        assert cs.main(["--date", "2026-11-13"]) == 0
        out = capsys.readouterr().out
        assert "SZ300999" in out and "100600" in out


# ── 9. 层内一致性判据（2026-11-16）──
#
# 这三条判据的**唯一数据源是本层自算字段**（环形缓冲差分 / 成交额增量）。
# 它们的存在理由是：用户要「在区域展示时就直接看到」，不必另跑命令；
# 且必须**不引入任何外部区域**（榜单/资金流缓存/B 段）的数据 ——
# 本层的存在理由就是与榜单解耦，借外部数据等于把滞后加回来。


class TestConsistency:
    """`_consistency`：1m/3m/5m 是否同号。"""

    def test_all_positive(self):
        assert cs._consistency(0.5, 1.0, 1.5) == "全正"

    def test_all_negative(self):
        assert cs._consistency(-0.5, -1.0, -1.5) == "全负"

    def test_mixed_signs(self):
        assert cs._consistency(0.5, -1.0, 1.5) == "混合"

    def test_zero_is_not_positive(self):
        # 0 不算「朝上走」：三窗口必须严格同号才算一致
        assert cs._consistency(0.0, 1.0, 1.5) == "混合"

    def test_missing_value_degrades_to_mixed(self):
        # 不足 5 轮快照时 speed_5 为 None ⇒ 无法判定，保守记「混合」
        assert cs._consistency(0.5, 1.0, None) == "混合"

    def test_nan_degrades_to_mixed(self):
        assert cs._consistency(0.5, 1.0, float("nan")) == "混合"


class TestVolumePrice:
    """`_volume_price`：放量是否伴随价格。"""

    def test_cooperating(self):
        # 放量（>1×）且 1m 在涨
        assert cs._volume_price(2.0, 0.3) == "配合"

    def test_divergence(self):
        # 明显放量（>2×）但 1m 不涨 ⇒ 滞涨/派发嫌疑
        assert cs._volume_price(3.0, 0.0) == "背离"
        assert cs._volume_price(3.0, -0.2) == "背离"

    def test_neutral_when_surge_mild(self):
        assert cs._volume_price(0.5, 0.3) == "—"

    def test_neutral_when_missing(self):
        assert cs._volume_price(None, 0.3) == "—"
        assert cs._volume_price(2.0, None) == "—"


class TestPersistCounter:
    """持续性计数器：当日出现过几轮，跨日清零。"""

    def test_persist_accumulates_across_rounds(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        # 预热 6 轮后才出信号；ROCKET 每轮都在
        _run_rounds(monkeypatch, db, feed, 7)
        with cs._lock:
            sigs = list(cs._state["last_signals"])
            persist = dict(cs._state["persist"])
        assert sigs, "预热后应有信号"
        rocket = [s for s in sigs if s["symbol"] == "SZ" + ROCKET]
        assert rocket, "ROCKET 应在信号里"
        # 出现轮次应随轮数增长（>=2 而不是恒为 1）
        assert rocket[0]["persist"] >= 2
        assert persist.get("SZ" + ROCKET, 0) >= 2

    def test_persist_resets_on_new_day(self, monkeypatch, db):
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 7)
        with cs._lock:
            before = dict(cs._state["persist"])
        assert before, "跨日前应有累计"

        # 推进到次日（跨日重置分支）
        next_day = _T0 + 24 * 3600
        monkeypatch.setattr(cs, "_clock", lambda: next_day)
        cs.observe(db, [])
        with cs._lock:
            after = dict(cs._state["persist"])
        # 跨日先清空再累计本轮 ⇒ 不可能保留昨天的轮次数
        assert all(v <= 1 for v in after.values()), f"跨日未清零: {after}"

    def test_signal_carries_reentries_field(self, monkeypatch, db):
        """重进次数随信号下发（画像单源取它），缺轮次也不能 KeyError。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 7)
        assert cs._state["last_signals"], "预热后应有信号"
        assert all("reentries" in s for s in cs._state["last_signals"])

    def test_reentry_state_hydrates_from_rounds_with_gaps(self, db):
        """离开持续组一轮后再回来 = 重进 1 次；首次进入不计。

        按 round_seq 逐轮用「截至该轮的累计 persist」重建，不能拿全日总数当当时的持续性。
        """
        day = "2026-12-02"
        # round_seq 是 HHMMSS，60s 一轮 ⇒ 100100 / 100200 / ...
        rows = [
            (day, 100000 + i * 100, "SZ300999", "回锅", 10.0, 1.0, 0.99, 8e6, "2026-12-02T10:00:00+08:00")
            for i in range(1, 9)
            if i != 6  # 第 6 轮缺位 ⇒ 第 7 轮是「重进」
        ]
        db.executemany(
            "INSERT OR REPLACE INTO crosssection_signal"
            "(date,round_seq,symbol,name,price,percent,pct_rank,main_net,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            rows,
        )
        db.commit()

        reentries, seen, prev = cs._hydrate_reentry_state(db, day)
        assert seen == {"SZ300999"}
        assert prev == {"SZ300999"}
        assert reentries["SZ300999"] == 1

    def test_reentry_hydrate_prefers_stored_persist(self, db):
        """m032：重进恢复按落库进程内计数判持续组（落库 4 行、count 5/6/7/8）。

        第 5 轮缺位、第 6 轮回来：落库口径下此前已进组 ⇒ 记重进 1 次；
        若按行数 cum（1..4 未达门槛）⇒ 会把重进误判成首次进入。
        """
        day = "2026-12-02"
        db.executemany(
            "INSERT OR REPLACE INTO crosssection_signal "
            "(date, round_seq, symbol, name, price, percent, main_net, persist, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (day, 100000 + i * 100, "SZ300999", "票", 10.0, 1.0, 8e6, 4 + i, "x")
                for i in (1, 2, 3, 4, 6)  # 第 5 轮缺位
            ],
        )
        db.commit()

        reentries, seen, prev = cs._hydrate_reentry_state(db, day)
        assert seen == {"SZ300999"}
        assert prev == {"SZ300999"}
        assert reentries["SZ300999"] == 1


class TestStickyPick:
    """**粘性窗口**（2026-12-08 方案 A）：今日优选的候选来源。

    背景：p95 是每轮重算的横截面相对排名 ⇒ 票涨速回落就掉出前 5%，从候选消失。
    实测 2026-12-08：君亭酒店(+3.5%/在榜67轮/主力+1967万) 等完全合格的票
    因掉榜而消失 ⇒ 「今日优选（0 只）」。
    ⇒ 候选 = 当轮 p95+ ∪ 最近 `CS_PICK_STICKY_ROUNDS` 轮内曾进 p95+ 的票。
    """

    def test_candidate_builder_does_not_deadlock(self):
        """🔴 `_build_pick_candidates` 自取 `_lock` ⇒ 调用处**不能**在锁内调它。

        `threading.Lock` 不可重入 ⇒ 锁内调用直接死锁（测试会整个卡死）。
        本守卫用「超时即失败」的方式把这类回归挡住。
        """
        import threading

        done = threading.Event()

        def _run():
            cs._build_pick_candidates([])
            done.set()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert done.wait(timeout=5), "_build_pick_candidates 卡死（多半是在锁内调用）"

    def test_sticky_row_survives_after_leaving_p95(self, monkeypatch):
        """票掉出 p95+ 后，在宽限轮次内**仍**是候选，并标出掉榜轮数。"""
        sig = {
            "symbol": "SZ300001", "name": "掉榜票", "price": 10.0, "percent": 3.0,
            "main_net": 5e6, "persist": 60, "pct_rank": 0.99,
        }
        monkeypatch.setitem(cs._state, "sticky", {"SZ300001": {"row": dict(sig), "round_no": 10}})
        monkeypatch.setitem(cs._state, "round_no", 11)
        out = cs._build_pick_candidates([])   # 当轮无信号（票已掉榜）
        assert len(out) == 1
        assert out[0]["symbol"] == "SZ300001"
        assert out[0]["pick_stale_rounds"] == 1, "必须标出掉榜轮数（快照不是当前值）"

    def test_sticky_expires_after_window(self, monkeypatch):
        """超出宽限轮次 ⇒ 不再是候选（不能无限期留存僵尸票）。"""
        sig = {"symbol": "SZ300001", "name": "僵尸票", "price": 10.0, "percent": 3.0,
               "main_net": 5e6, "persist": 60, "pct_rank": 0.99}
        monkeypatch.setitem(cs._state, "sticky", {"SZ300001": {"row": dict(sig), "round_no": 1}})
        monkeypatch.setitem(cs._state, "round_no", 1 + CS_PICK_STICKY_ROUNDS + 1)
        assert cs._build_pick_candidates([]) == []

    def test_current_signals_have_no_stale_marker(self, monkeypatch):
        """当轮在榜的票 `pick_stale_rounds=0`（不标掉榜）。"""
        monkeypatch.setitem(cs._state, "sticky", {})
        monkeypatch.setitem(cs._state, "round_no", 3)
        sig = {"symbol": "SZ300002", "name": "在榜票", "price": 10.0, "percent": 3.0,
               "main_net": 5e6, "persist": 60, "pct_rank": 0.99}
        out = cs._build_pick_candidates([dict(sig)])
        assert len(out) == 1 and out[0]["pick_stale_rounds"] == 0

    def test_profile_marks_stale_pick(self):
        """画像标「掉榜N轮」（免得把旧快照读成现价）。"""
        base = {"percent": 3.0, "consistency": "全正", "volume_price": "配合", "persist": 60,
                "main_net": 5e6}
        assert "掉榜" not in cs_view.profile_text(base)
        assert "掉榜" not in cs_view.profile_text({**base, "pick_stale_rounds": 0})
        assert cs_view.profile_text({**base, "pick_stale_rounds": 3}).count("掉榜3轮") == 1


class TestActDays:
    """**跨日活跃维度** `act_days_10`（2026-12-08 用户决策：「最近几日活跃有辨识度」）。

    口径：近 CS_ACT_WINDOW_DAYS 个「本层有信号的交易日」里，该票进过 p95+ 的天数，
    **不含当日**（当日出现是今天的事，不是「近日」）。
    """

    @staticmethod
    def _seed(conn, pairs):
        conn.executemany(
            "INSERT OR REPLACE INTO crosssection_signal"
            "(date, round_seq, symbol, name, price, percent, pct_rank, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            [(d, 100000 + i, sym, "t", 10.0, 1.0, 0.99, d) for i, (d, sym) in enumerate(pairs)],
        )
        conn.commit()

    def test_counts_distinct_prior_days_and_excludes_today(self, db):
        days = [f"2026-11-{d:02d}" for d in range(1, 13)]  # 12 个交易日
        today = days[-1]
        pairs = [(d, "D") for d in days[:10]]  # 铺满 10 个窗口交易日
        # A 在窗口内出现 3 天（其中一天出现两次也只算一天）；B 出现 1 天；C 只在今天出现
        pairs += [
            (days[0], "A"),
            (days[1], "A"),
            (days[1], "A"),  # 同日两次 ⇒ 只算一天
            (days[3], "A"),
            (days[5], "B"),
            (today, "C"),
        ]
        self._seed(db, pairs)
        by_sym, window, ready = cs_store._hydrate_act_history(db, today, 10)
        assert ready is True
        assert set(window) == set(days[:10]), "窗口 = 今天之前最近 10 个有信号的交易日"
        assert len(by_sym["A"]) == 3, "同一天多次出现只算一天"
        assert len(by_sym["B"]) == 1
        assert "C" not in by_sym, "当日出现不计入「近日」"

    def test_window_short_history_is_not_applicable(self, db):
        """跨日历史不足窗口 ⇒ 判据**不适用**（不是「0 天活跃」）。

        返回第三项 False ⇒ 上层 fail-open 放行，不静默清空优选池。
        """
        self._seed(db, [("2026-11-30", "A"), ("2026-12-01", "A")])
        by_sym, window, ready = cs_store._hydrate_act_history(db, "2026-12-02", 10)
        assert ready is False
        assert len(window) == 2

    def test_db_failure_is_fail_open(self, db):
        """查询失败 ⇒ 判据不适用（不阻断 observe），绝不能当成「0 天」。"""
        db.execute("DROP TABLE crosssection_signal")
        by_sym, window, ready = cs_store._hydrate_act_history(db, "2026-12-02", 10)
        assert ready is False
        assert by_sym == {}

    def test_signal_carries_act_days(self, monkeypatch, db):
        """信号带 `act_days_10`（画像与准入都要它）。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 7)
        sigs = cs._state["last_signals"]
        assert sigs, "预热后应有信号"
        assert all("act_days_10" in s for s in sigs)
        # 本层历史不足 10 个交易日 ⇒ 判据不适用 ⇒ None（不是 0）
        assert all(s["act_days_10"] is None for s in sigs)

    def test_profile_shows_act_segment(self):
        """画像多一段「活跃N天」（缺值整段省略，不写「0 天」）。"""
        base = {"percent": 4.2, "consistency": "全正", "volume_price": "配合", "persist": 70,
                "main_net": 4.213e7}
        assert "活跃" not in cs_view.profile_text(base)
        assert "活跃" not in cs_view.profile_text({**base, "act_days_10": None})
        assert cs_view.profile_text({**base, "act_days_10": 4}).startswith("启动位置，持续70轮，活跃4天")
        assert "活跃0天" in cs_view.profile_text({**base, "act_days_10": 0})


class TestTerminalBlockShowsJudgement:
    """`≡` 段直接展示层内判据，但**不再重印常量图例**（2026-12-03 精简）。

    旧版每 60s 重印 3 行图例（画像格式/排序/两道闸门）——1 条信号配 9 行说明，
    用户反馈「信息太多、太乱」。图例改由 docs/CROSSSECTION-TERMINAL-BLOCK.md 承载，
    面板靠 `snapshot_payload()` 的 note 字段展示；终端只留行内画像 + 首行剔除数。
    """

    def test_block_contains_judgement_columns(self, monkeypatch, db):
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)  # 展示闸已拆到 view 模块
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        # 12 轮：预热 6 轮后 ROCKET 持续入选 ⇒ persist 达 7 轮，落「持续」组（会展示）。
        _run_rounds(monkeypatch, db, feed, 12)
        block = cs.format_terminal_block()
        assert block.startswith("≡")
        # 摘要文字不得常驻：图例/排序/闸注一律不出现在终端块里。
        for legend in ("画像：位置", "排序：持续 > 新进", "展示资金闸：", "展示涨幅闸："):
            assert legend not in block, f"图例已移出终端（应只在 docs / 面板 note）：{legend}"
        # 判据仍在：每条信号带画像串（位置档，持续N轮；动向，资金）。
        assert "位置，持续" in block

    def test_header_carries_gate_cut_counts(self, monkeypatch, db):
        """闸剔除数必须留在首行：精简文字不能变成「静默少票」。"""
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        block = cs.format_terminal_block()
        header = block.splitlines()[0]
        assert header.startswith("≡ 横截面异动")
        # p95 是常量，已移出终端（面板 csSummary 仍显示）。
        assert "p95" not in header
        with cs._lock:
            sigs = list(cs._state["last_signals"])
        hidden_flow = sum(
            1 for s in sigs if cs._display_group(s) in (cs._GROUP_PERSIST, cs._GROUP_NEW) and not cs_view._display_flow_ok(s)
        )
        if hidden_flow:
            assert f"资金闸{hidden_flow}" in header

    def test_block_still_avoids_panel_delimiters(self, monkeypatch, db):
        """`≡` 块的续行不得以 `◆` / `—` 起头（否则污染 ai_digest/panel.py 解析）。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 7)
        block = cs.format_terminal_block()
        for line in block.splitlines()[1:]:
            assert not line.lstrip().startswith("◆")
            assert not line.lstrip().startswith("—")


class TestSignalRanking:
    """终端排序键：**展示分组**先于质量闸（2026-11-17 用户决策，见 config 注释）。"""

    def test_persist_group_beats_quality(self):
        # 持续组（persist>=CS_PERSIST_MIN）**整组在前** —— 哪怕它的质量层更差。
        # 理由：单轮窗口里「全正·配合」噪声极易达成，实测展示行相邻两轮重叠中位数 1/8，
        # 稳定的票被单轮噪声顶掉（用户原话「眼花缭乱不知道咋选」）。
        fresh_good = {
            "symbol": "SZ300001",
            "persist": 3,
            "pct_rank": 0.95,
            "amount_surge": 1.2,
            "vol_ratio": 1.0,
            "consistency": "全正",
            "volume_price": "配合",
        }
        steady_meh = {
            "symbol": "SZ300002",
            "persist": 9,
            "pct_rank": 0.999,
            "amount_surge": 3.0,
            "vol_ratio": 5.0,
            "consistency": "混合",
            "volume_price": "配合",
        }
        assert cs.signal_sort_key(steady_meh) < cs.signal_sort_key(fresh_good)

    def test_within_persist_group_quality_still_first(self):
        """同组内、同分位档内质量闸不变：5 轮 全正·配合 排在 6 轮 混合·— 之前。

        2026-11-26 档位插入后，跨档比较由分位档决定（见下一条测试），
        本条把两票放在同一档（都 0.95 边缘），确保质量层仍然生效。
        """
        good = {
            "symbol": "SZ300001",
            "persist": 5,
            "pct_rank": 0.95,
            "amount_surge": 1.2,
            "vol_ratio": 1.0,
            "consistency": "全正",
            "volume_price": "配合",
        }
        meh = {
            "symbol": "SZ300002",
            "persist": 6,
            "pct_rank": 0.96,
            "amount_surge": 3.0,
            "vol_ratio": 5.0,
            "consistency": "混合",
            "volume_price": "—",
        }
        assert cs.signal_sort_key(good) < cs.signal_sort_key(meh)

    def test_pct_band_beats_persist_and_quality_within_group(self):
        """持续组内分位档优先于质量/轮次（2026-11-26 实测定稿，2026-12-03 修正依据）：

        ⚠️ 旧依据「persist≥13×顶部 hit 7.97% > 强持续 6.14%」**方向是反的**，
        且用现口径复现不出（实测 8.8%，基准 9.6%）。2026-12-03 反向实测：
        persist 越大命中越差（5-10 轮 15.9% → 50+ 轮 1.2%）⇒ 反复进榜却没涨
        = 滞涨票。故分位档**只按档位本身**分层，不再让 persist 加分。
        """
        edge_strong_quality = {
            "symbol": "SZ300001",
            "persist": 9,
            "pct_rank": 0.95,
            "amount_surge": 1.2,
            "vol_ratio": 1.0,
            "consistency": "全正",
            "volume_price": "配合",
        }
        top_weak_quality = {**edge_strong_quality, "symbol": "SZ300002", "pct_rank": 0.995,
                            "consistency": "混合", "volume_price": "—"}
        assert cs.signal_sort_key(top_weak_quality) < cs.signal_sort_key(edge_strong_quality)

    def test_persist_does_not_boost_quality_rank(self):
        """**persist 不再给质量层加分，且排序改升序**（2026-12-03 反向实测修正）。

        旧逻辑：`persist >= 13` 时 `_quality_rank` 升到 3/4（双强/强持续），
        且排序键里 `-persist` 降序 —— 两处同向，都把「在榜上待得久」当优势。
        实测方向相反：反复进 p95+ 却始终没涨 = 滞涨票（hit 5.9% vs 基准 14.7%）。
        ⇒ persist 既不加质量分，也不再把久的顶到前面。
        """
        base = {"symbol": "SZ300001", "persist": 12, "pct_rank": 0.999,
                "consistency": "全正", "volume_price": "配合"}
        long_persist = {**base, "symbol": "SZ300002", "persist": 40}
        # 同一档（顶部）⇒ 质量层相同 ⇒ persist 不再制造质量优势
        assert cs_view._quality_rank(long_persist) == cs_view._quality_rank(base)
        # 排序键 persist 改升序 ⇒ 轮次少的排前、久的排后
        assert cs.signal_sort_key(base) < cs.signal_sort_key(long_persist)

    def test_within_same_tier_persist_then_pct(self):
        """同档内仍按 轮次 → pct → 额涌 → 量比 排（档位插在最前，档内旧序不变）。"""
        base = {
            "symbol": "SZ300001",
            "persist": 4,
            "pct_rank": 0.99,
            "amount_surge": 2.0,
            "vol_ratio": 1.5,
            "consistency": "全正",
            "volume_price": "配合",
        }
        less_persist = {**base, "symbol": "SZ300002", "persist": 3, "pct_rank": 0.999}
        lower_pct = {**base, "symbol": "SZ300003", "persist": 4, "pct_rank": 0.98}
        assert cs.signal_sort_key(base) < cs.signal_sort_key(lower_pct)
        # 档位优先：顶部(0.999, 3轮) 仍排在 中部(0.98, 4轮) 之前。
        assert cs.signal_sort_key(less_persist) < cs.signal_sort_key(lower_pct)


    def test_block_shows_sort_legend_and_observe_sorts(self, monkeypatch, db):
        """排序口径不打印，但排序本身仍按 `signal_sort_key` 执行（口径不靠图例保证）。"""
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)  # 展示闸已拆到 view 模块
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        block = cs.format_terminal_block()
        assert "排序：持续 > 新进" not in block
        assert "分位档" not in block
        with cs._lock:
            sigs = list(cs._state["last_signals"])
        assert sigs == sorted(sigs, key=cs.signal_sort_key)


class TestDisplayGrouping:
    """终端按「持续 / 新进」两组展示（2026-11-17 用户决策）。

    动因：`≡` 区每 60s 几乎整屏换新（实测展示行相邻两轮重叠中位数 1/8），
    读不出重点。分组只改**展示**：不增删票、不给方向、不改落库口径。
    """

    @staticmethod
    def _sig(symbol: str, *, persist: int, rank: float = 0.99) -> dict:
        return {
            "symbol": symbol,
            "name": "票" + symbol[-2:],
            "price": 10.0,
            "percent": 1.0,
            "speed_1": 0.1,
            "speed_3": 0.2,
            "speed_5": 0.3,
            "amount_surge": 2.0,
            "vol_ratio": 1.5,
            "pct_rank": rank,
            "consistency": "全正",
            "volume_price": "配合",
            "persist": persist,
        }

    def _render(self, sigs: list[dict]) -> str:
        sigs = sorted(sigs, key=cs.signal_sort_key)
        with cs._lock:
            cs._state["last_signals"] = sigs
        cs._set_health(enabled=True, state="ok", warmup=True, valid_rows=20, signals=len(sigs))
        return cs.format_terminal_block()

    def test_config_caps_sum_to_top_n(self):
        from scanner.config import CS_PERSIST_MIN, CS_TOP_N, CS_TOP_NEW, CS_TOP_PERSIST

        assert CS_TOP_PERSIST + CS_TOP_NEW == CS_TOP_N, "三处上限需同步改（展示总数不变）"
        assert CS_PERSIST_MIN > 1, "持续门必须严于「新进」（persist<=1）"
        assert CS_TOP_PERSIST >= 1 and CS_TOP_NEW >= 1

    def test_persist_group_printed_before_new_group(self):
        block = self._render(
            [
                self._sig("SZ300001", persist=1, rank=0.999),  # 新进（分位更高）
                self._sig("SZ300002", persist=7, rank=0.960),  # 持续（分位更低）
            ]
        )
        i_persist = block.index("持续 ")
        i_new = block.index("新进（")
        assert i_persist < i_new
        # 持续组逐行带序号（面板解析器靠「序号.」取行）；新进组是摘要行，无逐行序号
        assert "  1. SZ300002" in block
        assert "2. SZ300001" not in block
        assert "SZ300001" in block[i_new:]

    def test_persist_group_splits_into_pct_bands(self):
        """持续组内按 pct 档位切三段（2026-11-26）：顶部 → 中部 → 边缘，段名中文。"""
        block = self._render(
            [
                self._sig("SZ300101", persist=9, rank=0.995),  # 顶部
                self._sig("SZ300102", persist=8, rank=0.980),  # 中部
                self._sig("SZ300103", persist=7, rank=0.955),  # 边缘
            ]
        )
        i_top = block.index("顶部分位（1 只）")
        i_mid = block.index("中部分位（1 只）")
        i_edge = block.index("边缘分位（1 只）")
        assert i_top < i_mid < i_edge
        assert block.index("  1. SZ300101") < block.index("  2. SZ300102")
        assert block.index("  2. SZ300102") < block.index("  3. SZ300103")

    def test_mid_band_is_not_displayed_but_counted(self):
        # 中间组 = 2 <= persist < CS_PERSIST_MIN；新门槛 3 ⇒ 只有 persist=2 一档。
        block = self._render([self._sig("SZ300003", persist=2)])
        assert "SZ300003" not in block, "中间轮次属噪声带，不展示"
        assert "均不足" in block and "1 只" in block, "有信号却不展示时必须如实说明"

    def test_group_caps_are_enforced(self):
        from scanner.config import CS_TOP_NEW, CS_TOP_PERSIST

        persist = [self._sig(f"SZ30{i:04d}", persist=9 - i // 2) for i in range(1, 9)]
        fresh = [self._sig(f"SZ31{i:04d}", persist=1) for i in range(1, 6)]
        block = self._render(persist + fresh)
        shown = [ln for ln in block.splitlines() if ln.lstrip()[:1].isdigit()]
        # 新进组是摘要行（无序号前缀）⇒ 数据行只剩持续组
        assert len(shown) == CS_TOP_PERSIST
        # 每组各自的帽子生效：持续组的第 4 只不出现在块里；新进 5 只全在摘要行里
        assert block.count("SZ30") == CS_TOP_PERSIST
        assert block.count("SZ31") == CS_TOP_NEW

    def test_empty_persist_group_says_so(self):
        from scanner.config import CS_PERSIST_MIN
        block = self._render([self._sig("SZ300004", persist=1)])
        assert f"本轮无 ≥{CS_PERSIST_MIN} 轮持续票" in block
        assert "新进（" in block

    def test_flow_gate_keeps_falling_stock_with_inflow(self):
        """展示资金闸只看主力净额：当日大跌但净流入超阈的票照常占位。"""
        sig = {**self._sig("SZ300101", persist=7), "percent": -8.5, "main_net": 8e6}
        block = self._render([sig])
        assert "SZ300101" in block
        assert "主力+800万" in block

    def test_flow_gate_drops_positive_day_with_outflow(self):
        """主力净流出（即便当日上涨）不占终端展示位，但仍留在信号里。"""
        sig = {**self._sig("SZ300102", persist=7), "percent": 5.0, "main_net": -8e6}
        block = self._render([sig])
        assert "SZ300102" not in block
        assert "主力净流入不足" in block

    def test_flow_gate_drops_inflow_at_or_below_cap(self):
        """严格大于才放行：正好上限、以及更少的净流入都不占位。"""
        from scanner.crosssection import CS_DISPLAY_MIN_MAIN_NET

        for net in (CS_DISPLAY_MIN_MAIN_NET, CS_DISPLAY_MIN_MAIN_NET - 1e5):
            sig = {**self._sig("SZ300104", persist=7), "main_net": net}
            assert "SZ300104" not in self._render([sig])

    def test_flow_gate_fails_open_when_source_omits_main_net(self):
        """快照没给资金字段 ⇒ 不能把「没数据」当「流出」，照常展示。"""
        assert "SZ300103" in self._render([self._sig("SZ300103", persist=7)])

    def test_terminal_gate_line_uses_shared_note(self):
        """终端不重印闸注正文，但剔除数仍进首行；正文与面板 `display_flow_note` 同源。

        守卫意义：精简不能演化成「两边各写一份口径」——终端只留数字，
        语义文本单源仍是 `_flow_gate_note`（面板 note / docs 共用）。
        """
        sigs = [
            {**self._sig("SZ300105", persist=7), "main_net": 8e6},
            {**self._sig("SZ300106", persist=7), "main_net": -1e6},
        ]
        block = self._render(sigs)
        assert cs._flow_gate_note(1) not in block
        assert "资金闸1" in block.splitlines()[0]

    def test_group_headers_keep_panel_parsable(self):
        """组标题行不得被 `panel._CROSSSECTION_ROW_RE` 当数据行匹配。"""
        from scanner.ai_digest.panel import _CROSSSECTION_ROW_RE

        block = self._render(
            [
                self._sig("SZ300005", persist=8),
                self._sig("SZ300006", persist=1),
            ]
        )
        headers = [ln for ln in block.splitlines() if "（" in ln and "轮" in ln]
        assert headers, "应有组标题行"
        for ln in headers:
            assert _CROSSSECTION_ROW_RE.match(ln) is None, f"组标题被误认为数据行：{ln}"


# ── 9.5 次日标签回填（m028，2026-11-19）──
#
# 口径与 B 段同款（收盘→收盘，复用榜外 K 线池），三防呆缺一不可：
# ① 信号日 < 今天；② d 与 nxt 之间不得夹已登记交易日；③ nxt < today（盘中 bar 不冻结）。
# 动态取「今天之前最近 N 个交易日」当测试日期（不写死日期，避免随日历漂移）。


def _last_sessions(count: int) -> list[str]:
    """今天之前最近的 `count` 个交易日（升序；跳过周末/登记假日）。"""
    out: list[str] = []
    cur = now_beijing().date()
    while len(out) < count:
        cur -= _td(days=1)
        if is_trading_day(cur):
            out.append(cur.isoformat())
    return sorted(out)


def _bars_by_date(pairs: list[tuple[str, float]], volume: float = 2.0e6) -> list[dict]:
    """[(date, close)] → bar 列表（显式日期；与 tests/test_offboard_watch.py 同款）。"""
    out = []
    for i, (d, close) in enumerate(pairs):
        prev = pairs[i - 1][1] if i else close
        out.append(
            {
                "date": d,
                "open": round(prev, 4),
                "close": round(close, 4),
                "high": round(max(close, prev) * 1.004, 4),
                "low": round(min(close, prev) * 0.996, 4),
                "volume": volume,
                "percent": 0.0,
            }
        )
    return out


def _insert_cs_signal(db, sym: str, d: str, round_seq: int = 100500) -> None:
    db.execute(
        "INSERT INTO crosssection_signal(date, round_seq, symbol, name, price, percent, updated_at) "
        "VALUES(?,?,?,?,?,?, 'x')",
        (d, round_seq, sym, "票", 10.0, 1.0),
    )


class TestBackfillNextDay:
    """`backfill_next_day`：标签是行情事实，三防呆与 B 段同源（复用单源不复制）。"""

    def test_fills_adjacent_session_pct(self, db):
        """相邻交易日 → 回填；同一 (date,symbol) 的多轮行**全部**拿到同一标签。"""
        s1, s2 = _last_sessions(2)
        sym = "SZ300201"
        _save_klines(db, {sym: _bars_by_date([(s1, 10.0), (s2, 11.0)])}, now_beijing().date().isoformat())
        _insert_cs_signal(db, sym, s1, round_seq=100500)
        _insert_cs_signal(db, sym, s1, round_seq=100600)  # 同日第二轮

        assert cs.backfill_next_day(db, None) == 1  # 按 (date,symbol) 算一次
        rows = db.execute(
            "SELECT round_seq, next_day_pct FROM crosssection_signal WHERE date=? AND symbol=? ORDER BY round_seq",
            (s1, sym),
        ).fetchall()
        assert len(rows) == 2
        assert all(r[1] == pytest.approx(10.0) for r in rows), f"多轮行必须全部拿到标签：{rows}"

    def test_skips_when_interleaved_session(self, db):
        """防呆②：d 与 nxt 之间夹已登记交易日（可能停牌）⇒ 验不了「次日」就不产出。"""
        s1, _s2, s3 = _last_sessions(3)
        sym = "SZ300201"
        _save_klines(db, {sym: _bars_by_date([(s1, 10.0), (s3, 11.0)])}, now_beijing().date().isoformat())
        _insert_cs_signal(db, sym, s1)
        assert cs.backfill_next_day(db, None) == 0
        pct = db.execute("SELECT next_day_pct FROM crosssection_signal WHERE symbol=?", (sym,)).fetchone()[0]
        assert pct is None

    def test_skips_intraday_next_bar(self, db):
        """防呆③（最关键）：nxt == 今天 ⇒ 那根是当日盘中 bar，绝不当「次日收盘」
        （B 段实测：冻结盘中值会让 46% 的行偏差 >2pp，且永不修正）。"""
        today = now_beijing().date().isoformat()
        prev = (now_beijing().date() - _td(days=1)).isoformat()
        sym = "SZ300201"
        _save_klines(db, {sym: _bars_by_date([(prev, 10.0), (today, 11.0)])}, today)
        _insert_cs_signal(db, sym, prev)
        assert cs.backfill_next_day(db, None) == 0
        assert db.execute("SELECT next_day_pct FROM crosssection_signal").fetchone()[0] is None

    def test_skips_today_signals(self, db):
        """防呆①：信号日 < 今天 —— 今天的信号还没有「次日」可找。"""
        today = now_beijing().date().isoformat()
        sym = "SZ300201"
        _save_klines(db, {sym: _bars_by_date([(today, 10.0)])}, today)
        _insert_cs_signal(db, sym, today)
        assert cs.backfill_next_day(db, None) == 0

    def test_missing_bars_no_label(self, db):
        """信号日/次日 bar 任一缺失（停牌/脏数据）⇒ 跳过，不编标签。"""
        s1, s2 = _last_sessions(2)
        sym = "SZ300201"
        # 只给次一根，不给信号日 bar
        _save_klines(db, {sym: _bars_by_date([(s2, 11.0)])}, now_beijing().date().isoformat())
        _insert_cs_signal(db, sym, s1)
        assert cs.backfill_next_day(db, None) == 0

    def test_never_fetches_klines_that_cannot_produce_label(self, db, monkeypatch):
        """补取预算预筛（2026-11-30）：必然被防呆③跳过的票，**一行请求都不发**。

        回归现场：每个交易日**首轮**，昨日信号的「次日」恰好 == 今天（防呆③ 全拦下），
        但改前仍对入参里 1000+ 只票全量并发补取 —— 实测 2026-11-30 09:36 单轮写
        `offboard_kline_cache` 1223 只、11-27 09:33 1138 只，正是「每天第一次启动
        要等几分钟才出首屏」的来源。

        守卫方式：让 `load_offboard_klines` 记录**实际收到的 fetch 入参**，
        断言「今日盘中 bar 的票」一个都不在里面（同时标签不该产出）。
        """
        today = now_beijing().date().isoformat()
        prev = (now_beijing().date() - _td(days=1)).isoformat()
        blocked_sym = "SZ300201"   # 次日 == today ⇒ 必跳
        normal_sym = "SZ300202"    # 次日 == 昨天（已定稿）⇒ 正常出标签
        s1, s2 = _last_sessions(2)
        _save_klines(
            db,
            {
                blocked_sym: _bars_by_date([(prev, 10.0), (today, 11.0)]),
                normal_sym: _bars_by_date([(s1, 10.0), (s2, 11.0)]),
            },
            today,
        )
        _insert_cs_signal(db, blocked_sym, prev)
        _insert_cs_signal(db, normal_sym, s1)

        seen: list[list[str]] = []
        real_loader = cs_offboard.load_offboard_klines

        def _spy(conn, adapter, symbols, *a, **kw):
            seen.append(list(symbols))
            return real_loader(conn, adapter, symbols, *a, **kw)

        monkeypatch.setattr(cs_offboard, "load_offboard_klines", _spy)
        assert cs.backfill_next_day(db, None) == 1  # 只有 normal_sym 产出

        assert seen, "预筛后仍应有票去读缓存（正常票）"
        passed = {s for chunk in seen for s in chunk}
        assert blocked_sym not in passed, f"必然跳过的票不得进入取数入参：{passed}"
        assert normal_sym in passed
        pct = db.execute(
            "SELECT next_day_pct FROM crosssection_signal WHERE symbol=?", (blocked_sym,)
        ).fetchone()[0]
        assert pct is None, "防呆③ 语义不得被预筛改动（仍不产出盘中价标签）"


# -- 10. 雪球数据源（2026-11-16）--
#
# 换源动机：东财 ulist 是**无参全量**接口，本层要 p95 就必须拉 3000 个 secid
# 自己算分位（6 请求/轮），计入 push2 家族 IP 级限频。雪球 screener 是**服务端
# 排序**接口（order_by=percent5m），且 percent5m 原生可用。
# 这些用例全离线（假 session），只验证「映射正确/分页正确/坏行不炸」。


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class _FakeXqSession:
    """按 page 返回预置行；记录调用，便于断言分页停止条件。"""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, url, params=None, timeout=None):
        assert url.endswith("/screener/quote/list.json")
        assert params["order_by"] == "percent5m" and params["order"] == "desc"
        assert params["type"] == "cyb"  # 必须锁创业板，别把 B 股/主板混进来
        page = int(params["page"])
        self.calls.append(page)
        rows = self.pages.get(page)
        if rows is None:
            return _FakeResponse({"data": {"count": 0, "list": []}})
        return _FakeResponse({"data": {"count": len(rows), "list": rows}})


def _xq_row(symbol, name, pct5m, percent=1.0, current=10.0, volume=1e6, amount=2e8, vr=2.0):
    return {
        "symbol": symbol,
        "name": name,
        "percent5m": pct5m,
        "percent": percent,
        "current": current,
        "volume": volume,
        "amount": amount,
        "volume_ratio": vr,
        "turnover_rate": 3.0,
        "main_net_inflows": 1e7,
        "float_market_capital": 5e9,
    }


class TestXueqiuSource:
    def test_fields_mapped_to_crosssection_shape(self, monkeypatch):
        sess = _FakeXqSession({1: [_xq_row("SZ300001", "T", 2.5, percent=3.3)]})
        monkeypatch.setattr(cs, "_xq_get_session", lambda: sess)
        out = cs._fetch_from_xueqiu()
        row = out["SZ300001"]
        # 与东财路径同形的键，下游 _valid_snapshot/_speed_pct 原样消费
        assert row["price"] == 10.0
        assert row["percent"] == 3.3
        assert row["volume"] == 1e6
        assert row["amount"] == 2e8
        assert row["vol_ratio"] == 2.0
        assert row["name"] == "T"
        # 雪球特有字段
        assert row["percent5m"] == 2.5
        assert row["turnover"] == 3.0
        # main_net_inflows 非东财 f62 口径（2026-11-20），刻意不映射；由 observe() 补。
        assert row["main_net"] is None
        assert row["float_cap"] == 5e9

    def test_pagination_stops_when_empty_page(self, monkeypatch):
        sess = _FakeXqSession({1: [_xq_row("SZ300001", "A", 1.0)], 2: []})
        monkeypatch.setattr(cs, "_xq_get_session", lambda: sess)
        monkeypatch.setattr(cs, "CS_XQ_PAGES", 5)
        cs._fetch_from_xueqiu()
        assert sess.calls == [1, 2]  # 第 2 页空即停

    def test_bad_rows_are_skipped_not_fatal(self, monkeypatch):
        rows = [
            _xq_row("SZ300001", "ok1", 1.0),
            {"symbol": "SZ300002"},  # 缺 current/volume/amount
            {"symbol": "", "current": 1, "volume": 1, "amount": 1},  # 无 symbol
            _xq_row("SZ300003", "ok2", 0.5),
        ]
        monkeypatch.setattr(cs, "_xq_get_session", lambda: _FakeXqSession({1: rows}))
        out = cs._fetch_from_xueqiu()
        assert set(out) == {"SZ300001", "SZ300003"}

    def test_http_error_returns_empty_not_raises(self, monkeypatch):
        class _BadSession:
            def get(self, *a, **k):
                return _FakeResponse({}, status_code=567)

        monkeypatch.setattr(cs, "_xq_get_session", lambda: _BadSession())
        assert cs._fetch_from_xueqiu() == {}

    def test_network_exception_returns_empty_not_raises(self, monkeypatch):
        class _BoomSession:
            def get(self, *a, **k):
                raise ConnectionError("boom")

        monkeypatch.setattr(cs, "_xq_get_session", lambda: _BoomSession())
        assert cs._fetch_from_xueqiu() == {}

    def test_source_switch_respects_config(self, monkeypatch):
        """CS_SOURCE 决定走哪条路径 —— 换源必须可回退。"""
        called = {}

        def _fake_em(*, force=False):
            called["eastmoney"] = True
            return {"SZ300001": {"price": 1.0, "volume": 1, "amount": 1, "percent": 0}}

        monkeypatch.setattr(cs, "fetch_fund_flow_rank", _fake_em)
        monkeypatch.setattr(cs, "_fetch_from_xueqiu", lambda: {"SZ9X": {}})

        monkeypatch.setattr(cs, "CS_SOURCE", "eastmoney")
        out = cs.fetch_crosssection_snapshot(force=True)
        assert called.get("eastmoney") and "SZ300001" in out

        called.clear()
        monkeypatch.setattr(cs, "CS_SOURCE", "xueqiu")
        out = cs.fetch_crosssection_snapshot(force=True)
        assert not called.get("eastmoney") and "SZ9X" in out


# -- 11. 封板剔除（2026-11-16）--
#
# 用户实测反馈：涨停票封板后仍持续占据本区域（领湃 +20.01%、北鼎 +19.94%）。
# 封板后价格不再变动（percent5m=0），但量比极高（实测 62.78/34.52）仍能把
# 复合分顶到 p95 以上 ⇒ 纯噪音，买不进的东西不该占观察位。
#
# 判定完全层内：由 price 与 percent 反推昨收再算涨停价，不借外部数据。


class TestLimitUpPrice:
    def test_reverse_derive_matches_real_sealed_cases(self):
        """实测校准：已封板票反推出的涨停价应等于其现价（误差<0.01）。"""
        # 2026-11-16 真实数据
        for price, pct in ((27.83, 20.01), (8.60, 19.94)):
            limit = cs._limit_up_price({"price": price, "percent": pct})
            assert limit is not None
            assert abs(limit - price) < 0.02, f"反推涨停价 {limit} != 现价 {price}"

    def test_not_sealed_returns_none(self):
        assert cs._limit_up_price({"price": 0, "percent": 5}) is None
        assert cs._limit_up_price({"price": None, "percent": 5}) is None
        assert cs._limit_up_price({"price": 10, "percent": None}) is None
        assert cs._limit_up_price({"price": 10, "percent": -100}) is None

    def test_gem_is_20pct_not_5pct(self):
        """创业板一律 20%（含 ST）—— ST创意 +12.39% 仍在涨即证明不是 5% 档。"""
        limit = cs._limit_up_price({"price": 5.08, "percent": 12.39})
        # 若误按 5% 算，涨停价会是 4.75（现价已超过）—— 那是错的
        assert limit > 5.08


class TestIsLimitUpSealed:
    def test_sealed_stocks_detected(self):
        assert cs._is_limit_up_sealed({"price": 27.83, "percent": 20.01}) is True
        assert cs._is_limit_up_sealed({"price": 8.60, "percent": 19.94}) is True

    def test_near_but_not_sealed_kept(self):
        # 节能铁汉 +13.71%：现价/涨停 = 0.948，未达 0.985 ⇒ 保留
        assert cs._is_limit_up_sealed({"price": 1.99, "percent": 13.71}) is False
        # ST创意 +12.39%：0.937 ⇒ 保留
        assert cs._is_limit_up_sealed({"price": 5.08, "percent": 12.39}) is False

    def test_missing_fields_fail_open(self):
        """字段缺失 fail-open（放行），绝不因算不出就误剔。"""
        assert cs._is_limit_up_sealed({"price": None, "percent": 10}) is False
        assert cs._is_limit_up_sealed({}) is False


# ── 资金持续性（2026-11-25）──


class TestFlowDelta:
    """画像尾段「近 K 轮新增主力净额」：ring 快照差分，零请求、不进排序/落库。"""

    def test_prefers_back_window_and_reports_actual_rounds_when_base_missing(self):
        def _r(net):
            return {"symbols": {"SZ300001": {"main_net": net}, "SZ300002": {"main_net": net}}}

        rounds = [
            _r(None),    # 6 轮前：首轮 f62 尚未落库
            _r(1.0e7),   # 5 轮前：有值 ⇒ 应为基准
            _r(1.2e7),
            _r(1.3e7),
            _r(1.4e7),
            _r(1.5e7),
            {"symbols": {"SZ300001": {"main_net": 2.0e7}, "SZ300002": {"main_net": None}}},
        ]
        d = cs._main_net_delta(rounds, back=5)
        assert d["SZ300001"] == pytest.approx((1.0e7, 5))
        assert d["SZ300002"] is None, "当前轮缺 f62 ⇒ 不判（fail-open）"

        # 5 轮前缺失 ⇒ 回退到最近有值轮次，K 用真实轮距（2），不谎称「近5轮」
        back2 = [_r(None), _r(9.0e6), _r(1.0e7), _r(1.8e7)]
        assert cs._main_net_delta(back2, back=5)["SZ300001"] == pytest.approx((0.9e7, 2))

    def test_delta_off_when_back_non_positive(self):
        assert cs._main_net_delta([{"symbols": {"SZ300001": {"main_net": 2.0e7}}}], back=0) == {}
        assert cs._main_net_delta([], back=5) == {}

    def test_observe_carries_delta_into_signal_only(self, monkeypatch, db):
        """递增的当日累计 f62 ⇒ 近 5 轮正增量；只进画像字段，不落库。"""
        _advance(monkeypatch, 0)
        feed = _Feed()

        def _rising(*, force: bool = False):
            payload = feed.next()
            net = 1.0e7 * feed.round_no
            for row in payload.values():
                row["main_net"] = net
            return payload

        monkeypatch.setattr(cs, "fetch_crosssection_snapshot", _rising)
        for i in range(6):
            _advance(monkeypatch, i)
            cs.observe(db, [])

        sig = next(s for s in cs._state["last_signals"] if s["symbol"] == "SZ" + ROCKET)
        assert sig["main_delta"] == pytest.approx(5.0e7)
        assert sig["main_delta_rounds"] == 5
        assert "近5轮+5000万" in cs.profile_text(sig)
        # 只进画像：落库表没有这两个字段（不造新口径）
        cols = {r[1] for r in db.execute("PRAGMA table_info(crosssection_signal)").fetchall()}
        assert "main_delta" not in cols and "main_delta_rounds" not in cols


class TestNoiseGate:
    """**噪音排除闸**（2026-12-03 用户决策「每轮太多选择、无法排除干扰」）。

    动因（实测 10 个交易日）：持续组一只票的**中位停留仅 1 轮**（60 秒），
    97% 停留 ≤3 轮；相邻两轮 Jaccard 中位 0.15；一天流过 99~188 只不同的票。
    ⇒ 三道**排除型**闸（逆势 / 一致性全负 / 过热）+ 展示条数减量。

    纪律：闸只挡**明确**不达标的票，缺值 fail-open；只影响展示位，
    不改信号集合 / 落库 / 排序键（与资金闸、涨幅闸同款）。
    """

    def test_reverse_lag_is_culled(self):
        """① 逆势闸：相对市场落后超阈值即剔；缺 `mkt_median` ⇒ 放行。"""
        behind = {"symbol": "SZ300001", "percent": 1.0, "mkt_median": 5.0,
                  "consistency": "全正", "volume_price": "配合", "persist": 8}
        ahead = {"symbol": "SZ300002", "percent": 5.0, "mkt_median": 3.0,
                 "consistency": "全正", "volume_price": "配合", "persist": 8}
        no_ref = {"symbol": "SZ300003", "percent": 1.0,
                  "consistency": "全正", "volume_price": "配合", "persist": 8}
        assert cs_view._display_noise_ok(behind) is False
        assert cs_view._display_noise_ok(ahead) is True
        assert cs_view._display_noise_ok(no_ref) is True  # fail-open：没数据 ≠ 不合格

    def test_all_negative_consistency_is_culled(self):
        """② 一致性闸：三窗口全负即剔（持续往下走，不是异动）。"""
        down = {"symbol": "SZ300001", "percent": 1.0, "mkt_median": 1.0,
                "consistency": "全负", "volume_price": "—", "persist": 8}
        mixed = {"symbol": "SZ300002", "percent": 1.0, "mkt_median": 1.0,
                 "consistency": "混合", "volume_price": "—", "persist": 8}
        assert cs_view._display_noise_ok(down) is False
        assert cs_view._display_noise_ok(mixed) is True

    def test_overheated_persist_is_culled(self):
        """③ 过热闸：persist 超上限即剔（persist 越大越差，见 config 反向实测）。"""
        hot = {"symbol": "SZ300001", "percent": 1.0, "mkt_median": 1.0,
               "consistency": "全正", "volume_price": "配合", "persist": 26}
        warm = {"symbol": "SZ300002", "percent": 1.0, "mkt_median": 1.0,
                "consistency": "全正", "volume_price": "配合", "persist": 25}
        assert cs_view._display_noise_ok(hot) is False
        assert cs_view._display_noise_ok(warm) is True

    def test_gate_does_not_change_signal_set_or_db(self, monkeypatch, db):
        """闸是**纯展示层**：信号集合与落库行为不受闸影响（只挡展示位）。

        ⚠ patch 目标必须是 `cs_view._display_noise_ok`：闸表在
        `crosssection_view._gate_funcs()` 里**按名现取**模块属性（不缓存函数对象），
        所以这里 patch 立刻生效。反过来，patch `cs._display_noise_ok`（模块级重导出）
        不会有任何效果 —— 守卫会「看着在测、其实没测」。
        """
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        with cs._lock:
            sigs_on = [s["symbol"] for s in cs._state["last_signals"]]
        assert sigs_on, "应有信号"
        rows_on = db.execute("SELECT COUNT(*) FROM crosssection_signal").fetchone()[0]
        assert rows_on > 0

        # 同样的输入，关掉闸再跑一遍 ⇒ 信号集合与落库行数**完全相同**
        # （闸只影响「谁占展示位」，不改信号、不改落库）。
        monkeypatch.setattr(cs_view, "_display_noise_ok", lambda s: True)
        feed2 = _Feed()
        _install_feed(monkeypatch, feed2)
        _run_rounds(monkeypatch, db, feed2, 12)
        with cs._lock:
            sigs_off = [s["symbol"] for s in cs._state["last_signals"]]
        rows_off = db.execute("SELECT COUNT(*) FROM crosssection_signal").fetchone()[0]
        assert sigs_on == sigs_off
        assert rows_on == rows_off

    def test_header_reports_noise_gate_cut_count(self, monkeypatch, db):
        """剔除必留痕：噪音闸剔掉的票数要进首行（不能静默少票）。"""
        monkeypatch.setattr(cs_view, "CS_DISPLAY_MAX_PERCENT", 100.0)
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        with cs._lock:
            sigs = list(cs._state["last_signals"])
        hidden = sum(
            1 for s in sigs
            if cs._display_group(s) in (cs._GROUP_PERSIST, cs._GROUP_NEW)
            and not cs_view._display_noise_ok(s)
        )
        header = cs.format_terminal_block().splitlines()[0]
        if hidden:
            assert f"噪音闸{hidden}" in header

    def test_display_caps_are_reduced(self):
        """展示条数上限（2026-12-09 用户决策提高）：持续 5 + 新进 3 = 8。"""
        from scanner.config import CS_TOP_N, CS_TOP_NEW, CS_TOP_PERSIST
        assert CS_TOP_PERSIST == 5
        assert CS_TOP_NEW == 3
        assert CS_TOP_N == CS_TOP_PERSIST + CS_TOP_NEW


class TestRelativeStrength:
    """**相对强度**（2026-12-03 新增）：该票涨幅 − 当轮 p95+ 全体涨幅中位。

    动机：横截面 p95 是**相对**排名，普涨日全市场都在涨 ⇒ 绝对涨幅无意义。
    实测「落后市场 >3%」子集 hit 仅 7.9%（基准 14.7%）⇒ 是最有效的排除判据。
    """

    def test_lag_pct_is_percent_minus_market_median(self):
        s = {"percent": 2.0, "mkt_median": 3.5}
        assert cs_view._lag_pct(s) == pytest.approx(-1.5)
        assert cs_view._lag_pct({"percent": 2.0}) is None
        assert cs_view._lag_pct({"mkt_median": 3.5}) is None

    def test_profile_includes_relative_strength(self):
        """画像串带相对强度段，且措辞只说相对强弱（不说涨跌方向）。"""
        p = cs.profile_text({"percent": 2.0, "mkt_median": 5.0, "persist": 8,
                             "consistency": "全正", "volume_price": "配合"})
        assert "逆势-3.0%" in p
        # 缺 mkt_median ⇒ 整段省略（不留空位/双分隔符）
        p2 = cs.profile_text({"percent": 2.0, "persist": 8,
                              "consistency": "全正", "volume_price": "配合"})
        assert "逆势" not in p2 and "领涨" not in p2 and "同步" not in p2
        assert "··" not in p2

    def test_market_median_is_computed_from_eligible_set(self, monkeypatch, db):
        """中位数分母 = 本轮**落库合格集**（与落库行同口径 ⇒ 离线可复算）。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        with cs._lock:
            sigs = list(cs._state["last_signals"])
        assert sigs
        medians = {s["mkt_median"] for s in sigs}
        assert len(medians) == 1, "同一轮所有信号共用同一个中位数"
        med = sigs[0]["mkt_median"]
        pcts = sorted(s["percent"] for s in sigs if s.get("percent") is not None)
        if pcts:
            assert med == pytest.approx(pcts[len(pcts) // 2], abs=1e-6) or len(pcts) % 2 == 0

    def test_relative_strength_does_not_leak_into_db(self, monkeypatch, db):
        """相对强度只进展示，不落库（离线可由落库行按 (date,round_seq) 分组复算）。"""
        feed = _Feed()
        _install_feed(monkeypatch, feed)
        _run_rounds(monkeypatch, db, feed, 12)
        cols = {r[1] for r in db.execute("PRAGMA table_info(crosssection_signal)").fetchall()}
        assert "mkt_median" not in cols
        assert "mkt_breadth" not in cols


def test_terminal_header_marks_stale_fund_gate(monkeypatch):
    """首行必须标出资金闸未生效；否则「剔 0 只」会被读成「没有资金流出」。"""
    import scanner.crosssection as cs

    base = {
        "enabled": True,
        "state": "ok",
        "time": "10:00:00",
        "buffer_depth": 8,
        "valid_rows": 100,
        "signals": 2,
        "divergence": 0.12,
        "divergence_ok": True,
        "fund_gate_stale": True,
    }
    monkeypatch.setattr(cs, "health", lambda: dict(base))
    header = cs.format_terminal_block().splitlines()[0]
    assert header.startswith("≡ 横截面异动")
    assert "⚠资金闸未生效" in header


class TestDisplayGateSingleSource:
    """展示闸**单源** + 剔除数**互斥**归因（2026-12-12 审计修复）。

    此前终端 `_keep` 与面板两组过滤各写一遍 `flow and pct and noise`（三处合取），
    剔除数也各算一遍「不合格只数」⇒ 同一票同时资金不足 + 涨幅过高会在
    资金闸与涨幅闸**各记一次**，首行数字加出来比被挡的票还多（无法对账）。
    """

    @staticmethod
    def _render(sigs: list[dict]) -> str:
        sigs = sorted(sigs, key=cs.signal_sort_key)
        with cs._lock:
            cs._state["last_signals"] = sigs
        cs._set_health(enabled=True, state="ok", warmup=True, valid_rows=20, signals=len(sigs))
        return cs.format_terminal_block()

    @staticmethod
    def _sig(symbol: str, **kw) -> dict:
        base = TestDisplayGrouping._sig(symbol, persist=kw.pop("persist", 7))
        base.update(kw)
        return base

    def test_double_failing_stock_is_counted_under_first_gate(self):
        """A 票同时「资金不足」+「涨幅过高」⇒ 只记资金闸；B 票只差涨幅 ⇒ 记涨幅闸。

        断言三类之和 == 被挡下的只数（可加总 = 剔除留痕的真正意义）。
        """
        sigs = [
            self._sig("SZ300001", main_net=-8e6, percent=9.9),  # 两道都不合格
            self._sig("SZ300002", main_net=8e6, percent=9.9),   # 只差涨幅
        ]
        header = self._render(sigs).splitlines()[0]
        assert "资金闸1" in header
        assert "涨幅闸1" in header, "涨幅闸不得把已被资金闸记过的那只再算一次"
        assert "噪音闸" not in header

        from scanner.crosssection_view import count_hidden_by_gate

        counts = count_hidden_by_gate(sigs)
        assert sum(counts.values()) == 2, counts

    def test_terminal_and_panel_report_the_same_gate_counts(self):
        """两个展示出口的剔除数必须同源 —— 否则面板与终端会各说一套。"""
        sigs = [
            self._sig("SZ300001", main_net=-8e6, percent=9.9),
            self._sig("SZ300002", main_net=8e6, percent=9.9),
            self._sig("SZ300003", main_net=8e6, percent=1.0),
        ]
        header = self._render(sigs).splitlines()[0]
        payload = cs.snapshot_payload()
        assert payload["hidden_flow"] == 1 and payload["hidden_pct"] == 1
        assert f"资金闸{payload['hidden_flow']}" in header
        assert f"涨幅闸{payload['hidden_pct']}" in header
        # 通过的第三只确实占了展示位
        assert any(r["symbol"] == "SZ300003" for r in payload["groups"]["persist"])


def test_no_data_round_labels_rows_as_previous_round(monkeypatch, db):
    """取数失败轮不清空上一轮的结果，但**必须交代来源**。

    此前首行写「有效 0 只 / 信号 0」却照旧列着上一轮的票，读者无从分辨哪一轮的。
    """
    feed = _Feed()
    _install_feed(monkeypatch, feed)
    _run_rounds(monkeypatch, db, feed, 6)  # 第 6 轮（10:05:00）产出首个信号
    assert "SZ" + ROCKET in cs.format_terminal_block()
    assert cs._state["signals_time"] == "10:05:00"

    # 下一轮（10:06:00）：取数返回空（上游全挂）
    monkeypatch.setattr(me, "fetch_fund_flow_rank", lambda *, force=False: {})
    _advance(monkeypatch, 6)
    h = cs.observe(db, [])
    assert h["state"] == "no_data"

    block = cs.format_terminal_block()
    assert "无有效快照" in block
    # 行仍在（不清空 ⇒ 不闪空白），但归属被写明是哪一轮的
    assert "SZ" + ROCKET in block
    assert "10:05:00 的上一轮结果" in block, "不得把上一轮的行当成当前轮的结果"


class TestXueqiuPartialPagination:
    """翻页必须**完整**：残缺的分母不能当全集用（2026-12-12 审计修复）。

    分位分母是 `CS_XQ_RANK_WINDOW`（15×100=1500 = 创业板全集）。中途断页只取到前
    100 只 ⇒ p95 在残缺分母上凭空算出「异动」；而 `persist` 是当日单调累计且不回退
    ⇒ 假信号会全天污染 persist 与「今日优选」的 ≥30 轮门槛。故断页即整轮丢弃。
    """

    def test_partial_pagination_is_dropped(self, monkeypatch):
        class _HalfFailing:
            def get(self, url, params=None, timeout=None):
                if int(params["page"]) == 1:
                    return _FakeResponse({"data": {"list": [_xq_row("SZ300001", "A", 1.0)]}})
                return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(cs, "_xq_get_session", lambda: _HalfFailing())
        monkeypatch.setattr(cs, "CS_XQ_PAGES", 3)
        assert cs._fetch_from_xueqiu() == {}, "断页 ⇒ 整轮丢弃，不得返回残缺全集"

    def test_empty_page_is_normal_end_not_failure(self, monkeypatch):
        """空页 = 末页（正常结束）—— 不能误判成中断而丢掉已取到的数据。"""
        sess = _FakeXqSession({1: [_xq_row("SZ300001", "A", 1.0)], 2: []})
        monkeypatch.setattr(cs, "_xq_get_session", lambda: sess)
        monkeypatch.setattr(cs, "CS_XQ_PAGES", 5)
        assert set(cs._fetch_from_xueqiu()) == {"SZ300001"}

    def test_non_json_page_is_dropped_not_raised(self, monkeypatch):
        """上游回非 JSON（WAF 页）⇒ 判失败并整轮丢弃（不抛、不吞编程错误）。"""
        class _HtmlSession:
            def get(self, url, params=None, timeout=None):
                class _R:
                    status_code = 200

                    def json(self):
                        raise ValueError("expecting value")

                return _R()

        monkeypatch.setattr(cs, "_xq_get_session", lambda: _HtmlSession())
        assert cs._fetch_from_xueqiu() == {}


class TestXueqiuConcurrentPagination:
    def _fake_session(self, monkeypatch, pages, *, lock, calls):
        import requests as _requests

        class _S(_requests.Session):
            def __init__(self):
                super().__init__()
                self.calls = calls
                self.lock = lock

            def get(self, url, params=None, timeout=None):
                page = int(params["page"])
                with self.lock:
                    self.calls.append(page)
                rows = pages.get(page)
                if isinstance(rows, Exception):
                    raise rows
                if isinstance(rows, _FakeResponse):
                    return rows
                if rows is None:
                    return _FakeResponse({"data": {"list": []}})
                return _FakeResponse({"data": {"count": len(rows), "list": rows}})

        return _S()

    def test_real_session_full_first_page_uses_bounded_concurrency(self, monkeypatch):
        import threading

        lock = threading.Lock()
        calls: list[int] = []
        page1 = [_xq_row(f"SZ30{i:04d}", f"N{i}", 1.0) for i in range(100)]
        page2 = [_xq_row("SZ300200", "B", 0.8)]
        main = self._fake_session(monkeypatch, {1: page1, 2: page2, 3: []}, lock=lock, calls=calls)
        monkeypatch.setattr(cs, "_xq_get_session", lambda: main)
        monkeypatch.setattr(cs, "_clone_xq_session", lambda sess: self._fake_session(monkeypatch, {1: page1, 2: page2, 3: []}, lock=lock, calls=calls))
        monkeypatch.setattr(cs, "CS_XQ_PAGES", 3)
        monkeypatch.setattr(cs, "CS_XQ_CONCURRENCY", 2)
        monkeypatch.setattr(cs, "_xq_workers", None)
        out = cs._fetch_from_xueqiu()
        assert len(out) == 101
        assert set(calls) == {1, 2, 3}

    def test_concurrent_page_failure_drops_whole_round(self, monkeypatch):
        import threading

        lock = threading.Lock()
        calls: list[int] = []
        page1 = [_xq_row(f"SZ30{i:04d}", f"N{i}", 1.0) for i in range(100)]
        main = self._fake_session(
            monkeypatch, {1: page1, 2: _FakeResponse({}, status_code=500)}, lock=lock, calls=calls
        )
        monkeypatch.setattr(cs, "_xq_get_session", lambda: main)
        monkeypatch.setattr(cs, "_clone_xq_session", lambda sess: self._fake_session(monkeypatch, {1: page1}, lock=lock, calls=calls))
        monkeypatch.setattr(cs, "CS_XQ_PAGES", 2)
        monkeypatch.setattr(cs, "CS_XQ_CONCURRENCY", 2)
        monkeypatch.setattr(cs, "_xq_workers", None)
        assert cs._fetch_from_xueqiu() == {}


def test_gate_conjunction_is_not_reimplemented_outside_the_single_source():
    """三闸合取**只许**出现在 `crosssection_view.display_hidden_gate`。

    实测曾有 4 份拷贝：终端 `_keep`、面板两组过滤、AI 素材 `cs_source`，外加单源本身。
    加第 4 道闸时必然漏掉其中一份（某出口继续展示被剔的票，且计数对不上）。
    守卫口径：除单源文件外，`scanner/` 里不得再出现 `_display_noise_ok(` 的调用 ——
    要判「能不能展示」就调 `display_ok()` / `count_hidden_by_gate()`。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "scanner"
    offenders = [
        str(p.relative_to(root))
        for p in sorted(root.rglob("*.py"))
        if p.name != "crosssection_view.py" and "_display_noise_ok(" in p.read_text(encoding="utf-8")
    ]
    assert not offenders, f"这些文件又自己拼了一遍三闸合取：{offenders}"
