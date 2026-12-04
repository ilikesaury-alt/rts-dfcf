"""飞书推送测试。

覆盖：
  1. 推送决策 should_push（空池 / 冷却 / ok-change / ok-timeout / disabled / has_content）
  2. push_feishu 编排（view=None 短路、成功回写状态、失败不回写、_post_card 重试语义）
  3. FEISHU_TOP_N 门控与去重同源（_view_symbols 与 build_feishu_card 同常量）
  4. 飙升区（hot_rows）：去重键**不含**飙升票、但参与「有内容」判据（2026-09-15 P1）
  5. 飙升行定宽：_COLS_HOT_FEISHU 每列宽度 ≥ 格式化输出上界，行宽不随数据参差（2026-09-15 P2）
  6. 失败/成功都写日志、且写进**被隔离的**日志目录（2026-09-15 P3）
  7. _post_card 失败信息带全现场（code / http / body / hook 指纹）
  8. v1 回捞区（hist_rows，2026-09-16）：与飙升区同款 —— 进去重键会击穿节流、
     参与「有内容」判据、行定宽、列数与终端 COLS_HIST 一致、分节在飙升区之前

注意：should_push 是纯函数，依赖模块级 FEISHU_WEBHOOK / PUSH_MIN_INTERVAL；
PushState 可注入，避免原 _last_push_time/_last_push_symbols 散落 global 的 monkeypatch。
日志目录由 conftest 的 autouse fixture `_isolate_log_dir` 重定向到 tmp，
故本文件任何用例都不可能写到生产 logs/。

⚠ 2026-09-28（严格过滤门）两处**故意**的行为变更，本文件已同步：
  · 冷却常量 FEISHU_MIN_INTERVAL → PUSH_MIN_INTERVAL（2026-10-09 起取 300s，
    与旧常量同值；用例一律引用常量本身，改秒数不必改测试）；
  · 冷却从「票集未变才查」改为**一律查**（旧逻辑下票集一变就绕过冷却直接推，
    这才是 2026-09-28 全天推 ~50 张的机制）；去重键同步从
    `main_rows[:FEISHU_TOP_N]` 改为**过滤门通过集**。
  过滤门本身的判定测试在 tests/test_push_gate.py。
"""

from pathlib import Path
from typing import Any, cast

from scanner.config import PUSH_MIN_INTERVAL
from scanner.feishu import (
    PushState,
    _build_crosssection_card,
    _crosssection_symbols,
    build_feishu_card,
    crosssection_has_content,
    push_feishu,
    should_push,
)

# ── should_push 决策表 ──


def test_should_push_disabled_without_webhook(monkeypatch):
    """未配置 webhook → disabled，整体不推。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "")
    d = should_push(PushState(), {"SZ300001"}, 1000.0)
    assert d.push is False and d.reason == "disabled"


def test_should_push_empty_pool(monkeypatch):
    """配置 webhook 但本轮无任何可展示票 → empty，不推空卡片。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    d = should_push(PushState(), set(), 1000.0)
    assert d.push is False and d.reason == "empty"


def test_should_push_cooldown_is_unconditional(monkeypatch):
    """冷却**不再**以「票集未变」为前提（2026-09-28）。

    旧语义：票集一变就绕过冷却直接推 —— 这正是推送量的真正机制。
    Lark 限流是按时间的、不是按内容的，所以冷却必须是无条件的时间闸。
    """
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    state = PushState(last_time=1000.0, last_symbols={"SZ300001"})
    # 同一时刻、票集**变了** → 仍应被冷却拦住
    d = should_push(state, {"SZ300001", "SZ300002"}, 1000.0)
    assert d.push is False and d.reason == "cooldown"


def test_should_push_ok_when_changed_after_cooldown(monkeypatch):
    """过冷却 + 票集变化 → ok。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    state = PushState(last_time=1000.0, last_symbols={"SZ300001"})
    d = should_push(state, {"SZ300001", "SZ300002"}, 1000.0 + PUSH_MIN_INTERVAL)
    assert d.push is True and d.reason == "ok"


def test_should_push_unchanged_after_cooldown(monkeypatch):
    """过冷却但**票集未变** → 不重推（避免每 15 分钟发一张内容相同的卡）。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    state = PushState(last_time=1000.0, last_symbols={"SZ300001"})
    d = should_push(state, {"SZ300001"}, 1000.0 + PUSH_MIN_INTERVAL)
    assert d.push is False and d.reason == "unchanged"


# ── push_feishu 编排 ──


def _fake_view(symbols, *, hot_rows=None, hist_rows=None, offboard_rows=None):
    """构造最小 ScanView 替身，只含 _view_symbols / view_has_content / build_feishu_card 读取的字段。

    main_rows 项需有 .entry(dict) / .rank / .accum / .score；
    flow_pct_map / weak / warnings 为渲染所需最小集合。

    2026-09-14：`show_core_dip` / `core_dip_rows` / `pool_rows` / `pool_total` 四个桩字段
    已移除 —— 卡片不再画 v2 池选与核心低吸两节，头部也不再读池选计数。
    2026-09-15：新增 `hot_rows`（默认 None = 该区块为空），供飙升区门控与「有内容」判据用。
    2026-09-16：新增 `hist_rows`（默认 None = 回捞区为空）—— 该字段是 build_feishu_card /
    view_has_content 用 getattr 读的，桩必须显式持有，否则「回捞区有内容」的用例会静默退化成
    「该区为空」而假绿。
    2026-09-21：`final_pick_lines` 桩字段随终选参考区整体删除而移除 —— 卡片不再有该节，
    `view_has_content` 也不再认它（原先「仅终选参考有内容也推卡」的用例改用 hist_rows 表达）。
    2026-09-22：新增 `offboard_rows`（默认 None = B 段为空）—— 同上理由：build_feishu_card
    用 getattr 读它，桩不持有就会把「B 段小标题」用例静默成「该段不存在」而假绿。
    """

    class _Row:
        def __init__(self, sym):
            self.entry = {"symbol": sym, "name": "股", "score": 70, "_candidate": None}
            self.rank = 1
            self.accum = 5.0
            self.score = 70

    class _View:
        def __init__(self, syms):
            self.main_rows = [_Row(s) for s in syms]
            self.flow_pct_map = {}
            self.weak = False
            self.warnings = []
            self.hot_rows = hot_rows
            self.hist_rows = hist_rows
            self.offboard_rows = offboard_rows

    # duck-typed 替身：结构上满足 push_feishu/_view_symbols/build_feishu_card 的读取面，
    # cast 仅为通过类型检查（测试桩不继承 ScanView）。
    return cast(Any, _View(symbols))


