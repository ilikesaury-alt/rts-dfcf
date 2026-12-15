"""研究脚本（非生产）：用**今日真实全市场主板票**跑判据①，检验实际命中情况。

比 mbl_today_real.py 更宽：不用飙升榜（收盘后只剩 32 条），改用今日资金流
快照里的全部 143 只主板票 + 雪球真实日线 ⇒ 看判据在真实数据上的命中率与形态分布。

⚠ 口径说明：这是**收盘后**回看（快照 14:59，K 线含到 12/02），等价于
「12/03 收盘时该买什么」的复盘，不是盘中实时口径。
"""

from __future__ import annotations

import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.api import fetch_kline, make_session  # noqa: E402
from scanner.config import (  # noqa: E402
    MBL_KLINE_DAYS,
    MBL_STARTED_MIN_PCT,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot  # noqa: E402
from scanner.mbl_rules import (  # noqa: E402
    MBL_FORM_LABELS,
    classify_form,
    setup_evidence,
)

MAIN_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")


def main() -> None:
    now = now_beijing()
    today = now.date().isoformat()
    conn = sqlite3.connect(ROOT / "scanner.db")
    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    session = make_session()

    symbols = sorted(s for s in quotes if s[-6:].startswith(MAIN_PREFIXES))
    print(f"{today} 资金流快照里的主板票 {len(symbols)} 只")
    print("（注：快照 14:59 截止，K 线取到 T-1=12/02 ⇒ 收盘后复盘口径）\n")

    rows = []
    forms_hist: dict[str, int] = defaultdict(int)
    n_ok = 0
    for sym in symbols:
        try:
            raw = fetch_kline(session, sym, MBL_KLINE_DAYS + 4) or []
        except Exception as e:  # noqa: BLE001 - 研究脚本：单票取数失败跳过
            print(f"  {sym} K线失败 {type(e).__name__}")
            continue
        bars = [
            {
                "date": str(x.get("date") or ""),
                "open": x.get("open"),
                "high": x.get("high"),
                "low": x.get("low"),
                "close": x.get("close"),
                "percent": x.get("percent"),
                "volume": x.get("volume"),
            }
            for x in raw
            if str(x.get("date") or "") < today
        ]
        bars.sort(key=lambda x: x["date"])
        if len(bars) < 20:
            continue
        n_ok += 1
        q = quotes[sym]
        form, form_note = classify_form(bars)
        form_label = MBL_FORM_LABELS.get(form, form)
        forms_hist[form_label] += 1
        ev = setup_evidence(bars)
        if ev:
            pct = q.get("percent")
            rows.append(
                {
                    "symbol": sym,
                    "name": q.get("name") or sym,
                    "percent": pct,
                    "form": form_label,
                    "kind": ev.get("kind"),
                    "stage": "已启动" if (pct is not None and pct >= MBL_STARTED_MIN_PCT) else "待启动",
                    "main_net": q.get("main_net"),
                    "ev": ev,
                }
            )

    print(f"K 线够长的 {n_ok} 只，命中 {len(rows)} 只\n")

    print("=== 形态分布（全样本）===")
    for k in sorted(forms_hist):
        print(f"  {k:<16} {forms_hist[k]:>4}")
    print("  （实证预期：E 33.7% / C 23.3% / B 21.2% / A 12.4%）")

    if rows:
        print("\n=== 命中明细 ===")
        pending = [r for r in rows if r["stage"] == "待启动"]
        started = [r for r in rows if r["stage"] == "已启动"]
        print(f"-- 待启动（结构成立·今日未拉升）{len(pending)} 只 --")
        for i, r in enumerate(pending, 1):
            ev = r["ev"]
            d = f"洗盘 {ev['wash_date']} {ev['wash_pct']:+.2f}% → {ev['settle_date']} {ev['settle_pct']:+.2f}%"
            mn = r["main_net"]
            mns = f"{mn / 1e8:+.2f}亿" if isinstance(mn, (int, float)) else "—"
            print(f"  {i}. {r['symbol']} {r['name']} {r['percent']:+.2f}% | [{r['form']}] {d} 主力{mns}")
        print(f"-- 已启动（今日已拉升·确认）{len(started)} 只 --")
        for i, r in enumerate(started, 1):
            print(f"  {i}. {r['symbol']} {r['name']} {r['percent']:+.2f}% | [{r['form']}]")


if __name__ == "__main__":
    main()
