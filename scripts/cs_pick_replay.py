"""横截面「今日优选」离线回放（只读，不进主链路）。

用户 2026-12-04 重定义：「横切面异动每轮数据刷新，它有脉冲特点，我担心买入后回落，
所以很多时候就犹豫不决。今日优选：每轮扫描今日进入横切面的所有数据，
找出其中最值得**此时**买入的票。」

⇒ 本脚本评估的是「**此刻买入 → 当日收盘**」的日内收益与回落率，**不是**次日 hit。

口径：
  · 特征只读 `v_cs_intraday` —— 物理上没有 `next_day_pct`，不可能前视；
  · 收益 = 收盘价 / 该轮 price − 1；收盘价优先 `daily_kline.close`，
    缺则退回该票当日最后一行 price（会低估跌幅 ⇒ 结果偏乐观，已在输出中标注缺失数）；
  · 在榜轮数（persist）优先读 m032 落库的进程内计数（与实盘同源），NULL 老行
    回退逐轮数落库行数（历史回放数字仍对应老口径，不追溯改写证据）。

用法：
  python scripts/cs_pick_replay.py                     # 全量回放（逐日 + 合计）
  python scripts/cs_pick_replay.py --date 2026-12-03   # 只看某天逐轮建议
  python scripts/cs_pick_replay.py --min-seen 45 --max-pct 6   # 换阈值试算
"""

from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import (  # noqa: E402
    CS_ACT_WINDOW_DAYS,
    CS_PICK_ACT_MAX,
    CS_PICK_ACT_MIN,
    CS_PICK_MAX_N,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_MAIN_NET,
    CS_PICK_MIN_SEEN,
    CS_PICK_STICKY_ROUNDS,
)
from scanner.crosssection_store import stored_persist  # noqa: E402
from scanner.db.schema import get_conn  # noqa: E402

INTRADAY_COLS = (
    "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
    "amount_surge, vol_ratio, pct_rank, main_net, persist"
)
# 预热轮数：与实盘 `CS_WARMUP_ROUNDS` 对齐（前 8 轮不算，避免开盘竞价噪音）。
WARMUP = 8


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _hhmm(seq: int) -> str:
    return f"{seq // 10000:02d}:{seq // 100 % 100:02d}"


def load_close(conn: sqlite3.Connection) -> dict[tuple[str, str], float]:
    """(date, symbol) → 当日收盘价；仅用于**评估**。"""
    rows = conn.execute("SELECT symbol, date, close FROM daily_kline WHERE close IS NOT NULL").fetchall()
    return {(str(r[1]), str(r[0])): float(r[2]) for r in rows}


def load_act_days(conn: sqlite3.Connection, window_days: int = CS_ACT_WINDOW_DAYS) -> dict[tuple[str, str], int | None]:
    """(date, symbol) → 该日**之前**最近 `window_days` 个交易日内，该票在 p95+ 出现的天数。

    与实盘同口径（`crosssection_store._hydrate_act_history`）：窗口 = 信号日之前的
    `window_days` 个「**本层有信号的交易日**」（日期取自落库表，不是全市场日历），
    **不含信号日当天**。

    ⚠ 窗口**不满**（该日之前不足 window_days 个有信号的交易日）⇒ 值给 None =
    **判据不适用**（与实盘 fail-open 放行同纪律），**不是** 0 天。
    ⚠ 这里是**离线复算**而不是读落库的 `act_days_10` 列：后者是「信号当时看到的
    窗口值」，跨日窗口会滚动，历史行（m030 之前）还是 NULL ⇒ 复算才能覆盖全历史。
    两者对同一 (date,symbol) 应当一致（±1 天边界差）。
    """
    rows = conn.execute("SELECT DISTINCT date, symbol FROM v_cs_intraday").fetchall()
    dates = sorted({str(r[0]) for r in rows})
    idx = {d: i for i, d in enumerate(dates)}
    sym_dates: dict[str, set[str]] = defaultdict(set)
    for d, sym in rows:
        sym_dates[str(sym)].add(str(d))
    out: dict[tuple[str, str], int | None] = {}
    for d, sym in rows:
        i = idx[str(d)]
        if i < window_days:
            out[(str(d), str(sym))] = None  # 跨日历史不足 ⇒ 判据不适用
            continue
        window = set(dates[i - window_days : i])
        out[(str(d), str(sym))] = len(sym_dates[str(sym)] & window)
    return out