def _fake_hot(**over):
    """构造一条 HotCandidate（飙升区行），默认值为「正常交易中的创业板票」。"""
    from scanner.hot_watch import HotCandidate

    fields: dict[str, Any] = {
        "symbol": "SZ300001",
        "code": "300001",
        "name": "特锐德",
        "exchange": "SZ",
        "current": 23.45,
        "percent": 5.6,
        "rank_change": 1234,
        "rank": 8,
        "volume": 1.2e7,
        "amount": 2.9e8,
        "market_capital": 1.2e10,
        "turnover_rate": 3.4,
        "volume_ratio": 1.23,
        "score": 78.5,
        "streak": 3,
    }
    fields.update(over)
    return HotCandidate(**fields)


def _fake_offboard(**over):
    """构造一条 OffboardCandidate（B 段榜外行），默认值为「正常交易中的创业板票」。"""
    from scanner.offboard_watch import T2, OffboardCandidate

    fields: dict[str, Any] = {
        "symbol": "SZ300201",
        "code": "300201",
        "name": "榜外样本",
        "tier": T2,
        "exchange": "SZ",
        "current": 10.0,
        "percent": 5.0,
        "accum_5d": 6.0,
        "volume_ratio": 2.5,
        "main_pct": 3.0,
        "volume": 2.0e6,
        "amount": 8.0e7,
        "market_capital": 3.6e9,
        "float_market_capital": 3.0e9,
        "turnover_rate": 3.0,
        "status": 1,
        "ff_pct": 2.0,
    }
    fields.update(over)
    return OffboardCandidate(**fields)


def _fake_hist(**over):
    """构造一条 HistCandidate（v1 回捞区行），默认值为「2 日前进过 v1、今日回调到位」。"""
    from scanner.historical_watch import HistCandidate

    fields = {
        "symbol": "SZ300750",
        "code": "300750",
        "name": "宁德时代",
        "current": 180.55,
        "percent": -4.2,
        "vol_ratio": 1.35,
        "rec_date": "2026-09-14",
        "rec_days_ago": 2,
        "rec_category": "momentum",
        "rec_score": 72,
        "cum_pct": 3.5,
        "market_cap": 8.0e11,
        "accum_5d": -2.5,
        "score": 66.4,
        "reasons": ["回调到位", "量能未缩"],
    }
    fields.update(over)
    return HistCandidate(**fields)


def _section_titles(card) -> list[str]:
    """卡片中所有分节标题（**◆ xxx** 开头的 div）——用于「画了哪些节」的断言。"""
    return [
        e["text"]["content"].splitlines()[0]
        for e in card["elements"]
        if e.get("tag") == "div" and e.get("text", {}).get("content", "").startswith("**◆")
    ]


def test_push_feishu_none_view_returns_false(monkeypatch):
    """回归（2026-08-17 审查修复）：view 为 None（无 conn / 今日无推荐）不推。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    assert push_feishu(None, gem_total=10) is False


def test_push_feishu_success_updates_state(monkeypatch):
    """推送成功 → 回写 last_time / last_symbols；返回 True。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    calls = []
    monkeypatch.setattr("scanner.feishu._post_card", lambda card: calls.append(1) or (True, None))
    state = PushState(last_time=0.0, last_symbols=set())
    ok = push_feishu(_fake_view({"SZ300001"}), gem_total=10, state=state)
    assert ok is True
    assert calls == [1]
    assert state.last_symbols == {"SZ300001"}
    assert state.last_time > 0


