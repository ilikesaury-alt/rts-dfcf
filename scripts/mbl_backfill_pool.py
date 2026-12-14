"""为主板涨停池候选票回填日线（THS 通道，离线旁路）。

为什么要这个脚本：`mainboard_launch_watch` 的判据要 T-2/T-1 涨幅 + MA20/10 日高点，
而本地 `daily_kline` 长期只覆盖推荐票（创业板为主，主板 ~50 只）。池化后单轮要核
100+ 只主板票，逐只联网会把 60s 节拍打穿 ⇒ **先离线把日线补进来**，盘中 `_load_bars`
读本地库、零网络。

用法（建议每日收盘后或盘前跑一次）：
    python scripts/mbl_backfill_pool.py                 # 近 5 日首板池 + 近 2 日全部涨停票
    python scripts/mbl_backfill_pool.py --days 10       # 池看更久
    python scripts/mbl_backfill_pool.py --dry-run       # 只统计，不写库

只补 `MBL_KLINE_DAYS + 10` 根（约 40 个交易日），够判据用；不清洗/不重算 outcomes
（本层是观察层，不产生标签）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scanner.config import DB_PATH, MBL_KLINE_DAYS, now_beijing  # noqa: E402
from scanner.mbl_universe import build_universe  # noqa: E402
from scanner.ths_api import fetch_kline_bars  # noqa: E402


def _existing_latest(conn: sqlite3.Connection, symbol: str) -> str:
    row = conn.execute("SELECT MAX(date) FROM daily_kline WHERE symbol = ?", (symbol,)).fetchone()
    return str(row[0] or "") if row else ""


def main() -> int:
    ap = argparse.ArgumentParser(description="主板涨停池候选票日线回填（THS）")
    ap.add_argument("--days", type=int, default=5, help="涨停池回看交易日数（默认 5）")
    ap.add_argument("--throttle", type=float, default=0.2, help="每票间隔秒数（默认 0.2）")
    ap.add_argument("--dry-run", action="store_true", help="只统计缺口，不调 API 不写库")
    args = ap.parse_args()

    pool = build_universe(days=args.days)
    if pool is None:
        print("[mbl-backfill] 涨停池取数失败（THS Key 未配置或接口异常），退出")
        return 1
    today = now_beijing().date().isoformat()
    lookback = MBL_KLINE_DAYS + 10
    conn = sqlite3.connect(DB_PATH)
    written = fetched = failures = 0
    try:
        syms = sorted(pool)
        todo = []
        for sym in syms:
            latest = _existing_latest(conn, sym)
            if latest and latest >= today:
                continue  # 今日已是最新
            todo.append(sym)
        print(f"[mbl-backfill] 池内 {len(syms)} 只 / 需回填 {len(todo)} 只（每只 {lookback} 根，今天 {today}）")
        if args.dry_run or not todo:
            print("[mbl-backfill] dry-run 或无缺口，退出")
            return 0

        from scanner.db.dal import save_kline_to_db

        for i, sym in enumerate(todo, 1):
            try:
                bars = fetch_kline_bars(sym, days=lookback)
                fetched += 1
                if not bars:
                    print(f"  [{i}/{len(todo)}] {sym}: THS 返回空")
                    continue
                rows = [b for b in bars if str(b.get("date") or "") < today]
                if rows:
                    save_kline_to_db(conn, sym, rows)  # type: ignore[arg-type]
                    conn.commit()
                    written += len(rows)
                    print(f"  [{i}/{len(todo)}] {sym}: {len(bars)} 根 → 写 {len(rows)} 根")
                else:
                    print(f"  [{i}/{len(todo)}] {sym}: 全是今日 bar，跳过（不做盘中假标签）")
            except Exception as e:  # noqa: BLE001 - 旁路脚本单票失败不中断
                failures += 1
                print(f"  [{i}/{len(todo)}] {sym}: 失败 {type(e).__name__}: {str(e)[:80]}")
            time.sleep(args.throttle)
        print(f"[mbl-backfill] 请求 {fetched} 只 / 写入 {written} 根 / 失败 {failures} 只")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
