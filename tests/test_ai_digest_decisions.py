"""AI 决策结构化解析 + 逐日对账的守卫（2026-12-10）。

两件事：
① 报告正文 → 决策列表必须**确定**（组/顺序/去重/总结段截止），否则对账脚本
   统计的是另一份名单；
② 对账脚本**只统计、不给结论**（与 `scripts/offboard_nextday.py` 同纪律）——
   一旦给「建议/推荐/更优」，它自己就成了第二结论源。
"""

from __future__ import annotations

import importlib.util
import inspect
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scanner.ai_digest.decisions import (  # noqa: E402
    GROUPS,
    UNGROUPED,
    Decision,
    audit_decisions,
    normalize_symbol,
    parse_decisions,
)

_spec = importlib.util.spec_from_file_location(
    "ai_decision_ledger", ROOT / "scripts" / "ai_decision_ledger.py"
)
ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ledger)  # type: ignore[union-attr]


_REPORT = """\
市场：样本上涨率 90.3%，情绪偏暖。

现在能买

SZ300783 三只松鼠：量价齐升，主力净额 2374 万。证据强。
- SZ300749 顶固集创：缩量突破前高，5日 +24.9%。

再等等

SZ300364 中文在线：逻辑成立但位置偏高。

不要碰

300001 特锐德：资金流出。

整体判断：我会动手，但只买前两只。
SZ300999 不该出现：总结段之后的复述不计票。
"""


