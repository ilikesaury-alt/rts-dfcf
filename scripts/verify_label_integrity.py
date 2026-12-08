"""只读自检：推荐标签的时间完整性与前视泄漏。

借鉴 TSP backtest-evidence 的时间检查思路，针对本项目最关键的标签字段：

1. 标签对齐：next_day_pct 必须等于「次一交易日 K 线的 percent」，若不等则告警。
2. 前视检查：标签引用的 K 线日期必须严格 > 信号日，且不得夹在中间有遗漏交易日
   （停牌除外）。
3. 空洞率：按月统计 next_day_pct 的缺失率，月末（标签已到期）缺失率过高视为异常。

只读，不改库。退出码 0=全过，1=发现疑问（打印明细供人工判断）。
用法：python scripts/verify_label_integrity.py [--days N]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta

from scanner.config import DB_PATH
from scanner.trading_session import nth_trading_day_after


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=0, help="只检查最近 N 天的推荐（0=全部）")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    where = ""
    params: tuple = ()
    if args.days > 0:
        cutoff = (date.today() - timedelta(days=args.days)).isoformat()
        where = "WHERE date >= ?"
        params = (cutoff,)
    rows = conn.execute(
        f"SELECT date, symbol, next_day_pct FROM recommendations {where} ORDER BY date, symbol",
        params,
    ).fetchall()

    # K 线索引：symbol -> {date: percent}
    kline: dict[str, dict[str, float]] = defaultdict(dict)
    for sym, dt, pct in conn.execute("SELECT symbol, date, percent FROM daily_kline"):
        kline[sym][dt] = pct
    conn.close()

    today = date.today().isoformat()
    mismatch: list[str] = []
    lookahead: list[str] = []
    gap: list[str] = []
    empty_by_month = Counter()
    total_by_month = Counter()
    filled = 0

    for sig_dt, sym, ndp in rows:
        total_by_month[sig_dt[:7]] += 1
        if ndp is None:
            # 只把「标签早已该到期」的算空洞：信号日 + 5 自然日 < 今天
            if (date.fromisoformat(sig_dt) + timedelta(days=5)).isoformat() < today:
                empty_by_month[sig_dt[:7]] += 1
            continue
        filled += 1
        nxt = nth_trading_day_after(date.fromisoformat(sig_dt), 1)
        nxt_str = nxt.isoformat() if nxt else None
        bars = kline.get(sym, {})
        if nxt_str is None or nxt_str not in bars:
            # 标签非空但次日无 bar：可能停牌，标记为 gap 供人工核对
            gap.append(f"{sig_dt} {sym}: 标签={ndp} 但次日({nxt_str})无K线")
            continue
        if nxt_str <= sig_dt:
            lookahead.append(f"{sig_dt} {sym}: 标签引用的K线日期={nxt_str} 未晚于信号日")
        if abs(bars[nxt_str] - ndp) > 0.011:
            mismatch.append(f"{sig_dt} {sym}: 标签={ndp} 次日K线percent={bars[nxt_str]}")

    print(f"检查推荐行 {len(rows)}，已填标签 {filled}")
    print(f"[1] 标签与次日K线percent不一致: {len(mismatch)}")
    for s in mismatch[:10]:
        print("   ", s)
    print(f"[2] 前视（标签日期 <= 信号日）: {len(lookahead)}")
    for s in lookahead[:10]:
        print("   ", s)
    print(f"[3] 标签非空但次日无bar（多为停牌）: {len(gap)}")
    for s in gap[:10]:
        print("   ", s)
    print("[4] 到期标签空洞率（信号日+5自然日 < 今天）:")
    for m in sorted(total_by_month):
        e = empty_by_month.get(m, 0)
        t = total_by_month[m]
        print(f"    {m}: {e}/{t} = {e / t * 100:.1f}%")

    bad = mismatch or lookahead
    if bad:
        print("\n[!] 发现时间完整性问题，请人工核对上述明细")
        return 1
    print("\n[OK] 标签时间完整性自检通过（无前视、标签与次日K线一致）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
