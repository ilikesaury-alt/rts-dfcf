"""两个证据脚本的守卫测试（2026-12-08）。

`scripts/mainboard_intraday.py` / `scripts/rejection_attribution.py` 的**口径纪律**守卫：
只读库、口径正确、不给结论。**不联网**（数据全在临时 SQLite 里）。

这两条纪律若破，脚本给出的数字会被误读成"结论"：
  1. 只读 —— 脚本绝不能写库（否则污染生产证据）；
  2. 不给结论 —— 报告里不能出现"该收紧/该放宽/建议"这类裁决字样
     （与 `scripts/offboard_nextday.py` 同纪律，见 `test_report_contains_no_verdict_wording`）。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


mi = _load("mi", "scripts/mainboard_intraday.py")
ra = _load("ra", "scripts/rejection_attribution.py")


def _make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE daily_kline (
            symbol TEXT, date TEXT, open REAL, close REAL, high REAL, low REAL,
            percent REAL, finalized INTEGER
        );
        CREATE TABLE recommendations (
            date TEXT, time TEXT, symbol TEXT, name TEXT, category TEXT,
            score REAL, percent REAL, next_day_pct REAL, excluded INTEGER
        );
        CREATE TABLE offboard_rejections (
            date TEXT, symbol TEXT, name TEXT, reason TEXT, percent REAL,
            first_time TEXT, first_percent REAL, gate TEXT, reason_code TEXT
        );
        """
    )
    return conn


# ── 主线日内口径 ────────────────────────────────────────────────────────────


def test_mainboard_intraday_uses_first_push_and_real_close(tmp_path: Path) -> None:
    """买入价 = 前收盘 ×(1+信号涨幅)，收益 = 当日收盘/买入价 − 1；取当日首次被推。"""
    conn = _make_db(tmp_path / "t.db")
    # SZ300000：12-01 收 10.00；12-02 收 12.00；12-03 收 6.00
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,1)",
        [
            ("SZ300000", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300000", "2026-12-02", 11.0, 12.0, 12.0, 11.0, 20.0),
            ("SZ300000", "2026-12-03", 7.0, 6.0, 7.0, 6.0, -50.0),
        ],
    )
    # 同日同票两次被推：09:30 涨 10%、14:00 涨 100% ⇒ 必须取**首次**（09:30）
    conn.executemany(
        "INSERT INTO recommendations VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("2026-12-02", "09:30:00", "SZ300000", "甲", "momentum", 50.0, 10.0, None, 0),
            ("2026-12-02", "14:00:00", "SZ300000", "甲", "momentum", 60.0, 100.0, None, 0),
        ],
    )
    rows = mi.load_rows(conn)
    assert len(rows) == 1, "同日同票同类别必须去重到一行"
    r = rows[0]
    assert r["time"] == "09:30:00", "必须取当日首次被推（用户第一次看到）"
    assert r["signal_price"] == 11.0, "信号价 = 前收盘 10.00 × (1+10%)"
    assert r["day_close"] == 12.0
    assert abs(r["ret"] - (12.0 / 11.0 - 1) * 100) < 1e-9


def test_mainboard_intraday_skips_unusable_rows(tmp_path: Path) -> None:
    """前收盘 ≤ 0 或信号涨幅缺值的行不参与（不猜、不补）。"""
    conn = _make_db(tmp_path / "t.db")
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,1)",
        [
            ("SZ300001", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300001", "2026-12-02", 11.0, 12.0, 12.0, 11.0, 20.0),
            ("SZ300002", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300002", "2026-12-02", 11.0, 12.0, 12.0, 11.0, 20.0),
        ],
    )
    conn.executemany(
        "INSERT INTO recommendations VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("2026-12-02", "10:00:00", "SZ300001", "甲", "momentum", 50.0, None, None, 0),
            ("2026-12-02", "10:00:00", "SZ300002", "乙", "momentum", 50.0, 10.0, None, 0),
        ],
    )
    rows = mi.load_rows(conn)
    assert len(rows) == 1, "percent 缺值必须被剔除"
    assert rows[0]["symbol"] == "SZ300002"


