"""横截面「今日候选」多因子离线回放（只读，不进主链路）。

用户 2026-12-02 提出：想从**当天全部异动数据**里提取「今日最值得选择的票」。
本项目现行纪律不产出短名单/结论源，故先做回放对照，不改终端/面板/飞书、不改排序。

🔴 语义隔离（m029）：
  · 特征只读 `v_cs_intraday` —— 物理上没有 `next_day_pct`，不可能前视；
  · 标签只读 `v_cs_labeled` —— 仅在**评估**阶段按 (date,symbol) 关联，不进任何特征；
  · 回放单位 = (date, symbol)，同一天同一票的多轮标签一致（已实测无冲突）。

用法：
  python scripts/cs_daily_candidate_replay.py [--cutoff 150000] [--top 5]
  python scripts/cs_daily_candidate_replay.py --date 2026-12-02 --cutoff 103000 --show-candidates

输出是候选集合与历史命中统计，不是操作建议。
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scanner.config import (  # noqa: E402
    CS_DISPLAY_MAX_PERCENT,
    CS_DISPLAY_MIN_MAIN_NET,
)
from scanner.crosssection_daily import (  # noqa: E402
    features_from_rows,
    is_daily_r6,
    is_r4,
    select_daily,
    select_r4,
)
from scanner.db.schema import get_conn  # noqa: E402

HIT_PCT = 7.0
INTRADAY_COLS = (
    "date, round_seq, symbol, name, percent, speed_1, speed_3, speed_5, "
    "amount_surge, vol_ratio, pct_rank, main_net"
)


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def load_candidates(
    conn: sqlite3.Connection, cutoff: int = 150000, date: str | None = None, start: int = 0
) -> list[dict[str, Any]]:
    """从盘中视图构造 (date,symbol) 级特征；不读标签，不做筛选。"""
    sql = f"SELECT {INTRADAY_COLS} FROM v_cs_intraday WHERE round_seq >= ? AND round_seq <= ?"
    args: list[Any] = [start, cutoff]
    if date:
        sql += " AND date = ?"
        args.append(date)
    sql += " ORDER BY date, round_seq, symbol"
    rows = conn.execute(sql, args).fetchall()

    parsed = [
        {
            "date": str(r[0]),
            "round_seq": int(r[1]),
            "symbol": str(r[2]),
            "name": r[3] or "",
            "percent": _num(r[4]),
            "speed_1": _num(r[5]),
            "speed_3": _num(r[6]),
            "speed_5": _num(r[7]),
            "amount_surge": _num(r[8]),
            "vol_ratio": _num(r[9]),
            "pct_rank": _num(r[10]),
            "main_net": _num(r[11]),
        }
        for r in rows
    ]
    # 特征聚合单源与生产日级组共用（v_cs_intraday → 同一口径）。
    return features_from_rows(parsed)


def load_labels(conn: sqlite3.Connection) -> dict[tuple[str, str], float]:
    """次日标签只用于评估；同一 (date,symbol) 多条行应同值，取任一。"""
    out: dict[tuple[str, str], float] = {}
    for day, symbol, pct in conn.execute("SELECT date, symbol, next_day_pct FROM v_cs_labeled"):
        v = _num(pct)
        if v is not None:
            out.setdefault((str(day), str(symbol)), v)
    return out


def candidate_score(f: dict[str, Any]) -> float:
    """回放用多因子分（非生产阈值）：轮次 / 顶部档 / 资金 / 低位 / 量价一致性。"""
    appearances = f["appearances"] or 0
    max_pct = f["max_pct"] or 0.0
    main_net = f["last_main_net"] or 0.0
    percent = f["last_percent"]
    low_pos = 1.0 if percent is not None and percent <= CS_DISPLAY_MAX_PERCENT else 0.0
    good_flow = 1.0 if main_net > CS_DISPLAY_MIN_MAIN_NET else 0.0
    co_move = 1.0 if f["consistency"] == "全正" and f["volume_price"] == "配合" else 0.0
    return (
        0.30 * min(appearances, 20) / 20.0
        + 0.25 * max_pct
        + 0.20 * good_flow
        + 0.15 * low_pos
        + 0.10 * co_move
    )


def _r1(f: dict[str, Any]) -> bool:
    return bool((f["appearances"] or 0) >= 13 and (f["max_pct"] or 0) >= 0.99)


def _r2(f: dict[str, Any]) -> bool:
    return bool(
        _r1(f)
        and f["last_percent"] is not None
        and f["last_percent"] <= CS_DISPLAY_MAX_PERCENT
        and (f["last_main_net"] or 0) > CS_DISPLAY_MIN_MAIN_NET
    )


def _r3(f: dict[str, Any]) -> bool:
    return bool(
        (f["appearances"] or 0) >= 10
        and (f["reentries"] or 0) >= 2
        and f["last_percent"] is not None
        and f["last_percent"] <= CS_DISPLAY_MAX_PERCENT
        and (f["last_main_net"] or 0) > CS_DISPLAY_MIN_MAIN_NET
    )




RULES = {
    "R1_强档": _r1,
    "R2_强档净化": _r2,
    "R3_回锅": _r3,
    "R4_全正配合": is_r4,
    "R6_早盘甜区": is_daily_r6,
}


def select(day_features: list[dict[str, Any]], rule: str, top: int) -> list[dict[str, Any]]:
    if rule == "R6_早盘甜区Top5":
        return select_daily({f["symbol"]: f for f in day_features}, top)
    if rule == "R4_全正配合":
        # 与生产展示组同排序/同上限（R4 回放必须按实际会展示的候选数评估）。
        return select_r4({f["symbol"]: f for f in day_features}, top)
    if rule == "R5_综合TopN":
        return sorted(
            day_features,
            key=lambda f: (-candidate_score(f), -(f["max_pct"] or 0), -(f["appearances"] or 0), f["symbol"]),
        )[:top]
    return [f for f in day_features if RULES[rule](f)]


def evaluate(conn: sqlite3.Connection, cutoff: int, top: int, start: int = 0) -> dict[str, list[dict[str, Any]]]:
    feats = load_candidates(conn, cutoff, start=start)
    labels = load_labels(conn)
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in feats:
        key = (f["date"], f["symbol"])
        if key in labels:
            by_day[f["date"]].append(f)

    all_rules = list(RULES) + ["R5_综合TopN", "R6_早盘甜区Top5"]
    stats: dict[str, list[dict[str, Any]]] = {rule: [] for rule in all_rules}
    for day, rows in sorted(by_day.items()):
        for rule in all_rules:
            picked = select(rows, rule, top)
            if not picked:
                continue
            hits = sum(1 for f in picked if labels[(day, f["symbol"])] >= HIT_PCT)
            pcts = [labels[(day, f["symbol"])] for f in picked]
            stats[rule].append(
                {"date": day, "n": len(picked), "hit": hits / len(picked), "mean_pct": statistics.mean(pcts)}
            )
    return stats


def _print_stats(stats: dict[str, list[dict[str, Any]]]) -> None:
    print(f"回放口径：特征 v_cs_intraday；标签 v_cs_labeled；命中线 次日≥{HIT_PCT:g}%")
    print(f"{'规则':<14}{'天数':>5}{'日均候选':>10}{'按日hit均值':>13}{'按日hit中位':>13}{'合并hit':>10}{'平均次日':>11}")
    for rule, rows in stats.items():
        if not rows:
            print(f"{rule:<14}{0:>5}{'—':>10}{'—':>13}{'—':>13}{'—':>10}{'—':>11}")
            continue
        n_total = sum(r["n"] for r in rows)
        hit_total = sum(r["hit"] * r["n"] for r in rows)
        print(
            f"{rule:<14}{len(rows):>5}{statistics.mean(r['n'] for r in rows):>10.1f}"
            f"{statistics.mean(r['hit'] for r in rows):>13.2%}"
            f"{statistics.median(r['hit'] for r in rows):>13.2%}"
            f"{hit_total / n_total:>10.2%}"
            f"{statistics.mean(r['mean_pct'] for r in rows):>10.2f}%"
        )


def _print_candidates(conn: sqlite3.Connection, date: str, cutoff: int, top: int, start: int = 0) -> None:
    feats = load_candidates(conn, cutoff, date=date, start=start)
    print(f"\n{date} {start:06d}-{cutoff:06d} 的候选（每规则至多 {top} 条；特征仅盘中，不含次日标签）")
    for rule in list(RULES) + ["R5_综合TopN", "R6_早盘甜区Top5"]:
        picked = select(feats, rule, top)[:top]
        if not picked:
            print(f"  {rule}: 无")
            continue
        def _view(f: dict[str, Any]) -> dict[str, Any]:
            # R4 走生产 display_row（persist/pct_rank/percent/main_net），其余规则走原始特征。
            return {
                **f,
                "appearances": f.get("appearances") or f.get("persist") or 0,
                "max_pct": f.get("max_pct") or f.get("pct_rank") or 0,
                "last_percent": f.get("last_percent") if "last_percent" in f else f.get("percent"),
                "last_main_net": f.get("last_main_net") if "last_main_net" in f else f.get("main_net"),
            }

        items = [
            f"{v['symbol']} {v['name']} 轮{v['appearances']} 重进{v['reentries']} "
            f"分位{(v['max_pct'] or 0):.3f} 涨幅{(v['last_percent'] or 0):+.2f}% "
            f"主力{(v['last_main_net'] or 0) / 1e4:+.0f}万 分{candidate_score(v):.3f}"
            for v in (_view(f) for f in picked)
        ]
        print(f"  {rule}: " + " / ".join(items))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="横截面今日候选的多因子离线回放（只读，不给结论）")
    p.add_argument("--cutoff", default="150000", help="当日特征截止时刻 HHMMSS（默认 150000）")
    p.add_argument("--start", default="000000", help="当日特征起始时刻 HHMMSS（默认 000000；下午窗口用 130000）")
    p.add_argument("--top", type=int, default=5, help="R5_综合TopN 每日候选数（默认 5）")
    p.add_argument("--date", default=None, help="只看某天候选（YYYY-MM-DD），不影响统计表")
    p.add_argument("--show-candidates", action="store_true", help="带 --date 时打印各规则候选")
    p.add_argument("--json", action="store_true", help="以 JSON 输出统计表")
    args = p.parse_args(argv)
    cutoff = int(args.cutoff)
    start = int(args.start)
    if len(args.cutoff) != 6 or not args.cutoff.isdigit():
        p.error("--cutoff 必须是 HHMMSS 六位数字")
    if len(args.start) != 6 or not args.start.isdigit():
        p.error("--start 必须是 HHMMSS 六位数字")

    conn = get_conn()
    try:
        stats = evaluate(conn, cutoff, args.top, start=start)
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            _print_stats(stats)
        if args.date and args.show_candidates:
            _print_candidates(conn, args.date, cutoff, args.top, start=start)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