def test_push_feishu_failure_does_not_update_state(monkeypatch):
    """推送失败（_post_card 返回非 0）→ 返回 False，且不回写状态（避免「假冷却」）。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    monkeypatch.setattr("scanner.feishu._post_card", lambda card: (False, "飞书返回非 0: xxx"))
    state = PushState(last_time=0.0, last_symbols=set())
    ok = push_feishu(_fake_view({"SZ300001"}), gem_total=10, state=state)
    assert ok is False
    assert state.last_symbols == set()  # 未回写
    assert state.last_time == 0.0


# ── 日志落盘：隔离 + 成功也记一行（2026-09-15 P3）──


def test_push_feishu_logs_to_isolated_dir(monkeypatch):
    """回归：失败只写进被隔离的 tmp 日志目录，绝不落到生产 logs/feishu_push.log。

    修复前本文件用 `(False, "飞书返回非 0: xxx")` 这个**测试桩假串**模拟失败，却走真实的
    `log_event` → 每跑一次单测就往生产 logs/feishu_push.log 追加一行假失败。那串 `xxx`
    在飞书的真实错误码里根本不存在（真实是 19024 Key Words Not Found / 19001 token invalid …），
    排查「推送为什么没到」时被这堆假记录带偏过。用户可见现象：日志里「今天 18 次推送失败」，
    实际那 18 条全是 pytest 生成的。
    """
    import scanner.log_utils as log_utils

    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    monkeypatch.setattr("scanner.feishu._post_card", lambda card: (False, "飞书返回非 0: 测试桩"))
    assert push_feishu(_fake_view({"SZ300001"}), gem_total=10, state=PushState()) is False

    monkeypatch.setattr("scanner.feishu._post_card", lambda card: (True, None))
    assert push_feishu(_fake_view({"SZ300002"}), gem_total=10, state=PushState()) is True

    text = (Path(log_utils.LOG_DIR) / "feishu_push.log").read_text(encoding="utf-8")
    assert "push failed: 飞书返回非 0: 测试桩" in text
    # 成功也记一行：否则「最后一条是 push failed」会被误读成「一直坏着」
    assert "push ok:" in text
    # 日志里不得出现 token 本身，只有指纹
    assert "example.com/hook" not in text


def test_post_card_failure_reports_full_context(monkeypatch):
    """_post_card 的失败信息必须带 code / http / body / hook 指纹。

    原实现只有 `飞书返回非 0: {msg}` 一句 —— 分不清「飞书明确拒绝」与「根本不是飞书在回话」
    （代理/网关返回的 JSON 也长这样）。2026-09-15 排查推送时正是卡在这里。
    """
    import scanner.feishu as fh

    class _Resp:
        status_code = 200
        text = '{"code":19024,"data":{},"msg":"Key Words Not Found"}'

        def json(self):
            return {"code": 19024, "data": {}, "msg": "Key Words Not Found"}

    secret = "https://open.feishu.cn/open-apis/bot/v2/hook/2c288ae5-4468-47d0"
    monkeypatch.setattr(fh, "FEISHU_WEBHOOK", secret)
    monkeypatch.setattr(fh.requests, "post", lambda *a, **k: _Resp())

    ok, err = fh._post_card({"elements": []})
    assert ok is False
    assert err is not None
    for want in ("19024", "Key Words Not Found", "http=200", "hook="):
        assert want in err, f"失败信息缺少 {want}：{err}"
    assert "2c288ae5" not in err, "日志不得回显 token 本身"


def test_post_card_non_json_response_keeps_retry_and_body(monkeypatch):
    """响应非 JSON（代理/网关错误页）时仍重试 1 次，并保留状态码与正文片段。"""
    import scanner.feishu as fh

    class _Resp:
        status_code = 502
        text = "<html>502 Bad Gateway</html>"

        def json(self):
            raise ValueError("not json")

    calls: list = []

    def _fake_post(*a, **k):
        calls.append(1)
        return _Resp()

    monkeypatch.setattr(fh, "FEISHU_WEBHOOK", "https://example.com/hook")
    monkeypatch.setattr(fh.requests, "post", _fake_post)
    monkeypatch.setattr(fh.time, "sleep", lambda s: None)

    ok, err = fh._post_card({"elements": []})
    assert ok is False and len(calls) == 2, "非 JSON 仍应退避重试 1 次（与外部故障同口径）"
    assert err is not None and "502" in err and "Bad Gateway" in err


# ── FEISHU_TOP_N 门控与去重同源 ──


def test_view_symbols_matches_what_the_card_actually_shows(monkeypatch):
    """去重键 == 卡片**实际画出的**行集（2026-09-28 口径变更）。

    旧契约是 `main_rows[:FEISHU_TOP_N]`（10 行），现已改为**严格过滤门通过集**且
    单卡硬上限 `PUSH_MAX_ROWS`。本用例锁的不变式没变 —— **去重键与展示条数同源**，
    杜绝「卡片推了但去重没算到」。变的只是那个数从 FEISHU_TOP_N 换成了 PUSH_MAX_ROWS。
    """
    from scanner.config import PUSH_MAX_ROWS
    from scanner.feishu import _view_symbols

    syms = [f"SZ30000{i}" for i in range(PUSH_MAX_ROWS + 3)]
    view = _fake_view(syms)
    view_syms = _view_symbols(view)

    card = build_feishu_card(view, gem_total=100)
    section_divs = [
        e
        for e in card["elements"]
        if e.get("tag") == "div" and e.get("text", {}).get("content", "").startswith("**◆ v1 池选**")
    ]
    assert section_divs, "卡片应含「v1 池选」分节"
    first_section = section_divs[0]["text"]["content"]
    shown_lines = [ln for ln in first_section.splitlines() if ln.strip().startswith("`")]
    assert len(shown_lines) == PUSH_MAX_ROWS
    # 去重集合恰好覆盖被展示的那些
    assert view_syms == set(syms[:PUSH_MAX_ROWS])


# ── v1 回捞区（hist_rows，2026-09-16）：与飙升区同款门控、分节在飙升之前 ──


def test_hist_only_view_is_pushable_and_hist_is_a_dedup_key(monkeypatch):
    """回捞区有行、主线空池 → 卡片有内容可推；且回捞票过门后**计入**去重键。

    2026-09-28 口径反转：旧版因「回捞的今日涨幅/量比是分钟级刷新」而排除它，
    但那个前提在门上线后已不成立（门要求量比 ≥2 才放行，剩下的本就不是噪声）。
    `_fake_hist` 的 `rec_category="momentum"`（先验 10.0% = A 档）⇒ 无需量比即过门。
    """
    from scanner.feishu import _view_symbols, view_has_content

    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    view = _fake_view([], hist_rows=[_fake_hist()])

    assert _view_symbols(view) == {"SZ300750"}, "回捞票过门后应计入去重键"
    assert view_has_content(view) is True, "仅回捞区有内容时也必须可推"

    card = build_feishu_card(view, gem_total=100)
    assert any("v1 回捞" in t for t in _section_titles(card)), "卡片应画出回捞区"
    ok = should_push(PushState(), _view_symbols(view), 1000.0, has_content=view_has_content(view))
    assert ok.push is True and ok.reason == "ok"


def test_hist_section_precedes_hot():
    """分节顺序与终端一致（v1 池选 → v1 回捞 → 沪深飙升）。

    顺序不是装饰：两区都自称"与上方口径独立"，若卡片里回捞排在飙升之后，读者会把它
    当成飙升区的子表。
    """
    view = _fake_view(["SZ300001"], hist_rows=[_fake_hist()], hot_rows=[_fake_hot()])
    card = build_feishu_card(view, gem_total=100)
    titles = _section_titles(card)

    ordered = [t for t in titles if ("回捞" in t or "飙升" in t)]
    assert ordered == ["**◆ v1 回捞**", "**◆ 沪深飙升 · 极有可能大涨**"], f"分节顺序与终端不一致：{titles}"


def test_card_marks_new_entry_in_v1_section():
    """本轮新进池票在卡片 v1 池选行尾打「新」——与终端同一条判定（MainRow.is_new_entry）。

    守卫的是**两出口同源**：终端的行尾「新」由 render 读 row.is_new_entry 画出，卡片由
    _row_line 读同一个字段。若只改一端，用户会在终端看到「新」而卡片看不到（或反之），
    而两边的票集本来就来自同一份 ScanView。
    """
    view = _fake_view(["SZ300001", "SZ300002"])
    view.main_rows[0].is_new_entry = True
    card = build_feishu_card(view, gem_total=100)
    section = next(
        e["text"]["content"]
        for e in card["elements"]
        if e.get("tag") == "div" and e.get("text", {}).get("content", "").startswith("**◆ v1 池选**")
    )
    assert section.count(" 新") == 1, f"「新」标记应恰好落在 1 行上：{section!r}"


def test_hist_row_width_is_uniform():
    """回捞行可见宽度恒定（含双宽「—」与各列上界值）。

    与 test_hot_row_width_is_uniform 同一套判据：任何一列宽度定小了都会红，
    「数值列宁可错列也不截断」的下界由末段两条断言钉住。
    """
    from scanner.display import _vis_len
    from scanner.feishu import _COLS_HIST_FEISHU, _fmt_hist_row_feishu

    expected = sum(w for w, _ in _COLS_HIST_FEISHU) + (len(_COLS_HIST_FEISHU) - 1) + 2  # 分隔空格 + 反引号
    cases = [
        {},  # 常规
        {"current": 0, "vol_ratio": 0, "cum_pct": 0},  # 字段缺失 → 全部「—」（最易触发字符数/可见宽度混用）
        {  # 各列上界（创业板涨跌幅上限 ±20%，累计涨幅量级按 ±999.99% 给）
            "current": 9999.99,
            "percent": -20.0,
            "cum_pct": -999.99,
            "vol_ratio": 99.99,
            "rec_days_ago": 9,
            "score": 100.0,
        },
        {"name": "超长名字啊"},  # 自由文本列超宽 → 必须截断而不是撑宽
        {"rec_category": "known_new_face"},  # 最长真实桶名（14 列）→ 恰好占满、不溢出
    ]
    widths = {_vis_len(_fmt_hist_row_feishu(_fake_hist(**c), i)) for i, c in enumerate(cases, 1)}
    assert widths == {expected}, f"行宽参差：{sorted(widths)}（应恒为 {expected}）"

    # 数值列宽度不足会走截断 —— 比错列更糟（显示错值），故单独钉住上界不被截断
    extreme = _fmt_hist_row_feishu(_fake_hist(current=9999.99, accum_5d=-99.9, vol_ratio=99.99), 1)
    assert "9999.99" in extreme and "-99.9%" in extreme and "99.99" in extreme


def test_hist_row_columns_match_terminal():
    """列数必须与终端 COLS_HIST 一致（列序/含义由 _COLS_HIST_FEISHU 的逐列注释对齐）。"""
    from scanner.display import COLS_HIST
    from scanner.feishu import _COLS_HIST_FEISHU

    assert len(_COLS_HIST_FEISHU) == len(COLS_HIST), "终端加/删了列，卡片压缩列规格没跟着改"


def test_hist_tail_marks_stay_outside_the_fixed_width_block():
    """回捞行的行尾标记必须追加在反引号**之外**，定宽部分宽度不受影响。

    塞进定宽块会撑破列对齐 —— 本区所有行共用一套列宽，一行变宽会让其后每列错位
    （`_pad` 对超宽单元格只会 pad 0 个空格，不会报错）。
    同时钉死卡片用 **emoji** 而不是终端那套 ANSI 三角：卡片是 lark_md，
    ANSI 色码会原样显示成乱码。

    2026-09-16：成形函数由 `_hist_tail_feishu` 改名为 `_marks_tail_card`（接收
    裸 ff_pct/beauty 而非候选对象），因为**飙升区也要用同一份** —— 标记是跨展示区
    通用的，不该只有回捞区画。

    2026-09-28：断言改用**负向** flow —— 正流入 🟢/🟢🟢 已撤下（实测无区分度，
    依据见 view.model._FUND_FLOW_ICON 注释），故本用例的样例数据改为 ff_pct=-6.0。
    """
    from scanner.display import _vis_len
    from scanner.feishu import _fmt_hist_row_feishu, _marks_tail_card

    c = _fake_hist(ff_pct=-6.0, beauty="稳")
    base = _fmt_hist_row_feishu(c, 1)
    tail = _marks_tail_card(c.ff_pct, c.beauty)

    assert tail == " 🔴 稳"
    assert _vis_len(base) == 77, "定宽块宽度不应受行尾标记影响"
    assert "🔴" not in base, "标记必须在块外"

    assert _marks_tail_card(None, "") == ""  # 无数据 → 不标
    assert _marks_tail_card(0.0, "") == ""  # 中性档不显示（与主线同一精简口径）
    assert _marks_tail_card(-6.0, "") == " 🔴"
    assert _marks_tail_card(-9.0, "") == " 🔴🔴"
    # 正流入一律不画（2026-09-28 实测收窄）
    assert _marks_tail_card(9.0, "") == ""
    assert _marks_tail_card(6.0, "") == ""


def test_marks_tail_card_is_shared_by_both_watch_regions():
    """飙升区与回捞区必须走**同一个**行尾标记成形函数（标记跨区通用）。

    此前只有回捞区画标记、飙升区不画 —— 同一条判定（`fund_flow_signal` /
    `display_gates.beauty_marks_daily`）在两个出口两种待遇。本用例从**渲染结果**
    反查：两个区的卡片行都必须带上标记，说明两边都调了它。
    """
    from scanner.feishu import _marks_tail_card, build_feishu_card

    view = _fake_view(
        [],
        hot_rows=[_fake_hot(ff_pct=-6.2, beauty="稳")],
        hist_rows=[_fake_hist(ff_pct=-6.2, beauty="稳")],
    )
    text = str(build_feishu_card(view, gem_total=100))
    assert text.count("🔴 稳") >= 2, f"两个区都应带行尾标记：{text}"
    # 成形口径本身（emoji 而非 ANSI 三角、中性档留空）由上面那条用例钉住
    assert _marks_tail_card(-6.2, "稳") == " 🔴 稳"
    assert "▲" not in text, "卡片是 lark_md，不能出现终端那套 ANSI 三角"


def test_fund_flow_mark_tables_stay_in_sync():
    """终端 ANSI 表与卡片 emoji 表的**键集**必须一致：形状不同，覆盖范围不许分叉。

    2026-09-28 把正向两档从两处同时撤下靠的是人眼同步（两份表、两个模块）。
    本用例把「只画负向两档」这条边界钉死 —— 以后谁只在一侧加/删一个键，这里就红。
    today_report 那份是第三张（纯文本）表，形状不同但键集同一，一并守住。
    """
    from scanner.feishu import _FUND_FLOW_EMOJI
    from scanner.view.model import _FUND_FLOW_ICON
    from today_report import _flow_icon

    assert set(_FUND_FLOW_ICON) == set(_FUND_FLOW_EMOJI) == {"out", "strong_out"}
    # 第三张表是函数而非 dict，按行为等价校验（键隐含在 dict 字面量里）
    assert _flow_icon(-5.0) and _flow_icon(-8.0)
    assert _flow_icon(5.0) == _flow_icon(8.0) == _flow_icon(0.0) == _flow_icon(None) == ""


def test_fmt_row_pool_card_marks_only_outflow():
    """v1 池选卡片行（`_fmt_row`）也只画负向 emoji —— 它与 `_marks_tail_card` 同表。

    2026-09-28 收窄时补：`_fmt_row` 直接查 `_FUND_FLOW_EMOJI`（不经过 `_marks_tail_card`），
    当时没有任何用例覆盖这条路径，表改了没人会知道。
    """
    from scanner.feishu import RowSnapshot, _fmt_row

    def row(ff_pct):
        return RowSnapshot(
            symbol="300001", name="测试票", pct=3.2, accum=5.0, prior_pct=17.9, ff_pct=ff_pct
        )

    assert "🔴" in _fmt_row(row(-6.0)), "负向照常画"
    assert _fmt_row(row(-9.0)).count("🔴") == 2, "强流出两枚"
    pos = _fmt_row(row(6.0))
    assert "🟢" not in pos and "🔴" not in pos, f"正流入不画 emoji：{pos}"
    assert pos.startswith("`") and pos.endswith("`"), "不画时行结构完整、不留残缺标记"
    assert pos == pos.rstrip(), "行尾不得残留空格"


def test_offboard_subtitle_identical_to_terminal_source():
    """B 段小标题的括号正文必须来自单源 `view.model.offboard_subtitle`。

    2026-09-22：终端与本卡片此前各写一份，且**两份都与实际 sort_key 不符** ——
    终端漏了「主力净占比」一整级；本卡片更是 09-21 层序翻转前的旧文案
    （「排序=量比→主力净占比·T1 量先动/T2 启动首日」，层序与实际的 **T2 在前**
    相反），且漏了「开盘静默窗」—— 而排序键的正确性正依赖那道窗口。
    两出口以单源为基准逐字对齐；排序键内容是否正确由
    tests/test_offboard_watch.py::test_offboard_subtitle_sort_text_matches_sort_key_behavior
    从**真实排序行为**反查。本用例只管「卡片有没有走单源」。
    """
    from scanner.feishu import build_feishu_card
    from scanner.view.model import offboard_subtitle

    view = _fake_view([], offboard_rows=[_fake_offboard()])
    text = str(build_feishu_card(view, gem_total=100))
    tail = text.split("— 榜外异动", 1)
    assert len(tail) == 2, f"卡片没有画 B 段小标题：{text}"
    body = tail[1]
    body = body[: body.index("）") + 1]
    assert body == offboard_subtitle(1), "飞书卡片小标题未走单源（两出口会漂移）"
    # 旧的错误层序不得复活
    assert "T1 量先动/T2" not in text
    assert "排序=量比→主力净占比" not in text


def test_hist_category_column_fits_longest_bucket():
    """终端与卡片的「上次v1桶」列都必须容得下最长真实桶名（14 个 ASCII 列）。

    2026-09-16 修：终端原宽 12，而 `known_new_face` / `early_momentum` 都是 14 列 ——
    `_pad` 对超宽单元格不补位（pad=max(0,…)），于是同一区里这些行比别的行宽、后续列整体错开。
    两出口同宽是本用例的重点：卡片压缩列规格唯独**不**收窄这一列。
    """
    from scanner.categories import CATEGORY_REGISTRY
    from scanner.display import COLS_HIST, _vis_len
    from scanner.feishu import _COLS_HIST_FEISHU

    longest = max(_vis_len(name) for name in CATEGORY_REGISTRY)
    assert COLS_HIST[9][0] == "上次v1桶", "列位置变了，本用例的索引与断言需同步"
    assert COLS_HIST[9][1] >= longest, f"终端列宽 {COLS_HIST[9][1]} < 最长桶名 {longest}"
    assert _COLS_HIST_FEISHU[9][0] >= longest, f"卡片列宽 {_COLS_HIST_FEISHU[9][0]} < 最长桶名 {longest}"


# ── 飙升区（hot_rows）：参与「有内容」判据、不参与去重键（2026-09-15 P1）──


def test_hot_only_view_is_pushable_but_hot_is_not_a_dedup_key(monkeypatch):
    """P1 回归：主线空池、飙升区有行 → 卡片仍有区块可画，必须能推。

    修复前 should_push 只按 symbols 判空 ⇒ 整卡不推，而终端 render_terminal 照画飙升区，
    与 build_feishu_card 声明的「与终端分节一一对应」直接矛盾。
    2026-09-28：同时钉死**飙升票过门后计入去重键**（`streak=3` 达兜底线）。
    """
    from scanner.feishu import _view_symbols, view_has_content

    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    view = _fake_view([], hot_rows=[_fake_hot()])

    assert _view_symbols(view) == {"SZ300001"}, "飙升票过门后应计入去重键"
    assert view_has_content(view) is True, "仅飙升区有内容时也必须可推"

    card = build_feishu_card(view, gem_total=100)
    assert any("沪深飙升" in t for t in _section_titles(card)), "卡片应画出飙升区"

    ok = should_push(PushState(), _view_symbols(view), 1000.0, has_content=view_has_content(view))
    assert ok.push is True and ok.reason == "ok"
    # 2026-09-28：缺省 has_content 不再退化为 empty —— 飙升票已计入去重键，
    # 「按票集判空」与「按过滤后内容判空」本轮一致。写死以防口径再分叉。
    assert should_push(PushState(), _view_symbols(view), 1000.0).reason == "ok"


def test_should_push_empty_only_when_card_has_no_section(monkeypatch):
    """四个来源（v1 池选 / v1 回捞 / 飙升 A 段 / 榜外 B 段）全空 → empty。

    2026-09-21：终选参考节随该区删除而移除 —— 原先本用例还断言「仅终选参考有内容也推卡」，
    那条命题现在由 test_hist_only_view_is_pushable_but_hist_is_not_a_dedup_key /
    test_hot_only_push_keeps_min_interval 等价覆盖（非 main_rows 来源照样算内容），
    故此处只保留「全空 ⇒ empty」这一半，避免与上述两例重复。
    """
    from scanner.feishu import view_has_content

    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    empty = _fake_view([])
    assert view_has_content(empty) is False
    assert should_push(PushState(), set(), 1000.0, has_content=view_has_content(empty)).reason == "empty"


def test_hot_only_push_keeps_min_interval(monkeypatch):
    """仅飙升区有内容时按 PUSH_MIN_INTERVAL 节流，而不是每轮（60s）一张卡。

    2026-09-28 口径变更：飙升票**现在计入去重键**了（经严格过滤门），因为门已把
    飙升区砍到只剩「连击≥3 ∨ 排名跃升≥30」的少数几只，变动不再是分钟级噪声。
    本用例因此改为验证**无条件冷却**：同一时刻即便票集变了也不推。
    """
    from scanner.feishu import _view_symbols, view_has_content

    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    view = _fake_view([], hot_rows=[_fake_hot()])
    syms, content = _view_symbols(view), view_has_content(view)
    assert syms == {"SZ300001"}, "飙升票过门后应计入去重键"
    now = 1000.0

    inner = should_push(PushState(last_time=now - 1, last_symbols=set()), syms, now, has_content=content)
    assert inner.reason == "cooldown"
    timed_out = should_push(
        PushState(last_time=now - PUSH_MIN_INTERVAL, last_symbols=set()), syms, now, has_content=content
    )
    assert timed_out.push is True


def test_push_feishu_posts_hot_only_card(monkeypatch):
    """端到端：仅飙升区的日子确实会 POST 出卡片（修复前 push_feishu 直接 return False）。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    posted: list = []
    monkeypatch.setattr("scanner.feishu._post_card", lambda card: posted.append(card) or (True, None))

    state = PushState()
    assert push_feishu(_fake_view([], hot_rows=[_fake_hot()]), gem_total=10, state=state) is True
    assert posted, "应有卡片被推送"
    assert any("沪深飙升" in t for t in _section_titles(posted[0]))
    # 2026-09-28：去重键改为「过滤门通过集」，飙升票过门后**要**计入
    assert state.last_symbols == {"SZ300001"}