def test_mainboard_intraday_excluded_rows_are_dropped(tmp_path: Path) -> None:
    """`excluded=1` 的行不是用户看到的建议，不参与测量。"""
    conn = _make_db(tmp_path / "t.db")
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,1)",
        [
            ("SZ300003", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300003", "2026-12-02", 11.0, 12.0, 12.0, 11.0, 20.0),
        ],
    )
    conn.execute(
        "INSERT INTO recommendations VALUES (?,?,?,?,?,?,?,?,?)",
        ("2026-12-02", "10:00:00", "SZ300003", "甲", "momentum", 50.0, 10.0, None, 1),
    )
    assert mi.load_rows(conn) == []


# ── 拒绝归因 ────────────────────────────────────────────────────────────────


def test_rejection_attribution_joins_next_session_close(tmp_path: Path) -> None:
    """收益 = 信号日收盘 → **次一交易日**收盘（不是同日，不是跳日）。"""
    conn = _make_db(tmp_path / "t.db")
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,1)",
        [
            ("SZ300010", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300010", "2026-12-02", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300010", "2026-12-03", 10.0, 11.0, 11.0, 10.0, 10.0),
        ],
    )
    conn.execute(
        "INSERT INTO offboard_rejections VALUES (?,?,?,?,?,?,?,?,?)",
        ("2026-12-02", "SZ300010", "甲", "资金流出", 5.0, "10:00:00", 5.0, "flow", "fund_outflow"),
    )
    rows = ra.load_rows(conn)
    assert len(rows) == 1
    code, pct = rows[0]
    assert code == "fund_outflow"
    assert abs(pct - 10.0) < 1e-9, "12-02 收盘 10 → 12-03 收盘 11 = +10%"


def test_rejection_attribution_skips_null_reason_code(tmp_path: Path) -> None:
    """未结构化的行（reason_code 为空）不参与。"""
    conn = _make_db(tmp_path / "t.db")
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,1)",
        [
            ("SZ300011", "2026-12-01", 10.0, 10.0, 10.0, 10.0, 0.0),
            ("SZ300011", "2026-12-02", 10.0, 11.0, 11.0, 10.0, 10.0),
        ],
    )
    conn.execute(
        "INSERT INTO offboard_rejections VALUES (?,?,?,?,?,?,?,?,?)",
        ("2026-12-01", "SZ300011", "甲", "未上涨", 1.0, "10:00:00", 1.0, "rise", None),
    )
    assert ra.load_rows(conn) == []


def test_rejection_attribution_min_n_filter(tmp_path: Path) -> None:
    """样本 <min_n 的原因码不列出（1 只票读不成结论）。"""
    rows = [("fund_outflow", 1.0)] * 5
    assert ra.aggregate(rows, min_n=30) == []
    agg = ra.aggregate(rows, min_n=5)
    assert len(agg) == 1
    assert agg[0]["n"] == 5
    assert agg[0]["label"] == "资金流出"


# ── 共同纪律：只读 + 不给结论 ──────────────────────────────────────────────


def test_scripts_do_not_write_to_db() -> None:
    """两个脚本都只以 mode=ro 打开库 —— 绝不能写生产证据。"""
    for path in ("scripts/mainboard_intraday.py", "scripts/rejection_attribution.py"):
        src = (ROOT / path).read_text(encoding="utf-8")
        assert "mode=ro" in src, f"{path} 必须以只读方式打开库"
        assert "sqlite3.connect(DB_PATH)" not in src, f"{path} 不得以可写方式连库"


def test_reports_contain_no_verdict_wording() -> None:
    """**打印出去**的内容里不得出现可执行的结论措辞。

    与 `tests/test_offboard_nextday.py::test_report_contains_no_verdict_wording` 同款：
    · 作用域限定在**真正会被 print 的那段**（`inspect.getsource`）—— 模块 docstring
      里「不含阈值建议」这类**免责声明**本身就该含「建议」二字，全文扫描会把守卫变成噪音；
    · 禁用词用「动作词 + 动词」而非裸词，避免与免责声明混淆。
    """
    import inspect
    import re

    patterns = (
        r"建议[^，。\n]{0,4}(收紧|放宽|提高|降低|上调|下调|删除|关闭|关掉|调参)",
        r"(该|应该)(收紧|放宽|提高|降低|上调|下调)",
        r"推荐(买入|加仓|上)",
        r"(可以|值得)(上|买|加仓)",
    )
    for mod in (mi, ra):
        src = inspect.getsource(mod.main)
        for pat in patterns:
            m = re.search(pat, src)
            assert m is None, f"{mod.__name__} 的打印内容出现裁决措辞：{m.group(0) if m else ''}"
