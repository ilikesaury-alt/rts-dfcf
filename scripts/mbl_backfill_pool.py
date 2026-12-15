"""为主板票回填日线（THS 通道，离线旁路）。

为什么要这个脚本：洗盘池（唯一候选源）从本地 `daily_kline` 全主板筛 T-2/T-1
洗盘企稳票，需要全主板约 3193 只的日线 ⇒ **先离线把日线补进来**，盘中零网络。

截止日与幂等（2026-12-15 修）：写入/去重一律以「已收盘最新交易日」
`latest_closed_trading_day()` 为准 —— 收盘后运行直接写入当日 bar（次日盘前
洗盘池即拿到 T-1），盘前/盘中运行截止到上一交易日；`latest >= cutoff` 的票
跳过，不再每天全量重拉 3193 只。

用法：
    python scripts/mbl_backfill_pool.py --all              # 全主板（洗盘池需要；主循环盘后自动跑）
    python scripts/mbl_backfill_pool.py                    # 近 5 日首板池（研究/兜底用，非生产候选）
    python scripts/mbl_backfill_pool.py --all --workers 12 # 调并发
    python scripts/mbl_backfill_pool.py --all --dry-run    # 只统计，不调 API 不写库

只补 `MBL_KLINE_DAYS + 10` 根（约 40 个交易日）；不清洗/不重算 outcomes
（本层是观察层，不产生标签）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from scanner.config import DB_PATH, MBL_KLINE_DAYS  # noqa: E402
from scanner.mbl_universe import build_universe  # noqa: E402
from scanner.ths_api import _call, fetch_kline_bars  # noqa: E402
from scanner.trading_session import latest_closed_trading_day  # noqa: E402

_MAIN_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")


def _all_mainboard_symbols() -> list[str] | None:
    """THS 全 A 代码表 → 主板带前缀 symbol；失败返回 None。"""
    body = _call("/api/meta/tickers/list", {"asset_type": "a-share", "limit": 10000, "offset": 0})
    items = ((body or {}).get("data") or {}).get("item") or []
    if not items:
        return None
    out: list[str] = []
    for it in items:
        code = str(it.get("ticker") or "").strip()
        if len(code) != 6 or not code.isdigit() or not code.startswith(_MAIN_PREFIXES):
            continue
        prefix = "SH" if code[0] == "6" else "SZ"
        out.append(prefix + code)
    return sorted(set(out))


def _existing_latest(conn: sqlite3.Connection, symbol: str) -> str:
    row = conn.execute("SELECT MAX(date) FROM daily_kline WHERE symbol = ?", (symbol,)).fetchone()
    return str(row[0] or "") if row else ""


def main() -> int:
    ap = argparse.ArgumentParser(description="主板候选票日线回填（THS）")
    ap.add_argument("--days", type=int, default=5, help="涨停池回看交易日数（默认 5，仅非 --all 时）")
    ap.add_argument("--all", action="store_true", help="回填全主板（洗盘池需要，默认关）")
    ap.add_argument("--workers", type=int, default=8, help="并发拉取线程数（默认 8）")
    ap.add_argument("--throttle", type=float, default=0.0, help="每票启动前间隔秒数（默认 0）")
    ap.add_argument("--dry-run", action="store_true", help="只统计缺口，不调 API 不写库")
    args = ap.parse_args()

    if args.all:
        syms = _all_mainboard_symbols()
        if syms is None:
            print("[mbl-backfill] 全 A 代码表取数失败（THS Key 未配置或接口异常），退出")
            return 1
        print(f"[mbl-backfill] 全主板 {len(syms)} 只")
    else:
        pool = build_universe(days=args.days)
        if pool is None:
            print("[mbl-backfill] 涨停池取数失败（THS Key 未配置或接口异常），退出")
            return 1
        syms = sorted(pool)

    cutoff = latest_closed_trading_day().isoformat()
    lookback = MBL_KLINE_DAYS + 10
    conn = sqlite3.connect(DB_PATH)
    written = fetched = failures = 0
    try:
        todo = []
        for sym in syms:
            latest = _existing_latest(conn, sym)
            if latest and latest >= cutoff:
                continue  # 已到已收盘最新交易日
            todo.append(sym)
        print(f"[mbl-backfill] 待回填 {len(todo)} 只（每只 {lookback} 根，截止 {cutoff}）")
        if args.dry_run or not todo:
            print("[mbl-backfill] dry-run 或无缺口，退出")
            return 0

        from scanner.db.dal import save_kline_to_db

        def _fetch(sym: str) -> tuple[str, list | None, str]:
            if args.throttle:
                time.sleep(args.throttle)
            try:
                return sym, fetch_kline_bars(sym, days=lookback), ""
            except Exception as e:  # noqa: BLE001 - 旁路脚本单票失败不中断
                return sym, None, f"{type(e).__name__}: {str(e)[:80]}"

        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(_fetch, sym): sym for sym in todo}
            for fut in as_completed(futures):
                sym, bars, err = fut.result()
                done += 1
                if err or not bars:
                    failures += 1
                    if done <= 5 or done % 500 == 0:
                        print(f"  [{done}/{len(todo)}] {sym}: {err or 'THS 返回空'}")
                    continue
                fetched += 1
                rows = [b for b in bars if str(b.get("date") or "") and str(b.get("date") or "") <= cutoff]
                if rows:
                    save_kline_to_db(conn, sym, rows)  # type: ignore[arg-type]
                    written += len(rows)
                if done % 200 == 0:
                    conn.commit()
                    print(f"  [{done}/{len(todo)}] 已写入 {written} 根")
        conn.commit()
        latest_after = conn.execute(
            "SELECT MAX(date) FROM daily_kline WHERE substr(symbol,3,3) IN ('000','001','002','003','600','601','603','605')"
        ).fetchone()[0]
        print(
            f"[mbl-backfill] 请求 {fetched} 只 / 写入 {written} 根 / 失败 {failures} 只"
            f" / 截止 {cutoff} / 库内主板最新 {latest_after or '—'}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