# ── 飙升行定宽（2026-09-15 P2）──


def test_hot_row_width_is_uniform():
    """P2 回归：飙升行可见宽度必须恒定（含双宽「万手/亿手/★」与各列上界值）。

    修复前用 f-string 的 `{x:>10}` 按**字符数**补位，双宽单元把行撑宽 —— 实测同批 93/97/97。
    用例刻意取到 _COLS_HOT_FEISHU 各列的宽度上界（见其逐列注释），
    任何一列宽度定小了，本用例都会红。
    """
    from scanner.display import _vis_len
    from scanner.feishu import _COLS_HOT_FEISHU, _fmt_hot_row_feishu

    expected = sum(w for w, _ in _COLS_HOT_FEISHU) + (len(_COLS_HOT_FEISHU) - 1) + 2  # 分隔空格 + 反引号
    cases = [
        {},  # 常规
        # 全字段缺失 → 全部渲染为「—」（宽字符，最易触发字符数/可见宽度混用）
        {"volume": 0, "amount": 0, "market_capital": 0, "turnover_rate": 0, "volume_ratio": 0},
        # 各列上界
        {
            "volume": 9.99999e9,
            "amount": 9.99999e11,
            "market_capital": 9.999e11,
            "current": 9999.99,
            "percent": -9.9,
            "rank_change": 9999,
            "volume_ratio": 99.99,
            "turnover_rate": 99.9,
            "streak": 999,
        },
        {"name": "超长名字啊"},  # 自由文本列超宽 → 必须截断而不是撑宽
        {"sector": "长三角一体化经济带"},  # 板块名无上界 → 同样必须截断而非撑宽
        {"sector": ""},  # 板块取数失败 → 「—」（宽字符，最易触发字符数/可见宽度混用）
    ]
    widths = {_vis_len(_fmt_hot_row_feishu(_fake_hot(**c), i)) for i, c in enumerate(cases, 1)}
    assert widths == {expected}, f"行宽参差：{sorted(widths)}（应恒为 {expected}）"

    # 数值列宽度不足会走「截断」——比错列更糟（显示错值），故单独钉住上界不被截断
    extreme = _fmt_hot_row_feishu(_fake_hot(volume=9.99999e9, amount=9.99999e11), 1)
    assert "9999.99万手" in extreme and "9999.99亿" in extreme


