"""研究脚本（非生产）：用**今天真实数据**跑主板连扳启动点完整链路。

链路 = 生产代码同一套：
  scanner.api.fetch_biaosheng  → 飙升榜主板票
  scanner.api.fetch_kline      → 雪球日线（生产同一源）
  scanner.db.queries.get_market_extra_snapshot → 当日资金流快照
  scanner.mainboard_launch_watch.observe / format_terminal_block

非交易时段 observe() 会早退，故此处直接调内部函数（与 observe 同一套逻辑：
classify_form + detect_start），并单独打印形态分布。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.api import fetch_biaosheng, fetch_kline, make_session  # noqa: E402
from scanner.config import (  # noqa: E402
    MBL_ENABLED,
    MBL_KLINE_DAYS,
    MBL_STARTED_MIN_PCT,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot  # noqa: E402
from scanner.mainboard_launch_watch import (  # noqa: E402
    _is_mainboard,
    classify_form,
    detect_start,
)

MAIN_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")


def main() -> None:
    now = now_beijing()
    today = now.date().isoformat()
    print(f"运行时刻 {now:%Y-%m-%d %H:%M:%S}（北京时间）")
    print(f"MBL_ENABLED={MBL_ENABLED}\n")

    session = make_session()
    items = fetch_biaosheng(session, 100)
    print(f"飙升榜 {len(items)} 条")

    candidates = [
        b for b in items
        if _is_mainboard(str(b.get("symbol") or ""), str(b.get("name") or ""))
    ]
    print(f"主板榜票 {len(candidates)} 只")
    for b in candidates:
        print(f"  {b.get('symbol')} {b.get('name')} "
              f"pct={b.get('percent')} rank_change={b.get('rank_change')}")

    conn = sqlite3.connect(ROOT / "scanner.db")
    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    print(f"\n当日资金流快照 {len(quotes)} 只（其中主板 "
          f"{sum(1 for s in quotes if s[-6:].startswith(MAIN_PREFIXES))} 只）\n")

    rows = []
    forms_hist: dict[str, int] = {}
    checked = 0
    for b in candidates:
        symbol = str(b.get("symbol") or "")
        quote = dict(quotes.get(symbol) or {})
        quote.setdefault("name", b.get("name"))
        quote.setdefault("current", b.get("current"))
        if quote.get("percent") is None:
            quote["percent"] = b.get("percent")
        try:
            raw = fetch_kline(session, symbol, MBL_KLINE_DAYS + 4) or []
        except Exception as e:  # noqa: BLE001
            print(f"  {symbol} K线失败 {type(e).__name__}: {e}")
            continue
        bars = [
            {"date": str(x.get("date") or ""), "open": x.get("open"),
             "high": x.get("high"), "low": x.get("low"),
             "close": x.get("close"), "percent": x.get("percent"),
             "volume": x.get("volume")}
            for x in raw if str(x.get("date") or "") < today
        ]
        bars.sort(key=lambda x: x["date"])
        if len(bars) < 4:
            print(f"  {symbol} 历史不足（{len(bars)} 根）")
            continue
        checked += 1
        form, form_note = classify_form(bars)
        forms_hist[form] = forms_hist.get(form, 0) + 1
        ev = detect_start(bars, quote)
        print(f"\n  {symbol} {b.get('name')}")
        print(f"    形态: {form}（{form_note}）")
        print("    末 3 根: " + " | ".join(
            f"{x['date']} {x['percent']:+.2f}% c={x['close']}" for x in bars[-3:]))
        print(f"    当日快照: pct={quote.get('percent')} price={quote.get('price')} "
              f"main_net={quote.get('main_net')}")
        if ev:
            pct = quote.get("percent")
            started = pct is not None and pct >= MBL_STARTED_MIN_PCT
            rows.append({
                "symbol": symbol, "name": str(b.get("name") or symbol),
                "percent": pct, "form": form, "form_note": form_note,
                "kind": ev.get("kind"),
                "stage": "已启动" if started else "待启动",
                "profile": (f"洗盘后企稳·{ev['wash_date']} {ev['wash_pct']:+.2f}% → "
                            f"{ev['settle_date']} {ev['settle_pct']:+.2f}%企稳")
                if ev.get("kind") == "wash" else
                (f"反包启动·强日{ev['strong_date']} {ev['strong_close']:.2f}·"
                 f"回踩{ev['shake_date']} {ev['shake_close']:.2f}"),
            })
            print(f"    [HIT] 命中：{ev.get('kind')} ⇒ {rows[-1]['stage']}")
        else:
            print("    [--] 未命中")

    print("\n" + "=" * 72)
    print(f"检查 {checked} 只主板榜票，命中 {len(rows)} 只")
    print("形态分布：" + " ".join(f"{k}×{v}" for k, v in sorted(forms_hist.items())))
    if rows:
        pending = [r for r in rows if r["stage"] == "待启动"]
        started = [r for r in rows if r["stage"] == "已启动"]
        print("\n-- 待启动（结构成立·今日未拉升）")
        for i, r in enumerate(pending, 1):
            print(f"  {i}. {r['symbol']} {r['name']} {r['percent']:+.2f}% | "
                  f"[{r['form']}] {r['profile']}")
        if not pending:
            print("  （无）")
        print("\n-- 已启动（今日已拉升·确认）")
        for i, r in enumerate(started, 1):
            print(f"  {i}. {r['symbol']} {r['name']} {r['percent']:+.2f}% | "
                  f"[{r['form']}] {r['profile']}")
        if not started:
            print("  （无）")
    print("=" * 72)


if __name__ == "__main__":
    main()
