"""主板连扳「启动点」观察区（2026-12-04 首版；2026-12 实证重构）。

解决的问题：主板强票在真正连扳前有一段可识别结构。初版规则按**常山北明
一只票**总结（强启动日 → 高位分歧 → 假破位不破强日收盘 → 当日反包站回），
全市场实证只覆盖 4.8% 的连板启动点、命中区晋级率≈基准（见
docs/research/mbl-launch-startup-2026-12.md）。本版改为两层：

  Layer 1 形态识别：7 类互斥标签（间隔式 / 涨停后回调 / 深度调整 /
           均线下方 / 假破位反包 / 高位回调 / 平淡突破）。**纯展示，不过滤**。
  Layer 2 启动判据：两条实证稳健的结构，任一成立即命中
           ① 洗盘后企稳：T-2 涨幅 ≤ -7% 且 T-1 跌幅 > -8%（唯一显著特征 p=0.0001）
           ② 常山北明式反包（初版规则，保留为假破位反包类的子形态）

数据源：
  · 样本：主循环已抓取的 `fetch_biaosheng()` board_items；
  · 当日快照：`market_extra_cache.fund_flow`（既有 f62 单源，零新增请求）；
  · 日线：`adapter.fetch_kline(symbol, MBL_KLINE_DAYS)`，按 symbol+交易日缓存，
    只用 `date < today` 的历史 bar ⇒ 无前视、不随盘中重复取数。

本模块只维护进程内状态，和 `crosssection` 同款：
  `observe()` 写入，`format_terminal_block()` / `snapshot_payload()` 读取。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping

from scanner.config import (
    MBL_CURRENT_MIN_MAIN_NET,
    MBL_CURRENT_MIN_PCT,
    MBL_ENABLED,
    MBL_FORM_HIGH_DIST,
    MBL_FORM_MA20,
    MBL_FORM_PIERCE_RATIO,
    MBL_FORM_PULLBACK_DIST,
    MBL_FORM_ZT_COUNT,
    MBL_FORM_ZT_LOOKBACK,
    MBL_HOLD_RATIO,
    MBL_KLINE_DAYS,
    MBL_SHAKEOUT_MAX_PCT,
    MBL_STAGE_PENDING,
    MBL_STAGE_STARTED,
    MBL_STARTED_MIN_PCT,
    MBL_STRONG_MIN_PCT,
    MBL_TOP_N,
    MBL_WASH_FORMS,
    MBL_WASH_LOOKBACK,
    MBL_WASH_T1_MIN_PCT,
    MBL_WASH_T2_MAX_PCT,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_MAINBOARD_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")

_state: dict[str, Any] = {
    "date": "",
    "time": "",
    "rows": [],
    "forms": [],
    "checked": 0,
}

_kline_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def _bar_get(bar: Any, key: str) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(key)
    return getattr(bar, key, None)


def _is_mainboard(symbol: str, name: str = "") -> bool:
    code = symbol[-6:] if len(symbol) >= 6 else symbol
    if not code.startswith(_MAINBOARD_PREFIXES):
        return False
    return "ST" not in name.upper()


def _kline_bars(adapter: Any, symbol: str, today: str) -> list[dict[str, Any]]:
    key = (symbol, today)
    bars = _kline_cache.get(key)
    if bars is None:
        raw = adapter.fetch_kline(symbol, MBL_KLINE_DAYS + 4) or []
        bars = [
            {
                "date": str(_bar_get(b, "date") or ""),
                "open": _num(_bar_get(b, "open")),
                "high": _num(_bar_get(b, "high")),
                "low": _num(_bar_get(b, "low")),
                "close": _num(_bar_get(b, "close")),
                "percent": _num(_bar_get(b, "percent")),
                "volume": _num(_bar_get(b, "volume")),
            }
            for b in raw
            if str(_bar_get(b, "date") or "") < today
        ]
        bars.sort(key=lambda b: b["date"])
        _kline_cache[key] = bars
    return bars


def _bar_pct(bar: Mapping[str, Any]) -> float | None:
    return _num(bar.get("percent"))


#: 形态字母 → 展示标签（单源；字母与实证报告 §三 一致）。
MBL_FORM_LABELS: dict[str, str] = {
    "A": "A 间隔式",
    "B": "B 涨停后回调",
    "C": "C 深度调整",
    "D": "D 均线下方",
    "E": "E 假破位反包",
    "F": "F 高位回调",
    "G": "G 平淡突破",
}


def classify_form(hist: list[dict[str, Any]]) -> tuple[str, str]:
    """启动前形态分类（互斥标签）。**纯展示，不过滤。**

    返回 (形态字母, 简短说明)。字母与实证报告 docs/research/mbl-launch-startup-2026-12.md
    §三 一致：A 间隔式 / B 涨停后回调 / C 深度调整 / D 均线下方 /
    E 假破位反包 / F 高位回调 / G 平淡突破。
    展示时用 `form_label(letter)` 拼完整标签。
    """
    if len(hist) < 3:
        return "?", "数据不足"
    b1, b2 = hist[-1], hist[-2]

    zt_n = sum(1 for b in hist[-MBL_FORM_ZT_LOOKBACK:]
               if (_bar_pct(b) or 0) >= 9.8)
    if zt_n >= MBL_FORM_ZT_COUNT:
        return "A", f"近{MBL_FORM_ZT_LOOKBACK}日{zt_n}次涨停"

    if zt_n == 1:
        p1 = _bar_pct(b1) or 0.0
        if p1 <= -4:
            return "B", "涨停后深回调"
        return "B", "涨停后整理"

    closes = [float(b["close"]) for b in hist[-10:] if b.get("close")]
    c1 = b1.get("close")
    hi10 = max(closes) if closes else None
    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_HIGH_DIST:
            return "C", f"距10日高{dist:.0f}%"

    ma20_closes = [float(b["close"]) for b in hist[-20:] if b.get("close")]
    if len(ma20_closes) >= 20 and c1:
        ma20 = sum(ma20_closes) / len(ma20_closes)
        if ma20 and (c1 / ma20 - 1) * 100 <= MBL_FORM_MA20:
            return "D", f"低于MA20 {(c1/ma20-1)*100:.0f}%"

    # 假破位：低点破前一日收盘但收盘拉回（实证占比最高的形态）
    c2 = b2.get("close")
    low1, close1 = b1.get("low"), b1.get("close")
    if (c2 and low1 is not None and close1 is not None
            and low1 < c2 and close1 >= c2 * MBL_FORM_PIERCE_RATIO):
        return "E", f"低点破{c2:.2f}后收回"

    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_PULLBACK_DIST:
            return "F", f"距10日高{dist:.0f}%"

    return "G", "无明显形态"


def form_label(letter: str) -> str:
    """形态字母 → 展示标签（缺字母回退原样）。"""
    return MBL_FORM_LABELS.get(letter, letter or "?")


def detect_wash(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """洗盘后企稳判据（实证唯一显著特征）。

    T-2 涨幅 ≤ MBL_WASH_T2_MAX_PCT（先杀后拉）且 T-1 跌幅 > MBL_WASH_T1_MIN_PCT
    （排除连续杀跌：大跌日普跌会被误判成个股洗盘）。

    只看历史 bar ⇒ 无前视。
    """
    hist = bars[-MBL_WASH_LOOKBACK:]
    if len(hist) < 2:
        return None
    t1_pct = _bar_pct(hist[-1])
    t2_pct = _bar_pct(hist[-2])
    if t1_pct is None or t2_pct is None:
        return None
    if t2_pct > MBL_WASH_T2_MAX_PCT:
        return None
    if t1_pct <= MBL_WASH_T1_MIN_PCT:
        return None
    return {
        "wash_date": hist[-2]["date"],
        "wash_pct": t2_pct,
        "settle_date": hist[-1]["date"],
        "settle_pct": t1_pct,
    }


def detect_start(bars: list[dict[str, Any]], quote: Mapping[str, Any],
                 form: str = "") -> dict[str, Any] | None:
    """启动点判定；只用历史日线 + 当日盘中快照，不读未来数据。

    `form` = 形态字母（classify_form 的返回值）。判据①（洗盘后企稳）**仅适用于**
    MBL_WASH_FORMS 指定的形态（实证：B/C 命中晋级率 47.8%/41.5%，而 E 类 0%、
    A 类仅 30.2%）⇒ 形态不对时只走判据②（反包启动）。
    form 缺省（空）时不做形态过滤，仅当调用方已自行判定。

    返回 None 表示不命中（形态标签仍会由调用方单独取）。
    """
    hist = bars[-MBL_KLINE_DAYS:]
    if len(hist) < 4:
        return None
    # 已经在连扳中（昨收仍是涨停）不算启动点。
    last_pct = hist[-1]["percent"]
    if last_pct is not None and last_pct >= MBL_STRONG_MIN_PCT:
        return None

    wash = None
    if not form or form in MBL_WASH_FORMS:
        wash = detect_wash(bars)
    rebound = detect_rebound(hist, quote)

    if wash is None and rebound is None:
        return None

    out: dict[str, Any] = {"kind": "wash" if wash is not None else "rebound"}
    if wash is not None:
        out.update({
            "wash_date": wash["wash_date"],
            "wash_pct": wash["wash_pct"],
            "settle_date": wash["settle_date"],
            "settle_pct": wash["settle_pct"],
        })
    if rebound is not None:
        out.update({
            "strong_date": rebound["strong_date"],
            "strong_close": rebound["strong_close"],
            "shake_date": rebound["shake_date"],
            "shake_close": rebound["shake_close"],
        })
    return out


def detect_rebound(hist: list[dict[str, Any]], quote: Mapping[str, Any]) -> dict[str, Any] | None:
    """常山北明式反包启动判定（初版规则，保留为「假破位反包」类的子形态）。

    强启动日 → 高位分歧换手 → 假破位不破强日收盘 → 当日反包站回。
    只用历史日线 + 当日盘中快照，不读未来数据。
    """
    if len(hist) < 4:
        return None
    # 已经在连扳中（昨收仍是涨停）不算启动点。
    last_pct = hist[-1]["percent"]
    if last_pct is not None and last_pct >= MBL_STRONG_MIN_PCT:
        return None

    strong = None
    for i in range(len(hist) - 3, -1, -1):
        pct = hist[i]["percent"]
        close = hist[i]["close"]
        if pct is not None and close and pct >= MBL_STRONG_MIN_PCT:
            strong = hist[i]
            break
    if not strong or not strong["close"]:
        return None
    s_close = strong["close"]

    shake = None
    for b in hist[hist.index(strong) + 1 :]:
        pct, low, close = b["percent"], b["low"], b["close"]
        if (
            pct is not None
            and pct <= MBL_SHAKEOUT_MAX_PCT
            and low is not None
            and close is not None
            and low <= s_close * 1.03
            and close >= s_close * MBL_HOLD_RATIO
        ):
            shake = b
            break
    if shake is None:
        return None

    cur_pct = _num(quote.get("percent"))
    cur_price = _num(quote.get("price") or quote.get("current"))
    main_net = _num(quote.get("main_net"))
    if (
        cur_pct is None
        or cur_pct < MBL_CURRENT_MIN_PCT
        or cur_price is None
        or cur_price <= s_close
        or main_net is None
        or main_net <= MBL_CURRENT_MIN_MAIN_NET
    ):
        return None

    return {
        "strong_date": strong["date"],
        "strong_close": s_close,
        "shake_date": shake["date"],
        "shake_close": shake["close"],
    }


def _fmt_money(v: float | None) -> str:
    if v is None:
        return "资金—"
    sign = "+" if v > 0 else "-"
    mag = abs(v)
    return f"主力{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"主力{sign}{mag / 1e4:.0f}万"


def _row_from(board: Mapping[str, Any], quote: Mapping[str, Any], evidence: Mapping[str, Any],
              form: str, form_note: str) -> dict[str, Any]:
    symbol = str(board.get("symbol") or "")
    name = str(board.get("name") or quote.get("name") or symbol)
    price = _num(quote.get("price") or quote.get("current"))
    pct = _num(quote.get("percent"))
    main_net = _num(quote.get("main_net"))

    # 阶段：今日已拉升 ⇒ 「已启动」（确认）；否则 ⇒ 「待启动」（进场时机）。
    # ⚠ 判据①（洗盘后企稳）不看当日涨幅 ⇒ 今日拉升前就能命中，属「待启动」；
    #   判据②（反包启动）本身就要求当日大涨 ⇒ 必属「已启动」。
    started = pct is not None and pct >= MBL_STARTED_MIN_PCT
    stage = MBL_STAGE_STARTED if started else MBL_STAGE_PENDING

    if evidence.get("kind") == "wash":
        profile = (
            f"洗盘后企稳·{evidence['wash_date']} {evidence['wash_pct']:+.2f}% → "
            f"{evidence['settle_date']} {evidence['settle_pct']:+.2f}%企稳·"
            f"{_fmt_money(main_net)}"
        )
        section = "洗盘后企稳"
    else:
        profile = (
            f"反包启动·强日{evidence['strong_date']} {evidence['strong_close']:.2f}·"
            f"回踩{evidence['shake_date']} {evidence['shake_close']:.2f}·{_fmt_money(main_net)}"
        )
        section = "反包启动"

    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "percent": pct,
        "persist": 0,
        "profile": profile,
        "section": section,
        "stage": stage,
        "form": form_label(form),
        "form_letter": form,
        "form_note": form_note,
        "main_net": main_net,
        "rank_change": _num(board.get("rank_change")) or 0.0,
    }


def observe(conn: Any, adapter: Any, board_items: list[dict] | None) -> None:
    """从本轮飙升榜主板票里筛启动点；外部取数失败按空处理。

    形态标签对**所有**检查过的主板票都算（纯展示不过滤）；只有启动判据
    命中的才进 rows。
    """
    if not MBL_ENABLED or not board_items or not is_trading_time():
        return
    now: datetime = now_beijing()
    today = now.date().isoformat()
    if _state["date"] != today:
        _state.update({"date": today, "time": "", "rows": [], "checked": 0, "forms": []})
        _kline_cache.clear()

    candidates = [
        b for b in board_items
        if _is_mainboard(str(b.get("symbol") or ""), str(b.get("name") or ""))
    ]
    if not candidates:
        # 本轮没有主板榜票：清空命中并归零检查数（否则会沿用上一轮的 checked，
        # 让「本轮没取到样本」在终端长得像「检查了 N 只」）。
        _state.update({"rows": [], "checked": 0, "forms": [],
                       "time": now.strftime("%H:%M:%S")})
        return

    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    rows: list[dict[str, Any]] = []
    forms: list[dict[str, Any]] = []
    checked = 0
    for b in candidates:
        symbol = str(b.get("symbol") or "")
        quote = dict(quotes.get(symbol) or {})
        quote.setdefault("name", b.get("name"))
        quote.setdefault("current", b.get("current"))
        if quote.get("percent") is None:
            quote["percent"] = b.get("percent")
        try:
            bars = _kline_bars(adapter, symbol, today)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点 K 线跳过 %s: %s: %s", symbol, type(e).__name__, e)
            continue
        checked += 1
        hist = bars[-MBL_KLINE_DAYS:]
        form, form_note = classify_form(hist)
        evidence = detect_start(bars, quote, form)
        if evidence:
            rows.append(_row_from(b, quote, evidence, form, form_note))
        else:
            forms.append({"symbol": symbol, "name": str(b.get("name") or symbol),
                          "form": form_label(form), "form_note": form_note})

    rows.sort(key=lambda r: (-(r["main_net"] or 0), -(r["rank_change"] or 0), r["symbol"]))
    forms.sort(key=lambda f: f["symbol"])
    _state.update({"time": now.strftime("%H:%M:%S"), "rows": rows[:MBL_TOP_N],
                   "checked": checked, "forms": forms})


def note() -> str:
    return (
        "待启动 = 洗盘后企稳（T-2跌幅≥7%且T-1未连续杀跌，不看当日涨幅）；"
        "已启动 = 反包启动（强日≥9.5%→分歧≤-5%→假破位不破强日收盘×0.95→"
        "当日≥5%站回、主力>0）；形态标签7类仅展示；"
        "仅飙升榜主板票，5 只上限，观察段"
    )


def _form_histogram() -> str:
    """形态分布（一行）：A间隔式/B涨停后回调/C深度调整/D均线下方/
    E假破位反包/F高位回调/G平淡突破。"""
    forms = _state.get("forms") or []
    rows = list(_state["rows"])
    # 命中的票也算进分布（它们的形态已算出）
    extra = [{"form": r.get("form")} for r in rows]
    counts: dict[str, int] = {}
    for f in list(forms) + extra:
        key = str(f.get("form") or "?")
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    parts = []
    for key in sorted(counts):
        parts.append(f"{key}×{counts[key]}")
    return "形态分布 " + " ".join(parts)


def format_terminal_block() -> str:
    if not MBL_ENABLED:
        return ""
    pending = [r for r in _state["rows"] if r.get("stage") == MBL_STAGE_PENDING]
    started = [r for r in _state["rows"] if r.get("stage") == MBL_STAGE_STARTED]
    if not _state["rows"]:
        # 命中 0 也要留痕：否则「本轮没跑」与「跑了没命中」在终端长得一模一样
        # （用户为此问过一次「没显示是不是没数据」）。checked=0（非交易时段/
        # 飙升榜无主板票）时不打印，避免空噪音。
        if not _state["checked"]:
            return ""
        lines = [
            f"◆ 主板连扳启动点 · {_state['time']} | "
            f"检查 {_state['checked']} 只主板榜票 | 命中 0 只（无启动点）"
        ]
        hist = _form_histogram()
        if hist:
            lines.append(f"  {hist}")
        return "\n".join(lines)

    lines = [
        f"◆ 主板连扳启动点 · {_state['time']} | 检查 {_state['checked']} 只主板榜票 | 命中 {len(_state['rows'])} 只",
    ]
    if pending:
        lines.append("  — 待启动（结构成立·今日未拉升）")
        for i, r in enumerate(pending, 1):
            lines.append(f"    {i}. {_row_line(r)}")
    if started:
        lines.append("  — 已启动（今日已拉升·确认）")
        for i, r in enumerate(started, 1):
            lines.append(f"    {i}. {_row_line(r)}")
    lines.append(f"  {note()}")
    hist = _form_histogram()
    if hist:
        lines.append(f"  {hist}")
    return "\n".join(lines)


def _row_line(r: Mapping[str, Any]) -> str:
    price = f"{r['price']:.2f}" if r.get("price") is not None else "—"
    pct = f"{r['percent']:+.2f}%" if r.get("percent") is not None else "—%"
    return (f"{r['symbol']} {r['name']} {price} {pct} | "
            f"[{r.get('form') or '?'}] {r['profile']}")


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED:
        return {"enabled": False}
    rows = _state["rows"]
    return {
        "enabled": True,
        "time": _state["time"],
        "checked": int(_state["checked"]),
        "note": note(),
        "form_histogram": _form_histogram(),
        "pending": [r for r in rows if r.get("stage") == MBL_STAGE_PENDING],
        "started": [r for r in rows if r.get("stage") == MBL_STAGE_STARTED],
        "rows": [_signal_row(r) for r in rows],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板复用横截面列（不新增前端 cell 定义），画像/分节由本模块单源给。"""
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "price": r.get("price"),
        "percent": r.get("percent"),
        "persist": r.get("persist") or 0,
        "profile": r.get("profile"),
        "section": r.get("section"),
        "stage": r.get("stage"),
        "form": r.get("form"),
    }

__all__ = [
    "classify_form",
    "detect_rebound",
    "detect_start",
    "detect_wash",
    "form_label",
    "format_terminal_block",
    "note",
    "observe",
    "snapshot_payload",
]