def test_hot_row_columns_match_terminal():
    """列数必须与终端 COLS_HOT 一致（列序/含义由 _COLS_HOT_FEISHU 的逐列注释对齐）。"""
    from scanner.display import COLS_HOT
    from scanner.feishu import _COLS_HOT_FEISHU

    assert len(_COLS_HOT_FEISHU) == len(COLS_HOT), "终端加/删了列，卡片压缩列规格没跟着改"


def test_hot_row_score_and_tier_split_matches_terminal():
    """卡片与终端**同**一纪律：榜内飙升段 评分=分数/层=—，榜外两段 评分=—/层=T1|T2。

    2026-10-13 拆列。终端已改而卡片没改时，同一只票在手机上「评分」格显 `T2`、
    在终端显 `—` —— 两端对不上，而 `test_hot_row_columns_match_terminal` 只保**列数**、
    保不住**列含义**（这正是它长期没拦住这类漂移的原因），故单列一条。

    断言走**列位**而非裸 `in`：行是定宽空格分隔的，裸 `in` 分不清 `71.5` 落在评分列
    还是层列 —— 而「值落在错的列上」正是本条要拦的故障本身。
    """
    import re

    from scanner.feishu import _COLS_HOT_FEISHU, _fmt_hot_row_feishu

    score_pos, tier_pos = len(_COLS_HOT_FEISHU) - 3, len(_COLS_HOT_FEISHU) - 2
    assert _COLS_HOT_FEISHU[score_pos] == (5, "r"), "倒数第 3 列必须是「评分」"
    assert _COLS_HOT_FEISHU[tier_pos] == (3, "r"), "倒数第 2 列必须是「层」"

    def cells(c, *, board: bool) -> list[str]:
        line = _fmt_hot_row_feishu(c, 1, board_segment=board).strip("`")
        # 每格非空（最窄也是 "—"）⇒ 按空白串切分恰好还原 16 格，顺序即列序
        return re.split(r"\s+", line.strip())

    a = cells(_fake_hot(score=71.5, streak=1), board=True)
    assert a[score_pos] == "71.5", "榜内飙升段：评分列显复合分"
    assert a[tier_pos] == "—", "榜内飙升段无分层概念 ⇒ 层列显 —"

    b = cells(_fake_offboard(tier="T2"), board=False)
    assert b[score_pos] == "—", "榜外段没有复合分 ⇒ 评分列显 —（不是 0.0）"
    assert b[tier_pos] == "T2", "榜外段：层列显分层标记"


