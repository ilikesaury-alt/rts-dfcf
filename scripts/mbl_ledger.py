"""研究脚本（非生产）：主板连扳启动点的**每日命中持续对账账本**。

为什么需要它：`docs/research/mbl-launch-startup-2026-12.md` 的所有数字
（B/C 收窄后样本外 2.00x）定格在 2026-12-03 的一次性离线样本，且实证是
「首板日收盘 → 次日晋级」的收盘口径，而生产是盘中实时跑 —— **盘中口径未验证**。
本脚本把每天的真实命中追加到账本，按同一口径持续对账 2.00x 是否维持。

三个子命令（都不进主循环、不写主库、不进飞书、不出买卖结论）：
  record : 收盘后用生产同款链路取当日命中，追加到账本（(date,symbol) 首写冻结）
  settle : T+1 后用 daily_kline 回填次日 percent → 晋级与否（缺 bar 留空、不猜）
  report : 按实证口径算基准/命中晋级率/提升/逐月，**只陈述数字、不给建议**

口径（与实证一致，改前必读）：
- 涨停 = 主板票 percent >= 9.8（MBL_FORM_ZT_PCT）；
- 「晋级」= 信号日 T0 的次日交易日继续涨停（pct >= 9.8）；
- 账本只存命中票，基准晋级率从 daily_kline 全主板当日涨停票现算；
- 次日 bar 必须严格晚于信号日（_next_bar_is_next_session 同款防前视），
  缺 bar / 未收盘一律留空，绝不把「没取到」读成「没晋级」。

⚠ 纪律：与 `scripts/offboard_nextday.py` 同源 —— 报告里没有「好/坏」「该收紧/
该放宽」「建议阈值」任何字样。一旦给出建议，它就成了第二结论源。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.api import fetch_biaosheng, fetch_kline, make_session  # noqa: E402
from scanner.config import (  # noqa: E402
    MBL_FORM_ZT_PCT,
    MBL_KLINE_DAYS,
    MBL_STAGE_PENDING,
    MBL_STAGE_STARTED,
    MBL_STARTED_MIN_PCT,
    now_beijing,
)
from scanner.db.queries import get_market_extra_snapshot  # noqa: E402
from scanner.mainboard_launch_watch import (  # noqa: E402
    _is_mainboard,
    classify_form,
    detect_start,
)

DATA = Path(__file__).resolve().parent / "data"
LEDGER = DATA / "mbl_ledger.jsonl"
DB = ROOT / "scanner.db"

#: 一个信号日后最多看这么多个自然日找下一根 bar（与 offboard 的 12 天上限同款）。
_NEXT_BAR_MAX_CALENDAR_DAYS = 12


# ── 账本 I/O ────────────────────────────────────────────────────────────────


def _load() -> list[dict[str, Any]]:
    if not LEDGER.exists():
        return []
    out = []
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _save(rows: list[dict[str, Any]]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".jsonl.tmp")
    tmp.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    tmp.replace(LEDGER)


# ── record：取当日命中 ──────────────────────────────────────────────────────


def cmd_record() -> None:
    now = now_beijing()
    today = now.date().isoformat()
    session = make_session()
    items = fetch_biaosheng(session, 100)
    candidates = [
        b for b in items
        if _is_mainboard(str(b.get("symbol") or ""), str(b.get("name") or ""))
    ]
    conn = sqlite3.connect(DB)
    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    conn.close()

    rows = _load()
    seen = {(r["date"], r["symbol"]) for r in rows}
    added = 0
    for b in candidates:
        symbol = str(b.get("symbol") or "")
        quote = dict(quotes.get(symbol) or {})
        quote.setdefault("name", b.get("name"))
        quote.setdefault("current", b.get("current"))
        if quote.get("percent") is None:
            quote["percent"] = b.get("percent")
        try:
            raw = fetch_kline(session, symbol, MBL_KLINE_DAYS + 4) or []
        except Exception as e:  # noqa: BLE001 - 研究脚本，取数失败逐票跳过
            print(f"  {symbol} K线失败 {type(e).__name__}: {e}", file=sys.stderr)
            continue
        bars = [
            {"date": str(x.get("date") or ""), "open": x.get("open"),
             "high": x.get("high"), "low": x.get("low"),
             "close": x.get("close"), "percent": x.get("percent"),
             "volume": x.get("volume")}
            for x in raw if str(x.get("date") or "") < today
        ]
        bars.sort(key=lambda x: str(x["date"]))
        if len(bars) < 4:
            continue
        form, _form_note = classify_form(bars)
        ev = detect_start(bars, quote)
        if not ev:
            continue
        key = (today, symbol)
        if key in seen:
            continue
        pct = quote.get("percent")
        stage = (MBL_STAGE_STARTED if pct is not None and pct >= MBL_STARTED_MIN_PCT
                 else MBL_STAGE_PENDING)
        rows.append({
            "date": today,
            "symbol": symbol,
            "name": str(b.get("name") or symbol),
            "form": form,
            "stage": stage,
            "kind": ev.get("kind"),
            "next_date": None,
            "next_pct": None,
            "promoted": None,
        })
        seen.add(key)
        added += 1
    _save(rows)
    print(f"{today}：主板榜票 {len(candidates)} 只，新增命中 {added} 只，账本共 {len(rows)} 行")


# ── settle：回填次日晋级 ────────────────────────────────────────────────────


def _next_bar(conn: sqlite3.Connection, symbol: str, signal_date: str) -> tuple[str, float] | None:
    """严格晚于信号日的第一根已收盘 bar；缺/跨假超上限一律 None（不猜）。"""
    from datetime import date, timedelta

    limit = (date.fromisoformat(signal_date) +
             timedelta(days=_NEXT_BAR_MAX_CALENDAR_DAYS)).isoformat()
    cur = conn.execute(
        "SELECT date, percent FROM daily_kline "
        "WHERE symbol=? AND date>? AND date<=? AND percent IS NOT NULL "
        "ORDER BY date ASC LIMIT 1",
        (symbol, signal_date, limit),
    )
    r = cur.fetchone()
    return (str(r[0]), float(r[1])) if r else None


def cmd_settle() -> None:
    rows = _load()
    conn = sqlite3.connect(DB)
    filled = 0
    for r in rows:
        if r.get("promoted") is not None:
            continue  # 首写冻结，不覆盖
        nxt = _next_bar(conn, str(r["symbol"]), str(r["date"]))
        if not nxt:
            continue  # 缺 bar = 不可判定，留空（fail-open）
        next_date, next_pct = nxt
        r["next_date"] = next_date
        r["next_pct"] = next_pct
        r["promoted"] = next_pct >= MBL_FORM_ZT_PCT
        filled += 1
    conn.close()
    _save(rows)
    pending = sum(1 for r in rows if r.get("promoted") is None)
    print(f"回填 {filled} 行，待次日 bar {pending} 行，账本共 {len(rows)} 行")


# ── report：只陈述数字 ──────────────────────────────────────────────────────


def _base_rate(conn: sqlite3.Connection, date: str, next_date: str) -> float | None:
    """当日全主板涨停票里，次日继续涨停的占比（与实证同口径的基准）。"""
    zt = {str(r[0]) for r in conn.execute(
        "SELECT symbol FROM daily_kline WHERE date=? AND percent>=?",
        (date, MBL_FORM_ZT_PCT),
    ).fetchall()}
    if not zt:
        return None
    promoted = 0
    for s in zt:
        r = conn.execute(
            "SELECT percent FROM daily_kline WHERE symbol=? AND date=? AND percent IS NOT NULL",
            (s, next_date),
        ).fetchone()
        if r and float(r[0]) >= MBL_FORM_ZT_PCT:
            promoted += 1
    return promoted / len(zt)


def cmd_report(json_out: bool) -> None:
    rows = _load()
    settled = [r for r in rows if r.get("promoted") is not None]
    conn = sqlite3.connect(DB)

    if json_out:
        print(json.dumps({
            "total": len(rows), "settled": len(settled),
            "hits": sum(1 for r in settled if r["promoted"]),
        }, ensure_ascii=False))
        conn.close()
        return

    print(f"账本 {len(rows)} 行，已回填 {len(settled)} 行")
    if not settled:
        print("（无可对账样本）")
        conn.close()
        return

    hits = sum(1 for r in settled if r["promoted"])
    rate = hits / len(settled)
    # 基准：按每个信号日的全主板涨停票次日晋级率加权（样本数加权）
    base_num: float = 0.0
    base_den: float = 0.0
    for d in sorted({str(r["date"]) for r in settled}):
        nxt = next((str(r["next_date"]) for r in settled if r["date"] == d
                    and r.get("next_date")), None)
        if not nxt:
            continue
        br = _base_rate(conn, d, nxt)
        n = sum(1 for r in settled if r["date"] == d)
        if br is not None:
            base_num += br * n
            base_den += n
    base = base_num / base_den if base_den else None
    print(f"命中晋级率 {rate*100:.1f}%（{hits}/{len(settled)}）")
    if base:
        print(f"同期基准晋级率 {base*100:.1f}%，提升 {rate/base:.2f}x")
    print("（实证参照：收窄 B/C 后样本外 2.00x；命中样本约 61% 次日不晋级）")

    print("\n逐月：")
    for m in sorted({str(r["date"])[:7] for r in settled}):
        sub = [r for r in settled if str(r["date"])[:7] == m]
        p = sum(1 for r in sub if r["promoted"])
        print(f"  {m}: 命中 {len(sub):>3}  晋级 {p:>3}  晋级率 {p/len(sub)*100:>5.1f}%")

    print("\n按形态：")
    for form in sorted({str(r["form"]) for r in settled}):
        sub = [r for r in settled if str(r["form"]) == form]
        p = sum(1 for r in sub if r["promoted"])
        print(f"  {form:<12} 命中 {len(sub):>3}  晋级 {p:>3}  晋级率 {p/len(sub)*100:>5.1f}%")
    conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="主板连扳启动点每日命中持续对账（独立旁路，不出结论）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("record", help="收盘后取当日命中，追加到账本")
    sub.add_parser("settle", help="T+1 后用 daily_kline 回填次日晋级")
    rp = sub.add_parser("report", help="按实证口径对账（只陈述数字）")
    rp.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()
    if args.cmd == "record":
        cmd_record()
    elif args.cmd == "settle":
        cmd_settle()
    else:
        cmd_report(args.json)


if __name__ == "__main__":
    main()
