"""横截面观察层的**面板投影**测试（v3 契约新增 `regions.crosssection`）。

本层与终端 `≡` 块是**同一份进程内状态的两种投影**（`scanner/crosssection.py`）：
终端拼字符串、面板下发「列 + 行」。所以本文件的断言只有两类：

1. **不另造口径**：面板行的字段集必须与 `COLS_CS` 一一对应（少一个键 = 静默空白格，
   多一个键 = 前端永远取不到）。`signal_text` 必须与终端 `≡` 块里那句一字不差。
2. **未启用就整块跳过**：关闭/非交易时段 → `{"enabled": False}`，前端据此不画空壳
   （而不是画一张 0 行的表，那会被读成「没有异动」）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from scanner import crosssection
from scanner.config import BEIJING_TZ


@pytest.fixture(autouse=True)
def _reset_daily_change_anchor(monkeypatch):
    """`daily_changed` 是 observe 侧写的锚（本文件不跑 observe）。

    不复位就会被前一个测试写成 False，把日级组误压成一行 ⇒ 断言随测试顺序漂移。
    """
    monkeypatch.setitem(crosssection._state, "daily_members", ())
    monkeypatch.setitem(crosssection._state, "daily_changed", True)


def test_cols_cs_is_web_only_projection_of_terminal_fields():
    """`COLS_CS` 是**面板列名**（中文），行是**英文字段**；两侧靠 `cols.ts` 的 cell 函数连接。

    本断言定的是行侧契约：`_signal_row` 的键集**固定**（前端 cell 函数逐列取这几个键）。
    少一个键 = 前端静默拿到 `undefined`；多一个键 = 永远没人读。列名与 cell 函数的
    逐项对应由跨语言守卫 `tests/test_panel_web_cols.py` 管（两侧都要在）。
    """
    sample = {
        "symbol": "SZ300199",
        "name": "翰宇药业",
        "price": 18.42,
        "percent": 2.84,
        "consistency": "全正",
        "volume_price": "配合",
        "persist": 9,
        "main_net": 4.213e7,
        "amount": 6.2e8,
    }
    row = crosssection._signal_row(sample)
    assert set(row) == {
        "symbol",
        "name",
        "price",
        "percent",
        "persist",
        "profile",
        "section",
    }
    # 列数 = 行字段数 + 序号列（`#` 由前端按行号填，不占数据键；无合并列）。
    assert len(crosssection.COLS_CS) == len(row) + 1


def test_profile_text_is_same_string_as_terminal_block():
    """`画像` 列直接吃 `profile_text` —— 前端**不重拼**，故必须等于终端那段。"""
    row = crosssection._signal_row(
        {
            "percent": 4.2, "consistency": "全正", "volume_price": "配合", "persist": 9,
            "main_net": 4.213e7, "amount": 6.2e8,
        }
    )
    assert row["profile"] == "启动·持续9轮·量价齐升·主力+4213万(占额6.8%)"
    # 分节列已改为 pct 档位单源（2026-11-26）：无 pct_rank ⇒ 归「边缘」（不可判 ≠ 很强）
    assert row["section"] == "边缘"


def test_signal_row_tolerates_missing_fields():
    """缺值不是 0：`—`/缺省走终端同款兜底（缺字段不得让整块 payload 抛 KeyError）。"""
    row = crosssection._signal_row({"symbol": "SZ300001"})
    assert row["symbol"] == "SZ300001"
    assert row["persist"] == 1
    assert row["profile"] == "—·持续1轮·动向不明·资金—"
    assert row["section"] == "边缘"


def test_profile_omits_share_when_denominator_unusable() -> None:
    """净额有、成交额缺失/非正 ⇒ 不带占额（缺值不是 0，不硬凑比例）。"""
    base = {"percent": 4.2, "consistency": "全正", "volume_price": "配合", "persist": 9, "main_net": 4.213e7}
    assert crosssection.profile_text(base).endswith("主力+4213万")
    assert crosssection.profile_text({**base, "amount": 0}).endswith("主力+4213万")
    assert crosssection.profile_text({**base, "amount": -1}).endswith("主力+4213万")
    # 净流出也照常给占比（符号跟净额走）
    assert crosssection.profile_text({**base, "main_net": -2.1e8, "amount": 6.2e8}).endswith(
        "主力-2.1亿(占额-33.9%)"
    )


def test_snapshot_payload_applies_same_flow_gate_as_terminal(monkeypatch):
    """面板投影与终端共用 `_display_flow_ok`：净流出剔除、跌幅大但流入保留、缺值放行。"""

    def _sig(symbol: str, persist: int, main_net: float | None) -> dict:
        return {
            "symbol": symbol,
            "name": "票" + symbol[-2:],
            "price": 10.0,
            "percent": -8.5 if symbol == "SZ300101" else 5.0,
            "consistency": "混合",
            "volume_price": "—",
            "persist": persist,
            "main_net": main_net,
        }

    cap = crosssection.CS_DISPLAY_MIN_MAIN_NET
    sigs = [
        _sig("SZ300101", 7, cap + 5e6),  # 跌但净流入超阈 → 留
        _sig("SZ300102", 7, -8e6),       # 涨但流出 → 剔
        _sig("SZ300103", 1, None),       # 资金缺失 → fail-open
        _sig("SZ300104", 7, cap),        # 正好上限，未超过 → 剔
    ]
    monkeypatch.setitem(crosssection._state, "last_signals", sigs)
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    payload = crosssection.snapshot_payload()
    assert [r["symbol"] for r in payload["groups"]["persist"]] == ["SZ300101"]
    assert [r["symbol"] for r in payload["groups"]["new"]] == ["SZ300103"]
    assert payload["hidden_flow"] == 2
    assert payload["hidden_mid"] == 2  # 未进展示组的补数（此处即被闸挡下的那 2 只）
    assert payload["display_flow_min"] == cap
    # 网页版口径与终端同一函数生成 —— 不另拼阈值单位/语义/剔除数。
    assert payload["display_flow_note"] == crosssection._flow_gate_note(payload["hidden_flow"])
    assert f"{cap / 1e4:g}万" in payload["display_flow_note"]
    assert "本轮剔 2 只" in payload["display_flow_note"]


def test_snapshot_payload_applies_same_pct_gate_as_terminal(monkeypatch):
    """涨幅闸：>上限剔除、正好上限保留、缺值放行；落库不受影响（只滤展示）。

    阈值从 `CS_DISPLAY_MAX_PERCENT` 派生，避免配置调整时测试漂移；样本 15% 在任何
    合理上限下都应被剔，正好上限/缺值/下跌三档分别验边界与 fail-open。
    """

    def _sig(symbol: str, pct: float | None) -> dict:
        return {
            "symbol": symbol,
            "name": "票" + symbol[-2:],
            "price": 10.0,
            "percent": pct,
            "speed_1": 0.5, "speed_3": 0.5, "speed_5": 0.5,
            "amount_surge": 2.0, "vol_ratio": 3.0, "pct_rank": 0.98,
            "consistency": "全正", "volume_price": "配合",
            "persist": 7, "main_net": 8e6,
        }

    cap = crosssection.CS_DISPLAY_MAX_PERCENT
    sigs = [
        _sig("SZ300201", cap + 3.0),  # 超上限 → 剔
        _sig("SZ300202", cap),  # 正好上限 → 留
        _sig("SZ300203", None),  # 缺值 → fail-open 留
        _sig("SZ300204", -3.0),  # 跌 → 留
    ]
    monkeypatch.setitem(crosssection._state, "last_signals", sigs)
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    payload = crosssection.snapshot_payload()
    assert {r["symbol"] for r in payload["groups"]["persist"]} == {"SZ300202", "SZ300203", "SZ300204"}
    assert payload["hidden_pct"] == 1
    assert payload["display_pct_max"] == cap
    assert payload["display_pct_note"] == crosssection._pct_gate_note(1)
    assert f"{cap:g}%" in payload["display_pct_note"]


def test_snapshot_payload_includes_daily_group_without_touching_current_groups(monkeypatch):
    """日级候选是独立组：进面板载荷、带口径说明，但不改变持续/新进的展示行。"""
    daily = {
        "symbol": "SZ300999", "name": "日级", "price": 10.0, "first_price": 10.0,
        "appearances": 9, "reentries": 2, "first_seq": 100000,
        "first_percent": 4.0, "first_pct_rank": 0.999, "first_main_net": 8e6,
        "first_consistency": "全正", "first_volume_price": "配合",
        "max_pct": 0.999, "last_percent": 2.0, "last_main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    monkeypatch.setitem(crosssection._state, "daily_features", {"SZ300999": daily})
    monkeypatch.setitem(crosssection._state, "last_signals", [])
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "morning")
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    payload = crosssection.snapshot_payload()
    assert payload["active_session"] == "morning"
    assert payload["groups"]["daily"][0]["symbol"] == "SZ300999"
    assert payload["groups"]["afternoon"] == []
    assert "重进2次" in payload["groups"]["daily"][0]["profile"]
    assert payload["groups"]["persist"] == [] and payload["groups"]["new"] == []
    assert "不进飞书" in payload["daily_note"]


def test_snapshot_payload_switches_to_afternoon_group(monkeypatch):
    """下午只显示下午组：daily 组必须为空，且口径说明切到下午窗口。"""
    pm = {
        "symbol": "SZ300888", "name": "下午", "price": 20.0,
        "appearances": 10, "reentries": 1, "max_pct": 0.999,
        "last_percent": 3.0, "last_main_net": 9e6,
        "consistency": "全正", "volume_price": "配合",
    }
    monkeypatch.setitem(crosssection._state, "pm_features", {"SZ300888": pm})
    monkeypatch.setitem(crosssection._state, "daily_features", {})
    monkeypatch.setitem(crosssection._state, "last_signals", [])
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "afternoon")
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    payload = crosssection.snapshot_payload()
    assert payload["active_session"] == "afternoon"
    assert payload["groups"]["afternoon"][0]["symbol"] == "SZ300888"
    assert payload["groups"]["daily"] == []
    assert "下午候选" in payload["active_note"]
    assert "13:00~14:30" in payload["active_note"]


def test_terminal_block_prints_daily_group(monkeypatch):
    """日级组在终端 `≡` 块里独立成段；面板解析器靠 `· 今日候选（N 只）` 认段。"""
    daily = {
        "symbol": "SZ300999", "name": "日级", "price": 10.0, "first_price": 10.0,
        "appearances": 9, "reentries": 2, "first_seq": 100000,
        "first_percent": 4.0, "first_pct_rank": 0.999, "first_main_net": 8e6,
        "first_consistency": "全正", "first_volume_price": "配合",
        "max_pct": 0.999, "last_percent": 2.0, "last_main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    current = {
        "symbol": "SZ300001", "name": "逐轮", "price": 10.0, "percent": 1.0,
        "persist": 8, "pct_rank": 0.98, "main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    fresh = {**current, "symbol": "SZ300002", "name": "新票", "persist": 1}
    monkeypatch.setitem(crosssection._state, "daily_features", {"SZ300999": daily})
    monkeypatch.setitem(crosssection._state, "last_signals", [current, fresh])
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "morning")
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    block = crosssection.format_terminal_block()
    assert "· 今日候选（1 只）" in block
    assert "SZ300999 日级 10.00 +4.00%" in block
    assert "重进2次" in block
    # 口径正文不进终端（已移 docs / 面板 note）；段头仍为可解析的 `· 名（N 只）`。
    assert "日级聚合" not in block
    # 顺序：持续 → 新进 → 今日候选（日级锚点放最后）。
    assert block.index("持续 ") < block.index("新进（") < block.index("· 今日候选（")


def test_terminal_block_switches_to_afternoon_group(monkeypatch):
    pm = {
        "symbol": "SZ300888", "name": "下午", "price": 20.0,
        "appearances": 10, "reentries": 1, "max_pct": 0.999,
        "last_percent": 3.0, "last_main_net": 9e6,
        "consistency": "全正", "volume_price": "配合",
    }
    monkeypatch.setitem(crosssection._state, "pm_features", {"SZ300888": pm})
    monkeypatch.setitem(crosssection._state, "daily_features", {})
    monkeypatch.setitem(crosssection._state, "last_signals", [])
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "afternoon")
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    block = crosssection.format_terminal_block()
    assert "· 下午候选（1 只）" in block
    assert "今日候选" not in block
    assert "SZ300888 下午 20.00 +3.00%" in block


def test_snapshot_payload_is_disabled_by_default():
    """进程内还没观测过（或本层被关）⇒ 只有 `enabled: False`，不带任何行。"""
    payload = crosssection.snapshot_payload()
    if payload.get("enabled"):
        pytest.skip("本机进程已观测过横截面状态（模块级状态非测试隔离），跳过默认态断言")
    assert payload == {"enabled": False}


def test_profile_flow_delta_is_optional_and_uses_actual_rounds() -> None:
    """资金持续性尾段：增量 + 真实轮距（基准回退时非 5）；缺值回退旧四段。"""
    base = {
        "percent": 4.2, "consistency": "全正", "volume_price": "配合", "persist": 9,
        "main_net": 4.213e7, "amount": 6.2e8,
        "main_delta": 1.8e7, "main_delta_rounds": 5,
    }
    assert crosssection.profile_text(base).endswith("·近5轮+1800万")
    assert crosssection.profile_text({**base, "main_delta_rounds": 2}).endswith("·近2轮+1800万")
    assert crosssection.profile_text({**base, "main_delta": -2.1e8}).endswith("·近5轮-2.1亿")
    assert crosssection.profile_text({**base, "main_delta": 0.0}).endswith("·近5轮持平")
    # 缺增量 / 缺轮距 ⇒ 整段省略（不硬凑「近0轮—」）
    assert "·近" not in crosssection.profile_text({**base, "main_delta": None})
    assert "·近" not in crosssection.profile_text({**base, "main_delta_rounds": None})
    assert "·近" not in crosssection.profile_text({**base, "main_delta": float("nan")})


def test_profile_reentry_marker_is_display_only() -> None:
    """「重进N次」只追加画像尾段；缺值/低于阈值不硬凑，不改 profile 其余段。"""
    base = {
        "percent": 4.2, "consistency": "全正", "volume_price": "配合", "persist": 9,
        "main_net": 4.213e7, "amount": 6.2e8,
    }
    assert "重进" not in crosssection.profile_text(base)
    assert "重进" not in crosssection.profile_text({**base, "reentries": 0})
    from scanner.config import CS_REENTRY_MARK_MIN

    n = CS_REENTRY_MARK_MIN
    assert crosssection.profile_text({**base, "reentries": n}).endswith(f"·重进{n}次")
    # 增量尾段与重进尾段可共存（顺序固定：增量在前，重进在后）。
    with_both = crosssection.profile_text(
        {**base, "main_delta": 1.8e7, "main_delta_rounds": 5, "reentries": n}
    )
    assert with_both.endswith(f"·近5轮+1800万·重进{n}次")


def test_ai_panel_row_regex_accepts_flow_delta_and_old_four_segments() -> None:
    """面板素材解析：新五段行拆出增量，旧四段行仍可解析（不静默丢行）。"""
    from scanner.ai_digest.panel import _CROSSSECTION_ROW_RE

    new = "  1. SZ300001 火箭 10.55 +5.50% | 启动·持续9轮·量价齐升·主力+4213万(占额6.8%)·近5轮+1800万"
    old = "  2. SZ300002 稳A 10.00 +0.30% | 蓄势·持续6轮·稳步走强·资金—"
    reentry = "  3. SZ300003 回锅 10.00 +0.30% | 蓄势·持续9轮·动向不明·资金—·重进2次"
    both = (
        "  4. SZ300004 双尾 10.00 +0.30% | 启动·持续9轮·量价齐升·主力+4213万(占额6.8%)"
        "·近5轮+1800万·重进3次"
    )
    m = _CROSSSECTION_ROW_RE.match(new)
    assert m is not None
    assert m.group("delta") == "+1800万" and m.group("delta_rounds") == "5"
    m2 = _CROSSSECTION_ROW_RE.match(old)
    assert m2 is not None
    m3 = _CROSSSECTION_ROW_RE.match(reentry)
    assert m3 is not None and m3.group("reentries") == "2"
    m4 = _CROSSSECTION_ROW_RE.match(both)
    assert m4 is not None and m4.group("delta") == "+1800万" and m4.group("reentries") == "3"
    assert m2.group("delta") is None


def test_daily_group_compresses_when_frozen(monkeypatch):
    """10:00 后且成员未变 ⇒ 日级组压成一行名单 + 定格标注（2026-12-03 用户诉求）。

    R6 的进票窗口是 09:30~10:00（`is_daily_r6`），窗口关闭后组在数学上不可能变 ——
    逐行重印 5 条恒等清单只是占屏。压缩只影响**展示**：名单、只数、落库都不变。
    """
    daily = {
        "symbol": "SZ300999", "name": "日级", "price": 10.0, "first_price": 10.0,
        "appearances": 9, "reentries": 0, "first_seq": 100000,
        "first_percent": 4.0, "first_pct_rank": 0.999, "first_main_net": 8e6,
        "first_consistency": "全正", "first_volume_price": "配合",
        "max_pct": 0.999, "last_percent": 2.0, "last_main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    monkeypatch.setitem(crosssection._state, "daily_features", {"SZ300999": daily})
    monkeypatch.setitem(crosssection._state, "last_signals", [])
    monkeypatch.setitem(crosssection._state, "daily_changed", False)
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "morning")
    # 固定时钟：冻结判据含 `now_seq > CS_DAILY_ENTRY_END`，用真时钟会变成时间炸弹
    # （09:xx 跑测试时窗口未关 ⇒ 不压缩 ⇒ 假红）。
    monkeypatch.setattr(
        crosssection, "_now", lambda: datetime(2026, 12, 3, 10, 30, 0, tzinfo=BEIJING_TZ)
    )
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    block = crosssection.format_terminal_block()
    # 段头仍在（`panel._CROSSSECTION_SECTION_RE` 的唯一数据源）。
    assert "· 今日候选（1 只）" in block
    assert "后定格" in block and "本轮无变化" in block and "日级" in block
    # 逐行画像行不再出现（那是 5 行的来源）。
    assert "SZ300999 日级 10.00" not in block


def test_terminal_block_survives_panel_parse(monkeypatch):
    """终端块 → `ai_digest/panel.py` 解析：三段行型必须都被认。

    守卫点（2026-12-03 差点踩到）：新进组标题若写成「新进 N 只（…）」，
    `_CROSSSECTION_NEW_RE` 逐字要求 `新进（`，整行摘要会**静默消失**（素材少票、
    无告警）。同理日级组头必须保留 `· 名（N 只）`（`_CROSSSECTION_SECTION_RE`
    的数据来源，去掉即丢「分节」字段）。
    """
    from scanner.ai_digest.panel import parse_panel_text

    daily = {
        "symbol": "SZ300999", "name": "日级", "price": 10.0, "first_price": 10.0,
        "appearances": 9, "reentries": 0, "first_seq": 100000,
        "first_percent": 4.0, "first_pct_rank": 0.999, "first_main_net": 8e6,
        "first_consistency": "全正", "first_volume_price": "配合",
        "max_pct": 0.999, "last_percent": 2.0, "last_main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    steady = {
        "symbol": "SZ300001", "name": "逐轮", "price": 10.0, "percent": 1.0,
        "persist": 8, "pct_rank": 0.98, "main_net": 8e6,
        "consistency": "全正", "volume_price": "配合",
    }
    fresh = {**steady, "symbol": "SZ300002", "name": "新票", "persist": 1}
    monkeypatch.setitem(crosssection._state, "daily_features", {"SZ300999": daily})
    monkeypatch.setitem(crosssection._state, "last_signals", [steady, fresh])
    monkeypatch.setattr(crosssection, "active_session", lambda seq: "morning")
    monkeypatch.setitem(
        crosssection._state,
        "health",
        {**crosssection._state["health"], "enabled": True, "state": "ok"},
    )
    block = crosssection.format_terminal_block()
    snap = parse_panel_text("```text\n" + block + "\n```")
    assert snap is not None
    cs_region = next(r for r in snap.regions if "横截面" in r.title)
    got = {row["symbol"]: row for row in cs_region.rows}
    assert set(got) == {"SZ300001", "SZ300002", "SZ300999"}
    assert got["SZ300001"]["分节"] == "中部分位" or got["SZ300001"]["分节"] == "边缘分位"
    assert got["SZ300002"]["分节"] == "新进"
    assert got["SZ300999"]["分节"] == "今日候选"