class TestParse:
    def test_groups_order_and_symbols(self) -> None:
        ds = parse_decisions(_REPORT)
        assert [d.symbol for d in ds] == [
            "SZ300783",
            "SZ300749",
            "SZ300364",
            "SZ300001",
        ], ds
        assert [d.group for d in ds] == [
            GROUPS[0],
            GROUPS[0],
            GROUPS[1],
            GROUPS[2],
        ]
        assert [d.name for d in ds] == ["三只松鼠", "顶固集创", "中文在线", "特锐德"]

    def test_group_summary_line_after_list_is_not_counted(self) -> None:
        """名单之后那句「现在能买：无。」是结尾总结 —— 其后复述的代码不得再计票。

        实测：模型先列三只票、再写「现在能买：无。三只均无资金共振」、「再等等」之后
        又复述两只 ⇒ 审计报 `duplicates`（假告警，且名单口径被污染）。
        """
        text = (
            "现在能买\n"
            "SZ300758 七彩化学：缩量贴前高\n"
            "SZ301171 易点天下：资金流出\n"
            "现在能买：无。三只均无资金共振\n"
            "再等等\n"
            "SZ300758 七彩化学：再看一眼\n"
        )
        ds = parse_decisions(text, keep_duplicates=True)
        assert [d.symbol for d in ds] == ["SZ300758", "SZ301171"], ds

    def test_group_summary_line_before_list_does_not_drop_it(self) -> None:
        """同一句式出现在最前面时不得提前收工（后面才是真名单）。"""
        text = "现在能买：无。\n再等等\nSZ300758 七彩化学：位置偏高\n"
        assert [d.symbol for d in parse_decisions(text)] == ["SZ300758"]

    def test_summary_section_is_not_a_list(self) -> None:
        """总结段后的代码是复述 —— 计进来会把「整体判断」当成第四组票。"""
        assert all(d.symbol != "SZ300999" for d in parse_decisions(_REPORT))

    def test_duplicate_symbol_keeps_first_occurrence(self) -> None:
        text = "现在能买\nSZ300001 甲：A\n再等等\nSZ300001 甲：B\n"
        ds = parse_decisions(text)
        assert len(ds) == 1 and ds[0].group == GROUPS[0]

    def test_no_group_header_falls_back_to_ungrouped(self) -> None:
        ds = parse_decisions("SZ300001 甲：无组标题\nSZ300002 乙：也没有\n")
        assert [d.group for d in ds] == [UNGROUPED, UNGROUPED]

    def test_decision_is_immutable_and_keeps_raw_line(self) -> None:
        d = parse_decisions("现在能买\nSZ300001 甲：原文\n")[0]
        assert isinstance(d, Decision) and "SZ300001" in d.line
        assert d == Decision(symbol="SZ300001", name="甲", group=GROUPS[0], line="SZ300001 甲：原文")

    def test_normalize_symbol(self) -> None:
        assert normalize_symbol("300783") == "SZ300783"
        assert normalize_symbol("600000") == "SH600000"
        assert normalize_symbol("830799") == "BJ830799"
        assert normalize_symbol("bj830799") == "BJ830799"

    def test_panel_numbered_rows_are_parsed(self) -> None:
        """面板编号列格式 `1 SZ300319 名称` 必须识别。

        提示词（`agent._region_lines`）就是按这个格式喂给模型的，模型照抄时若不认，
        这只票会从决策账本里静默消失（只表现为不可解释的「未覆盖」）。
        """
        text = "现在能买\n1 SZ300319 同花顺 缩量贴前高\n12 SZ300666 江丰电子 资金最强\n"
        ds = parse_decisions(text)
        assert [d.symbol for d in ds] == ["SZ300319", "SZ300666"], ds
        assert [d.name for d in ds] == ["同花顺", "江丰电子"]
        audit = audit_decisions(parse_decisions(text, keep_duplicates=True), ["SZ300319", "SZ300666"])
        assert audit.ok and not audit.unmentioned

    def test_name_first_rows_are_parsed(self) -> None:
        """模型爱写「名称（代码）：…」—— 不认就把整份报告的对账记成 0 只票。

        实测（2026-12-11 真跑）：三只票全写成 `七彩化学（SZ300758）：现在能买。…`，
        `decision_audit.unmentioned` 列出全部三只，决策列表却是空的。
        """
        text = "现在能买\n七彩化学（SZ300758）：现在能买。\n金龙鱼(300999) 资金流出\n"
        ds = parse_decisions(text)
        assert [d.symbol for d in ds] == ["SZ300758", "SZ300999"], ds
        assert [d.name for d in ds] == ["七彩化学", "金龙鱼"]

    def test_bracketed_number_is_not_a_code(self) -> None:
        """括号里的普通 6 位数（金额/占比）不得被当成股票代码。"""
        text = "现在能买\n七彩化学（SZ300758）：能买，净额（123456）\n江丰电子（3300758）\n"
        assert [d.symbol for d in parse_decisions(text)] == ["SZ300758"]

    def test_prose_mentioning_codes_is_not_a_decision(self) -> None:
        """叙述句里提到的代码不是决策行（裸 6 位数字一律不认）。"""
        text = "现在能买\n七彩化学（SZ300758）：能买\n主要风险在于 300758 与 300999 这两只\n"
        ds = parse_decisions(text)
        assert [d.symbol for d in ds] == ["SZ300758"], ds

    def test_numbered_prefix_does_not_swallow_dates(self) -> None:
        """行首的日期/普通数字不得被当成序号或代码（否则会凭空多出票）。"""
        ds = parse_decisions("现在能买\n2026-12-11 数据源已更新\n3 只候选里有 2 只证据不足\n")
        assert ds == [], ds


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE daily_kline (symbol TEXT, date TEXT, close REAL)")
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?,?,?)",
        [
            ("SZ300783", "2026-12-10", 10.0),
            ("SZ300783", "2026-12-11", 11.0),  # 次日 +10%
            ("SZ300749", "2026-12-10", 20.0),  # 无次日 bar
            ("SZ300364", "2026-12-10", 30.0),
            ("SZ300364", "2026-12-11", 30.3),  # +1%
        ],
    )
    return conn


