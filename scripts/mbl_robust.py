"""研究脚本（非生产）：留一法稳健性检验 —— 结论是否被单一月份主导？

做法：逐个剔除某个月份（或某一周），重算规则的整体提升度。
若「剔除任一月份后结论仍成立」⇒ 稳健；否则说明结论由单月驱动。

同时做 bootstrap：重采样样本，统计提升度的 95% 置信区间。
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
random.seed(20261203)


def rule_r2(r):
    return (isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8)


def rule_r2_rel(r):
    return (rule_r2(r)
            and (r.get("rel_sum3") if r.get("rel_sum3") is not None else -99) >= 0)


def lift(sub, fn):
    np_ = sum(1 for r in sub if r["promoted"])
    base = np_ / len(sub) if sub else 0
    h = [r for r in sub if fn(r)]
    if not h or not base:
        return None, len(h), 0
    hp = sum(1 for r in h if r["promoted"])
    return (hp / len(h)) / base, len(h), hp


def main() -> None:
    rows = json.loads((DATA / "mbl_features_rel.json").read_text(encoding="utf-8"))
    months = sorted({r["t0"][:7] for r in rows})

    for name, fn in (("R2 prev2<=-7 & prev>-8", rule_r2),
                     ("R2+rel_sum3>=0", rule_r2_rel)):
        print(f"\n{'='*68}\n=== {name} ===")

        full, nh, hp = lift(rows, fn)
        print(f"全样本：提升 {full:.2f}x（命中 {nh}，晋级 {hp}）")

        print("\n-- 留一法：剔除某月 --")
        for m in months:
            sub = [r for r in rows if r["t0"][:7] != m]
            lift_v, h2, hp2 = lift(sub, fn)
            if lift_v is None:
                print(f"  去掉 {m}: 命中不足")
                continue
            print(f"  去掉 {m}: 提升 {lift_v:.2f}x（命中 {h2}）")

        print("\n-- 留一法：剔除某周 --")
        import datetime
        weeks = sorted({datetime.date.fromisoformat(r["t0"]).isocalendar()[:2]
                        for r in rows})
        wmap = {}
        for w in weeks:
            y, ww = w
            sub = [r for r in rows
                   if datetime.date.fromisoformat(r["t0"]).isocalendar()[:2] == w]
            lift_v, h2, hp2 = lift(sub, fn)
            wmap[w] = (len(sub), h2, hp2)
        allw = sorted(wmap)
        for w in allw:
            sub = [r for r in rows
                   if datetime.date.fromisoformat(r["t0"]).isocalendar()[:2] != w]
            lift_v, h2, hp2 = lift(sub, fn)
            if lift_v is None:
                continue
            n, h3, hp3 = wmap[w]
            print(f"  去掉 {w[0]}-W{w[1]:02d}（该周 n={n} 命中{h3} 晋级{hp3}）: "
                  f"提升 {lift_v:.2f}x")

        print("\n-- bootstrap 95% CI（1000 次重采样）--")
        lifts = []
        for _ in range(1000):
            samp = [random.choice(rows) for _ in range(len(rows))]
            lift_v, _, _ = lift(samp, fn)
            if lift_v is not None:
                lifts.append(lift_v)
        lifts.sort()
        if lifts:
            lo = lifts[int(len(lifts) * 0.025)]
            hi = lifts[int(len(lifts) * 0.975)]
            med = lifts[len(lifts) // 2]
            print(f"  提升度中位 {med:.2f}x，95% CI [{lo:.2f}x, {hi:.2f}x]")

        print("\n-- 只用「去掉 11 月」的样本（最严苛）--")
        sub = [r for r in rows if r["t0"][:7] != "2026-11"]
        lift_v, h2, hp2 = lift(sub, fn)
        print(f"  提升 {lift_v:.2f}x（命中 {h2}，晋级 {hp2}）")


if __name__ == "__main__":
    main()
