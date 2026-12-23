"""为主板票回填日线（THS 通道，离线旁路）。

为什么要这个脚本：洗盘池（唯一候选源）从本地 `daily_kline` 全主板筛 T-2/T-1
洗盘企稳票，需要全主板约 3193 只的日线 ⇒ **先离线把日线补进来**，盘中零网络。

截止日与幂等（2026-12-15 修）：写入/去重一律以「已收盘最新交易日」
`latest_closed_trading_day()` 为准 —— 收盘后运行直接写入当日 bar（次日盘前
洗盘池即拿到 T-1），盘前/盘中运行截止到上一交易日；`latest >= cutoff` 的票
跳过，不再每天全量重拉 3193 只。

当日 bar 走批量报价（2026-12-21 修）：只差上一交易日的票用东财 ulist 一次取全
（500 码/批，约 7 批），逐票 THS 40 根只留给连上一交易日都没有的少数票。
原实现每天对 3193 只各发一次 THS 请求，实测 650~1075s，盘前跑还抢主循环写库。

用法：
    python scripts/mbl_backfill_pool.py --all              # 全主板（洗盘池需要；主循环盘后自动跑）
    python scripts/mbl_backfill_pool.py                    # 近 5 日首板池（研究/兜底用，非生产候选）
    python scripts/mbl_backfill_pool.py --all --workers 12 # 调并发
    python scripts/mbl_backfill_pool.py --all --dry-run    # 只统计，不调 API 不写库

逐票通道只补 `MBL_KLINE_DAYS + 10` 根（约 40 个交易日）；批量报价通道只补
当日 1 根。不清洗/不重算 outcomes（本层是观察层，不产生标签）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from scanner.config import AFTERNOON_END, DB_PATH, MBL_KLINE_DAYS, now_beijing  # noqa: E402
from scanner.market_extra import fetch_daily_bars  # noqa: E402
from scanner.mbl_rules import MAINBOARD_PREFIXES  # noqa: E402
from scanner.mbl_universe import build_universe, recent_trade_days  # noqa: E402
from scanner.ths_api import _call, fetch_kline_bars  # noqa: E402
from scanner.trading_session import is_trading_time, latest_closed_trading_day  # noqa: E402


def _all_mainboard_symbols() -> list[str] | None:
    """THS 全 A 代码表 → 主板带前缀 symbol；失败返回 None。"""
    body = _call("/api/meta/tickers/list", {"asset_type": "a-share", "limit": 10000, "offset": 0})
    items = ((body or {}).get("data") or {}).get("item") or []
    if not items:
        return None
    out: list[str] = []
    for it in items:
        code = str(it.get("ticker") or "").strip()
        if len(code) != 6 or not code.isdigit() or not code.startswith(MAINBOARD_PREFIXES):
            continue
        prefix = "SH" if code[0] == "6" else "SZ"
        out.append(prefix + code)
    return sorted(set(out))


def _existing_latest(conn: sqlite3.Connection, symbol: str) -> str:
    row = conn.execute("SELECT MAX(date) FROM daily_kline WHERE symbol = ?", (symbol,)).fetchone()
    return str(row[0] or "") if row else ""


def _previous_trading_day(cutoff: str) -> str:
    """`cutoff` 之前最近一个交易日；取不到返回空串（退回逐票通道）。"""
    days = recent_trade_days(1, end=date.fromisoformat(cutoff) - timedelta(days=1))
    return days[0] if days else ""


def _split_todo(todo: list[str], latest_by_sym: dict[str, str], prev: str) -> tuple[list[str], list[str]]:
    """只差上一交易日的票走批量报价；更早/无历史的票走逐票 THS。"""
    quote_syms = [s for s in todo if prev and latest_by_sym.get(s) == prev]
    quote_set = set(quote_syms)
    return quote_syms, [s for s in todo if s not in quote_set]


def main() -> int:
    ap = argparse.ArgumentParser(description="主板候选票日线回填（THS）")
    ap.add_argument("--days", type=int, default=5, help="涨停池回看交易日数（默认 5，仅非 --all 时）")
    ap.add_argument("--all", action="store_true", help="回填全主板（洗盘池需要，默认关）")
    ap.add_argument("--workers", type=int, default=8, help="并发拉取线程数（默认 8）")
    ap.add_argument("--throttle", type=float, default=0.0, help="每票启动前间隔秒数（默认 0）")
    ap.add_argument("--no-quote", action="store_true", help="强制逐票 THS（东财限频时的逃生口）")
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
    # 批量报价只在收盘后可用：盘中/盘前拿到的是未收盘快照，写成当日 bar 会定稿半成品。
    quote_ok = not args.no_quote and not is_trading_time() and now_beijing().time() >= AFTERNOON_END
    prev = _previous_trading_day(cutoff) if quote_ok else ""
    conn = sqlite3.connect(DB_PATH)
    written = fetched = failures = quoted = 0
    try:
        todo = []
        latest_by_sym: dict[str, str] = {}
        for sym in syms:
            latest = _existing_latest(conn, sym)
            latest_by_sym[sym] = latest
            if latest and latest >= cutoff:
                continue  # 已到已收盘最新交易日
            todo.append(sym)
        quote_syms, full_syms = _split_todo(todo, latest_by_sym, prev)
        print(
            f"[mbl-backfill] 待回填 {len(todo)} 只（批量报价 {len(quote_syms)} / 逐票 {len(full_syms)}，截止 {cutoff}）"
        )
        if args.dry_run or not todo:
            print("[mbl-backfill] dry-run 或无缺口，退出")
            return 0

        from scanner.db.dal import save_kline_to_db

        if quote_syms:
            bars = fetch_daily_bars(quote_syms, cutoff)
            for sym, bar in bars.items():
                save_kline_to_db(conn, sym, [bar])
                written += 1
            quoted = len(bars)
            print(f"[mbl-backfill] 批量报价写入 {quoted}/{len(quote_syms)} 只")

        def _fetch(sym: str) -> tuple[str, list | None, str]:
            if args.throttle:
                time.sleep(args.throttle)
            try:
                return sym, fetch_kline_bars(sym, days=lookback), ""
            except Exception as e:  # noqa: BLE001 - 旁路脚本单票失败不中断
                return sym, None, f"{type(e).__name__}: {str(e)[:80]}"

        done = 0
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(_fetch, sym): sym for sym in full_syms}
            for fut in as_completed(futures):
                sym, bars, err = fut.result()
                done += 1
                if err or not bars:
                    failures += 1
                    if done <= 5 or done % 500 == 0:
                        print(f"  [{done}/{len(full_syms)}] {sym}: {err or 'THS 返回空'}")
                    continue
                fetched += 1
                rows = [b for b in bars if str(b.get("date") or "") and str(b.get("date") or "") <= cutoff]
                if rows:
                    save_kline_to_db(conn, sym, rows)  # type: ignore[arg-type]
                    written += len(rows)
                if done % 200 == 0:
                    conn.commit()
                    print(f"  [{done}/{len(full_syms)}] 已写入 {written} 根")
        conn.commit()
        latest_after = conn.execute(
            "SELECT MAX(date) FROM daily_kline WHERE substr(symbol,3,3) IN ('000','001','002','003','600','601','603','605')"
        ).fetchone()[0]
        print(
            f"[mbl-backfill] 批量报价 {quoted} 只 / 逐票 {fetched} 只 / 写入 {written} 根"
            f" / 失败 {failures} 只 / 截止 {cutoff} / 库内主板最新 {latest_after or '—'}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