def build_rounds(
    conn: sqlite3.Connection, date: str | None = None, sticky_rounds: int = CS_PICK_STICKY_ROUNDS
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """→ [(date, round_seq, [候选...])]，每个候选带 `persist` 与 `ret`（日内剩余收益）。

    ⚠ **粘性窗口**（2026-12-08 方案 A）：候选 = 当轮 p95+ ∪ 最近 `sticky_rounds` 轮内
    曾进 p95+ 的票（后者用它**最后一次在榜时**的快照 + `act`-式标记）。
    `sticky_rounds=0` ⇒ 退回当轮口径（对照用）。
    """
    sql = f"SELECT {INTRADAY_COLS} FROM v_cs_intraday"  # noqa: S608 - 固定白名单列
    params: list[Any] = []
    if date:
        sql += " WHERE date=?"
        params.append(date)
    sql += " ORDER BY date, round_seq, symbol"
    cols = [c.strip() for c in INTRADAY_COLS.split(",")]
    rows = [dict(zip(cols, r, strict=True)) for r in conn.execute(sql, params).fetchall()]

    byday: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if _num(r.get("price")) and _num(r.get("percent")) is not None:
            byday[str(r["date"])].append(r)
    close = load_close(conn)
    act_days = load_act_days(conn)

    out: list[tuple[str, int, list[dict[str, Any]]]] = []
    for day, rs in byday.items():
        rounds: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in rs:
            rounds[int(r["round_seq"])].append(r)
        seqs = sorted(rounds)
        if len(seqs) < WARMUP + 2:
            continue
        last_px: dict[str, float] = {}
        for s in seqs:
            for r in rounds[s]:
                last_px[str(r["symbol"])] = float(r["price"])
        persist: dict[str, int] = defaultdict(int)
        # 粘性：票 → 最后一次在榜时的行 + 当时的轮序号
        sticky: dict[str, tuple[dict[str, Any], int]] = {}
        for i, s in enumerate(seqs):
            for r in rounds[s]:
                sym = str(r["symbol"])
                persist[sym] = stored_persist(r, persist[sym] + 1)
                sticky[sym] = (r, i + 1)
            if i < WARMUP:
                continue
            cand = []
            cur_syms = {str(r["symbol"]) for r in rounds[s]}
            universe = set(cur_syms)
            if sticky_rounds > 0:
                for j in range(max(0, i - sticky_rounds), i):
                    universe |= {str(r["symbol"]) for r in rounds[seqs[j]]}
            for sym in universe:
                r, seen_at = sticky.get(sym, (None, 0))
                if r is None:
                    continue
                stale = 0 if sym in cur_syms else (i + 1 - seen_at)
                px = float(r["price"])
                cp = close.get((day, sym)) or last_px.get(sym)
                if not cp:
                    continue
                cand.append(
                    {
                        "symbol": sym,
                        "name": r.get("name") or sym,
                        "price": px,
                        "percent": float(r["percent"]),
                        "persist": persist[sym],
                        "speed_1": _num(r.get("speed_1")),
                        "vol_ratio": _num(r.get("vol_ratio")),
                        "main_net": _num(r.get("main_net")),
                        "round_seq": s,
                        "act_days": act_days.get((day, sym)),
                        "stale_rounds": stale,
                        "ret": (cp / px - 1) * 100,
                    }
                )
            if cand:
                out.append((day, s, cand))
    return out


def pick(
    cand: list[dict[str, Any]],
    min_seen: int,
    max_pct: float,
    n: int,
    min_net: float | None = CS_PICK_MIN_MAIN_NET,
    act_min: int | None = CS_PICK_ACT_MIN,
    act_max: int | None = CS_PICK_ACT_MAX,
) -> list[dict]:
    """生产同款分层（与 `crosssection_daily.select_pick` 同逻辑）。

    `min_net=None` 仅供对照回放关闭资金闸；`act_min/act_max=None` 关闭跨日活跃闸；
    生产默认用单源阈值。

    ⚠ 跨日活跃闸（2026-12-08）：`act_days` 为 None = **判据不适用**（跨日历史不足
    窗口）⇒ 放行（fail-open，与实盘同纪律）；判得了的值按带子过滤
    （生产下界 0 = 不限，实测「没出现过的新面孔」反而最好；上界挡「天天异动」）。
    """
    # 只出稳档（不硬凑），不足时如实少给
    out: list[dict] = []
    used: set[str] = set()
    for tier, lo, hi in (("稳", min_seen, max_pct),):
        if len(out) >= n:
            break
        # 大额流出排除与实盘 is_pick_candidate 同源（缺值 fail-open）。
        pool = [
            c
            for c in cand
            if c["symbol"] not in used
            and (lo is None or c["persist"] >= lo)
            and (hi is None or c["percent"] < hi)
            and (min_net is None or c.get("main_net") is None or c["main_net"] >= min_net)
            and (act_min is None or act_max is None or c.get("act_days") is None or (act_min <= c["act_days"] <= act_max))
        ]
        pool.sort(key=lambda c: (-c["persist"], c["symbol"]))
        for c in pool[: n - len(out)]:
            c = dict(c, tier=tier)
            out.append(c)
            used.add(c["symbol"])
    return out


def _stat(vals: list[float], downs: int) -> str:
    if not vals:
        return "—"
    q = statistics.quantiles(vals, n=10)[0] if len(vals) >= 10 else min(vals)
    return f"{statistics.mean(vals):+7.2f}% {statistics.median(vals):+7.2f}% {downs / len(vals):6.1%} {q:+7.2f}%"


def evaluate(
    conn: sqlite3.Connection,
    min_seen: int,
    max_pct: float,
    n: int,
    *,
    act_min: int | None = CS_PICK_ACT_MIN,
    act_max: int | None = CS_PICK_ACT_MAX,
    verbose: bool = True,
) -> dict[str, Any]:
    """逐日 + 合计统计（日内剩余收益）。返回 dict；`verbose=True` 时同时打印。"""
    rounds = build_rounds(conn)
    if not rounds:
        return {"rounds": 0, "days": [], "n": 0, "mean": None, "down": None, "p10": None}
    days = sorted({d for d, _, _ in rounds})
    per_day: dict[str, list[dict]] = defaultdict(list)
    tier_vals: dict[str, list[float]] = defaultdict(list)
    tier_downs: dict[str, int] = defaultdict(int)
    for day, _seq, cand in rounds:
        for c in pick(cand, min_seen, max_pct, n, act_min=act_min, act_max=act_max):
            per_day[day].append(c)
            tier_vals[c["tier"]].append(c["ret"])
            tier_downs[c["tier"]] += c["ret"] < 0

    allv: list[float] = []
    day_rows = []
    for day in days:
        v = [c["ret"] for c in per_day.get(day, [])]
        if not v:
            continue
        allv += v
        day_rows.append({"date": day, "n": len(v), "ret": v})

    # 随机基线
    rnd = random.Random(20261204)  # noqa: S311 - 蒙特卡洛基线，非加密用途
    hits, downs, q10 = [], [], []
    for _ in range(400):
        picks: list[dict] = []
        for _day, _seq, cand in rounds:
            picks.extend(rnd.sample(cand, min(n, len(cand))))
        v2 = [c["ret"] for c in picks]
        hits.append(statistics.mean(v2))
        downs.append(sum(1 for x in v2 if x < 0) / len(v2))
        q10.append(statistics.quantiles(v2, n=10)[0] if len(v2) >= 10 else min(v2))

    out = {
        "rounds": len(rounds),
        "days": day_rows,
        "n": len(allv),
        "mean": statistics.mean(allv) if allv else None,
        "median": statistics.median(allv) if allv else None,
        "down": (sum(1 for x in allv if x < 0) / len(allv)) if allv else None,
        "p10": (statistics.quantiles(allv, n=10)[0] if len(allv) >= 10 else None),
        "tiers": {
            t: {"n": len(v), "mean": statistics.mean(v), "down": tier_downs[t] / len(v)}
            for t, v in tier_vals.items()
            if v
        },
        "rand_mean": statistics.mean(hits),
        "rand_down": statistics.mean(downs),
        "rand_p10": statistics.mean(q10),
    }
    if out["mean"] is not None:
        out["excess"] = out["mean"] - out["rand_mean"]
        out["p_value"] = sum(1 for h in hits if h >= out["mean"]) / len(hits)

    if verbose:
        act_txt = "不限" if act_min is None or act_max is None else f"活跃{act_min}~{act_max}天"
        print(
            f"优选判据：在榜≥{min_seen}轮 ∧ 涨幅<{max_pct:g}% ∧ {act_txt} · 取前{n}只 · 只出稳档\n"
            f"评估目标：此刻买入 → 当日收盘（剩余收益）  |  {len(rounds)} 轮 / {len(days)} 天\n"
        )
        print(f"  {'日期':12s}{'n':>6}{'剩余均':>9}{'中位':>9}{'回落率':>8}{'10分位':>9}")
        for row in day_rows:
            v = row["ret"]
            print(f"  {row['date']:12s}{row['n']:>6}{_stat(v, sum(1 for x in v if x < 0))}")
        if out["n"]:
            print(f"\n  合计 {out['n']} 只：{_stat(allv, sum(1 for x in allv if x < 0))}")
        print("\n  分层票质：")
        for t, st in out["tiers"].items():
            print(f"    {t}档 n={st['n']:<6}剩余均 {st['mean']:+.2f}%  回落率 {st['down']:.1%}")
        print(
            f"\n  随机{n}只基线：剩余均 {out['rand_mean']:+.2f}%  "
            f"回落率 {out['rand_down']:.1%}  10分位 {out['rand_p10']:+.2f}%"
        )
        if out["mean"] is not None:
            print(
                f"  优选规则  ：剩余均 {out['mean']:+.2f}%  "
                f"回落率 {out['down']:.1%}  "
                f"→ 超额 {out['excess']:+.2f}pp（单边 p={out['p_value']:.1%}）"
            )
        print(
            "\n注：收盘价缺失时退回该票当日最后一行价格 ⇒ 会低估跌幅（结果偏乐观）。\n"
            "    本脚本只给历史统计，不构成操作建议。"
        )
    return out


def print_day(
    conn: sqlite3.Connection,
    day: str,
    min_seen: int,
    max_pct: float,
    n: int,
    act_min: int | None = CS_PICK_ACT_MIN,
    act_max: int | None = CS_PICK_ACT_MAX,
) -> int:
    rounds = build_rounds(conn, date=day)
    if not rounds:
        print(f"{day} 无可评估轮次")
        return 1
    act_txt = "不限" if act_min is None or act_max is None else f"活跃{act_min}~{act_max}天"
    print(f"=== {day} 逐轮建议（在榜≥{min_seen}轮 ∧ 涨幅<{max_pct:g}% ∧ {act_txt} · 前{n}只）===\n")
    seen_seq = -1
    for _day, seq, cand in rounds:
        got = pick(cand, min_seen, max_pct, n, act_min=act_min, act_max=act_max)
        txt = " / ".join(
            f"{c['name']}({c['percent']:+.2f}% 在榜{c['persist']}轮 活跃{c.get('act_days')}天 {c['tier']})" for c in got
        )
        # 只在建议发生变化时打印，避免 200 行噪音
        key = tuple(c["symbol"] for c in got)
        if key == getattr(print_day, "_prev", None):
            continue
        print_day._prev = key  # type: ignore[attr-defined]
        seen_seq = seq
        print(f"  {_hhmm(seq)}  →  {txt or '（本轮无候选）'}")
    print(f"\n  末轮 {_hhmm(seen_seq)}；变化即打印。")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="横截面「今日优选」离线回放（只读）")
    p.add_argument("--date", default=None, help="只看某天 YYYY-MM-DD（逐轮输出）")
    p.add_argument("--min-seen", type=int, default=CS_PICK_MIN_SEEN, help="稳档在榜轮数下限")
    p.add_argument("--max-pct", type=float, default=CS_PICK_MAX_PCT, help="稳档涨幅上限")
    p.add_argument("--top-n", type=int, default=CS_PICK_MAX_N, help="展示只数")
    p.add_argument("--act-min", type=int, default=CS_PICK_ACT_MIN, help="跨日活跃天数下界（-1=不限）")
    p.add_argument("--act-max", type=int, default=CS_PICK_ACT_MAX, help="跨日活跃天数上界（-1=不限）")
    args = p.parse_args(argv)
    act_min = None if args.act_min is not None and args.act_min < 0 else args.act_min
    act_max = None if args.act_max is not None and args.act_max < 0 else args.act_max
    conn = get_conn()
    try:
        if args.date:
            return print_day(conn, args.date, args.min_seen, args.max_pct, args.top_n, act_min, act_max)
        evaluate(conn, args.min_seen, args.max_pct, args.top_n, act_min=act_min, act_max=act_max)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