def test_repeat_tail_card_removed_from_card():
    """「反复进前十」🔥 尾标已按用户决策整体删除（2026-10-16）：榜外行卡片
    不得再出现 🔥 尾标（防半删状态 —— 渲染层曾残留会误染）。"""
    from scanner.feishu import _fmt_hot_row_feishu, _repeat_tail_card

    c = _fake_offboard()
    row = _fmt_hot_row_feishu(c, 1, board_segment=False)
    assert row.startswith("`") and row.endswith("`")
    assert "🔥" not in row
    assert _repeat_tail_card(c) == ""


def test_row_percent_uses_the_same_fallback_chain_as_terminal():
    """卡片涨幅必须与终端 `view.model.entry_display_quote` **同一条回退链**。

    2026-10-16 修复：`_row_percent` 此前自持「live → DB」两级链，**漏掉候选快照一级**
    ⇒ 一只无实时行情（批量补价漏批 / 停牌）但候选新鲜的票，终端显示盘中真值、卡片显示
    陈旧的落库值（同一只票两个涨幅）—— 违反 `RowSnapshot` docstring 声明的「与终端同口径」。
    """
    from scanner.feishu import _row_percent
    from scanner.models import Candidate, KlineSummary, StockInfo
    from scanner.view.model import entry_display_quote

    cand = Candidate(
        stock=StockInfo(
            symbol="SZ300099",
            name="测试",
            code="300099",
            percent=2.5,
            current=10.0,
            value=1e8,
            rank_change=0,
            rank=1,
        ),
        category="momentum",
        score=70,
        reason="",
        kline=KlineSummary(
            trend="", accumulated_pct=8.0, volume_ratio=1.0, bottom_confirmed=False, score=70, dimensions={}
        ),
    )
    # 无实时行情 + 候选新鲜 + DB 落库值陈旧 ⇒ 两端都必须取候选快照 2.5（不是 DB 的 1.0）
    entry = {"symbol": "SZ300099", "name": "测试", "percent": 1.0, "_candidate": cand}
    assert entry_display_quote(entry)[0] == 2.5, "终端取候选快照"
    assert _row_percent(entry) == 2.5, "卡片必须与终端同链（修复前会给 DB 的 1.0）"

    # live 0.00% 仍优先（合法涨幅，不得回退到候选 / DB）
    live0 = {
        "symbol": "SZ300099",
        "name": "测试",
        "percent": 1.0,
        "live_quote_available": True,
        "live_percent": 0.0,
        "live_current": 10.0,
        "_candidate": cand,
    }
    assert _row_percent(live0) == 0.0


