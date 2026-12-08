"""今日优选「每日对账单」：每天收盘前最后一轮推哪几只 → 真实结果如何。

目的（用户 2026-12-08）：不搞复杂验证体系，把每天实际看到的「今日优选」
建议和它的真实结果一一对账，攒几周一眼看出这东西靠不靠谱。

口径：
- 每天取**最后一轮**（≈14:57，用户实际看到的最后那版）的今日优选候选；
- 准入/排序用生产同款 `cs_pick_replay.pick`（在榜≥30/涨幅<8%/资金闸/掉榜宽限）；
- 买入价 = 该轮 price；当日收益 = 当日收盘价/买入价 − 1；
- 次日收益 = 次一交易日 close/当日 close − 1（用户真实操作「次日卖」参考）。

⚠ 历史是**回放**（今天规则套历史信号），"选哪几只"非当时真实建议，
   但买入价/收盘价/次日价均为真实数据，收益计算可信。

只读，不写库；输出 CSV 到 logs/pick_ledger.csv 供人工周复盘。
用法：python scripts/pick_ledger.py [--csv]
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import (  # noqa: E402
    CS_PICK_MAX_N,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
)
from scanner.db.schema import get_conn  # noqa: E402
from scripts.cs_pick_replay import build_rounds, load_close, pick  # noqa: E402

CSV_PATH = ROOT / "logs" / "pick_ledger.csv"


def build_ledger(conn: sqlite3.Connection) -> list[dict]:
    rounds = build_rounds(conn)  # [(date, round_seq, [候选...])]，候选带 persist/ret 等
    close = load_close(conn)
    # 每天的最后一轮
    last: dict[str, tuple[int, list[dict]]] = {}
    for day, seq, cand in rounds:
        if day not in last or seq > last[day][0]:
            last[day] = (seq, cand)

    ledger: list[dict] = []
    for day in sorted(last):
        _seq, cand = last[day]
        picks = pick(cand, CS_PICK_MIN_SEEN, CS_PICK_MAX_PCT, CS_PICK_MAX_N, min_net=CS_PICK_MIN_MAIN_NET)
        if not picks:
            ledger.append({"date": day, "symbol": "—", "name": "（当日无合格票）", "buy": "",
                           "close": "", "intraday_pct": "", "nextday_pct": "", "persist": ""})
            continue
        for p in picks:
            sym = p["symbol"]
            buy = p["price"]
            cp = close.get((day, sym))
            intraday = (cp / buy - 1) * 100 if cp else None
            ledger.append({
                "date": day, "symbol": sym, "name": p.get("name") or sym,
                "buy": round(buy, 2), "close": round(cp, 2) if cp else "",
                "intraday_pct": round(intraday, 2) if intraday is not None else "",
                "nextday_pct": "", "persist": int(p["persist"]) if p.get("persist") else "",
            })
    return ledger


def _next_day(day: str, close: dict) -> str:
    days = sorted({d for d, _ in close})
    return days[days.index(day) + 1] if day in days and days.index(day) + 1 < len(days) else ""


def fill_nextday(conn: sqlite3.Connection, ledger: list[dict]) -> None:
    close = load_close(conn)
    for row in ledger:
        if not row.get("buy"):
            continue
        nd = _next_day(row["date"], close)
        if nd and row.get("close"):
            ndc = close.get((nd, row["symbol"]))
            if ndc:
                row["nextday_pct"] = round((ndc / row["close"] - 1) * 100, 2)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--csv", action="store_true", help="写出 logs/pick_ledger.csv")
    args = ap.parse_args(argv)
    conn = get_conn()
    try:
        ledger = build_ledger(conn)
        fill_nextday(conn, ledger)
    finally:
        conn.close()

    print("=" * 84)
    print("今日优选 · 每日对账（每天最后一轮 14:57 的建议 → 真实结果）")
    print("=" * 84)
    print("⚠ 关键口径差：全天每轮回放 +1.47%（一天 450 次机会里挑，实盘做不到）；")
    print("  本表 = 每天最后一轮（14:57，距收盘仅 3 分钟）= 你实际看到的版本。")
    print("  历史行为回放（今天规则套历史信号）；买入价/收盘价/次日价均为真实数据。")
    print(f"{'日期':<12}{'代码':<11}{'名称':<10}{'买入':>8}{'收盘':>8}{'当日%':>9}{'次日%':>9}{'轮次':>6}")
    cur_day = ""
    for r in ledger:
        if r["date"] != cur_day:
            cur_day = r["date"]
            print("-" * 84)
        print(f"{r['date']:<12}{r['symbol']:<11}{r['name']:<10}"
              f"{str(r['buy']):>8}{str(r['close']):>8}{str(r['intraday_pct']):>9}"
              f"{str(r['nextday_pct']):>9}{str(r['persist']):>6}")

    # 汇总（仅有效行）
    valid = [r for r in ledger if r.get("intraday_pct") != ""]
    if valid:
        import statistics
        intr = [r["intraday_pct"] for r in valid]
        nd = [r["nextday_pct"] for r in valid if r.get("nextday_pct") != ""]
        print("=" * 84)
        print(f"合计 {len(valid)} 条建议：当日均 {statistics.mean(intr):+.2f}%  "
              f"回落率 {sum(1 for x in intr if x < 0) / len(intr):.1%}", end="")
        if nd:
            print(f"  次日均 {statistics.mean(nd):+.2f}%（n={len(nd)}）")
        else:
            print()

    if args.csv:
        CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["date", "symbol", "name", "buy", "close",
                                              "intraday_pct", "nextday_pct", "persist"])
            w.writeheader()
            w.writerows(ledger)
        print(f"\nCSV 已写: {CSV_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