class TestLedger:
    def test_next_day_return_and_hit(self) -> None:
        conn = _db()
        rows, skipped = ledger.build_ledger(conn, [("2026-12-10", "panel", _REPORT)])
        conn.close()
        by_sym = {str(r["symbol"]): r for r in rows}
        assert by_sym["SZ300783"]["next_day_pct"] == 10.0
        assert by_sym["SZ300783"]["hit7"] == 1
        assert by_sym["SZ300364"]["next_day_pct"] == 1.0
        assert by_sym["SZ300364"]["hit7"] == 0
        # 无次日 bar：保留行但收益留空，并计入跳过原因
        assert by_sym["SZ300749"]["next_day_pct"] is None
        assert skipped["无次日K线"] == 1
        # 信号日无 bar 的票不猜价
        assert "SZ300001" not in by_sym

    def test_summary_aggregates_by_source_and_group(self) -> None:
        conn = _db()
        rows, _ = ledger.build_ledger(conn, [("2026-12-10", "panel", _REPORT)])
        conn.close()
        summary = ledger.summarize(rows)
        panel = {(s["source"], s["group"]): s for s in summary}
        buy = panel[("panel", GROUPS[0])]
        assert buy["n"] == 1 and buy["hit7"] == 1 and buy["hit_rate"] == 100.0
        assert ("panel", GROUPS[1]) in panel

    def test_iter_archives_filters_research_and_tags_source(self, tmp_path: Path) -> None:
        day = tmp_path / "2026-12-10"
        day.mkdir()
        (day / "120000_research_panel.md").write_text(
            "模式：research · 数据源：面板原文 2026-12-10\n现在能买\nSZ300001 甲：x\n", encoding="utf-8"
        )
        (day / "130000_analyze_log.md").write_text(
            "模式：analyze · 数据源：offboard_launch_log\n", encoding="utf-8"
        )
        got = ledger.iter_archives(tmp_path)
        assert [(d, tag) for d, tag, _ in got] == [("2026-12-10", "panel")]

    def test_csv_roundtrip(self, tmp_path: Path) -> None:
        conn = _db()
        rows, _ = ledger.build_ledger(conn, [("2026-12-10", "panel", _REPORT)])
        conn.close()
        out = ledger.write_csv(tmp_path / "ledger.csv", rows)
        text = out.read_text(encoding="utf-8")
        assert text.splitlines()[0].startswith("date,source,group,symbol")
        assert "SZ300783" in text


def test_report_has_no_verdict_wording() -> None:
    """**打印出去**的内容不得出现裁决措辞（与 evidence scripts 同款）。

    作用域限定在真正 print 的函数源码上：模块 docstring 里「不给结论」本身就是
    免责声明，全文扫描会把守卫变成噪音。
    """
    patterns = (
        r"建议[^，。\n]{0,4}(收紧|放宽|提高|降低|上调|下调|删除|关闭|关掉|调参)",
        r"(该|应该)(收紧|放宽|提高|降低|上调|下调)",
        r"推荐(买入|加仓|上)",
        r"(可以|值得)(上|买|加仓)",
        r"优于|更值得|首选",
    )
    for fn in (ledger.main, ledger.render_report):
        src = inspect.getsource(fn)
        for pat in patterns:
            m = re.search(pat, src)
            assert m is None, f"{fn.__name__} 出现裁决措辞：{m.group(0) if m else ''}"


class TestAudit:
    def test_flags_out_of_pool_duplicates_and_unmentioned(self) -> None:
        text = "现在能买\nSZ300001 甲：x\n再等等\nSZ300001 甲：x\n不要碰\nSZ300999 乙：y\n"
        ds = parse_decisions(text, keep_duplicates=True)
        from scanner.ai_digest.decisions import audit_decisions

        audit = audit_decisions(ds, ["SZ300001", "SZ300002"])
        assert audit.out_of_pool == ("SZ300999",), audit
        assert audit.duplicates == ("SZ300001",), audit
        assert audit.unmentioned == ("SZ300002",), audit
        assert audit.ok is False
        assert "池外票" in audit.text() and "重复分组" in audit.text()

    def test_clean_output_passes(self) -> None:
        from scanner.ai_digest.decisions import audit_decisions

        ds = parse_decisions("现在能买\n300001 甲：x\n", keep_duplicates=True)
        audit = audit_decisions(ds, ["SZ300001"])
        assert audit.ok is True and audit.unmentioned == ()

    def test_default_parse_still_dedupes(self) -> None:
        """对账去重（默认）与审计保留重复（keep_duplicates）必须是两条路径。"""
        text = "现在能买\nSZ300001 甲：x\n再等等\nSZ300001 甲：x\n"
        assert len(parse_decisions(text)) == 1
        assert len(parse_decisions(text, keep_duplicates=True)) == 2