# ── 2026-11-27：飞书只推横截面 ≡ 区 ──


def _cs_payload(*, persist=None, new=None, enabled=True, time="10:00:00"):
    return {
        "enabled": enabled,
        "state": "ok",
        "time": time,
        "valid_rows": 100,
        "signals": 2,
        "divergence": 0.12,
        "divergence_ok": True,
        "persist_min": 3,
        "hidden_mid": 1,
        "display_flow_note": "展示资金闸：主力净流入 > 300万 才占位（本轮剔 1 只）",
        "display_pct_note": "展示涨幅闸：当日涨幅 ≤ 12% 才占位（本轮剔 0 只）",
        "groups": {"persist": persist or [], "new": new or []},
    }


def _cs_row(symbol="SZ300001", *, section="顶部", persist=8):
    return {
        "symbol": symbol,
        "name": "甲",
        "price": 12.34,
        "percent": 5.67,
        "persist": persist,
        "profile": "启动·持续8轮·量价齐升·主力+4213万",
        "section": section,
    }


def test_crosssection_card_ignores_view_and_renders_only_cs_region():
    """传 cs_payload 时卡片只画 ≡ 区：旧四区的票/标题一律不得出现。"""
    payload = _cs_payload(
        persist=[_cs_row()],
        new=[_cs_row("SZ300002", section="中部", persist=1)],
    )
    card = build_feishu_card(_fake_view({"SZ999999", "SZ888888"}), 100, cs_payload=payload)
    text = str(card)

    assert "横截面简报" in text
    assert "≡ 横截面异动" in text
    assert "顶部分位" in text and "SZ300001" in text
    assert "新进（本轮首现" in text and "SZ300002" in text
    for banned in ("SZ999999", "SZ888888", "v1 池选", "v1 回捞", "沪深飙升", "榜外异动", "优选"):
        assert banned not in text, f"飞书卡片不应再含旧区内容：{banned}"


