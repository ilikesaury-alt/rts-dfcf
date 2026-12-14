"""用 THS 通道回填 K 线缺口（雪球被反爬拦截时的替代路径）。

复用 backfill_kline 的缺口计算/写库逻辑，只把数据源换成 THS；填完同样重算 outcomes。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backfill_kline import (  # noqa: E402
    _expected_date_range,
    _get_existing_kline_dates,
    _get_recommended_symbols,
    _select_rows_to_write,
)
from scanner.backtest import backfill_outcomes, backfill_rejection_outcomes  # noqa: E402
from scanner.config import DB_PATH, now_beijing  # noqa: E402
from scanner.database import save_kline_to_db  # noqa: E402
from scanner.ths_api import fetch_kline_bars  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="THS 回填 K 线缺口并重算 outcomes")
    ap.add_argument("--days", type=int, default=400, help="拉取天数（默认 400）")
    ap.add_argument("--throttle", type=float, default=0.2, help="每票间隔秒数（默认 0.2）")
    ap.add_argument("--dry-run", action="store_true", help="只统计缺口，不调 API 不写库")
    args = ap.parse_args()

    today = now_beijing().date()
    conn = sqlite3.connect(DB_PATH)
    fetched_symbols = fetched_rows = failures = 0
    try:
        sym_dates = _get_recommended_symbols(conn)
        missing_map: dict[str, set[str]] = {}
        for sym, rec_dates in sym_dates.items():
            missing = _expected_date_range(rec_dates, args.days) - _get_existing_kline_dates(conn, sym)
            if missing:
                missing_map[sym] = missing
        total_missing = sum(len(m) for m in missing_map.values())
        print(f"[ths-backfill] 推荐票 {len(sym_dates)} 只 / 缺口票 {len(missing_map)} 只 / 缺口 {total_missing} 个")
        if args.dry_run or not missing_map:
            print("[ths-backfill] dry-run 或无缺口，退出")
            return 0

        for i, (sym, missing) in enumerate(sorted(missing_map.items()), 1):
            try:
                bars = fetch_kline_bars(sym, days=args.days)
                fetched_symbols += 1
                if bars:
                    rows = _select_rows_to_write(bars, missing, today)
                    if rows:
                        save_kline_to_db(conn, sym, rows)
                        conn.commit()
                        fetched_rows += len(rows)
                    print(f"  [{i}/{len(missing_map)}] {sym}: {len(bars)} 根 → 写 {len(rows)} 根")
                else:
                    print(f"  [{i}/{len(missing_map)}] {sym}: THS 返回空")
            except Exception as e:  # noqa: BLE001 - 旁路脚本单票失败不中断
                failures += 1
                print(f"  [{i}/{len(missing_map)}] {sym}: 失败 {type(e).__name__}: {str(e)[:80]}")
            time.sleep(args.throttle)

        print(f"[ths-backfill] 拉取 {fetched_symbols} 只 / 写入 {fetched_rows} 根 / 失败 {failures} 只")
        n1 = backfill_outcomes(conn, dry_run=False, since_days=0)
        n2 = backfill_rejection_outcomes(conn, dry_run=False, since_days=0)
        print(f"[ths-backfill] 重算 recommendations {n1} 行 / scan_rejections {n2} 行")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