def test_crosssection_has_content_and_dedup_key():
    """判空/去重都只看横截面展示行；头部时间变化不制造假变化。"""
    payload = _cs_payload(persist=[_cs_row()])
    assert crosssection_has_content(payload) is True
    assert crosssection_has_content({"enabled": False}) is False
    assert crosssection_has_content(_cs_payload()) is False

    expected = {"SZ300001:8:顶部"}
    assert _crosssection_symbols(payload) == expected
    assert _crosssection_symbols(_cs_payload(persist=[_cs_row()], time="11:22:33")) == expected


def test_crosssection_card_marks_stale_fund_gate():
    """f62 整轮缺失时卡片必须显式说资金闸未生效，不能静默显示「剔 0 只」。"""
    payload = _cs_payload()
    payload["fund_gate_stale"] = True
    card = _build_crosssection_card(payload)
    text = str(card)
    assert "⚠资金闸未生效" in text


def test_crosssection_daily_group_never_enters_feishu():
    """日级组（今日优选池）只进终端/面板；不能参与飞书判空或去重，否则卡片与节流键会漂移。"""
    payload = _cs_payload()
    payload["groups"]["pick"] = [_cs_row("SZ300003")]
    assert crosssection_has_content(payload) is False
    assert _crosssection_symbols(payload) == set()


def test_push_feishu_crosssection_posts_even_when_view_is_none(monkeypatch):
    """无推荐时段（view=None）横截面照推；空 payload 则不推空卡。"""
    monkeypatch.setattr("scanner.feishu.FEISHU_WEBHOOK", "https://example.com/hook")
    posted = []

    def _fake_post(card):
        posted.append(card)
        return True, None

    monkeypatch.setattr("scanner.feishu._post_card", _fake_post)
    payload = _cs_payload(persist=[_cs_row()])
    state = PushState()

    assert push_feishu(None, 10, state=state, cs_payload=payload) is True
    assert posted and "SZ300001" in str(posted[0])
    assert state.last_symbols == {"SZ300001:8:顶部"}

    assert push_feishu(_fake_view({"SZ999999"}), 10, state=PushState(), cs_payload={"enabled": False}) is False
    assert len(posted) == 1
