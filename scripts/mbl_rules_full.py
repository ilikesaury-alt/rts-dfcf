"""研究脚本（非生产）：在**全市场完整样本**上定标与样本外验证。

样本 = mbl_features_full.json（605 正 / 2315 对照，8/28-12/03 无缺口，
K 线收盘价自算涨停）。

流程：
  1. 单变量阈值扫描（全样本 + 逐月）；
  2. 按时间切分做样本外验证（阈值只在训练期定）；
  3. 逐月稳定性 + 滚动窗口负提升占比；
  4. 输出最终推荐规则表。
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"


def load():
    rows = json.loads((DATA / "mbl_features_full.json").read_text(encoding="utf-8"))
    rows = [r for r in rows if r.get("prev_pct") is not None]
    return sorted(rows, key=lambda r: r["t0"])


def stat(sub):
    np_ = sum(1 for r in sub if r["promoted"])
    return np_, np_ / max(len(sub), 1)


def scan(rows, fld, op, thresholds):
    base = stat(rows)[1]
    out = []
    for th in thresholds:
        hits = [r for r in rows if isinstance(r.get(fld), (int, float))
                and (r[fld] >= th if op == ">=" else r[fld] <= th)]
        if len(hits) < 15:
            continue
        hp = sum(1 for r in hits if r["promoted"])
        prec = hp / len(hits)
        out.append((prec / base, prec, len(hits), th, hp / max(stat(rows)[0], 1)))
    return out


def main() -> None:
    rows = load()
    pos = [r for r in rows if r["promoted"]]
    base = len(pos) / len(rows)
    print(f"样本 {len(rows)}（正 {len(pos)} / 对照 {len(rows)-len(pos)}）"
          f"  基准晋级率 {base*100:.1f}%\n")

    # ── 1. 单变量扫描 ──
    scans = [
        ("prev_pct", "<=", [-9, -8, -7, -6, -5, -4, -2, 0]),
        ("prev_pct", ">=", [0, 2, 3, 5, 8]),
        ("prev2_pct", "<=", [-3, -4, -5, -6, -7, -8, -9, -10]),
        ("prev2_pct", ">=", [0, 2, 5, 8]),
        ("prev3_pct", ">=", [-2, 0, 2, 3, 5]),
        ("cum3", "<=", [-6, -4, -2, 0]),
        ("dist_high10", "<=", [-4, -6, -8, -10, -14]),
        ("pos10", ">=", [30, 40, 50, 60]),
        ("ma5", "<=", [-1, -2, -3, -5]),
        ("ma10", "<=", [-2, -3, -5, -8]),
        ("ma20", "<=", [-2, -4, -6, -10]),
        ("vol5", ">=", [1.0, 1.2, 1.5, 2.0]),
        ("vol_shrink", "<=", [0.8, 0.9, 1.0]),
        ("upper_shadow", ">=", [2, 3, 5]),
        ("flat_days", ">=", [3, 5, 7]),
    ]
    print("=== 单变量阈值扫描（提升度 = 命中率/基准）===")
    print(f"{'特征':<16}{'方向':<6}{'阈值':>8}{'命中':>7}{'精度':>8}{'提升':>8}{'召回':>8}")
    results = []
    for fld, op, ths in scans:
        for lift, prec, nh, th, rec in scan(rows, fld, op, ths):
            print(f"{fld:<16}{op:<6}{th:>8}{nh:>7}{prec*100:>7.1f}%{lift:>7.2f}x{rec*100:>7.1f}%")
            results.append((lift, fld, op, th, prec, nh, rec))

    # ── 2. 样本外验证：训练期定阈值 → 测试期检验 ──
    n = len(rows)
    split = int(n * 0.6)
    train, test = rows[:split], rows[split:]
    b_tr = stat(train)[1]
    b_te = stat(test)[1]
    print(f"\n=== 样本外验证（训练 {len(train)} {train[0]['t0']}~{train[-1]['t0']} / "
          f"测试 {len(test)} {test[0]['t0']}~{test[-1]['t0']}）===")
    print(f"基准：训练 {b_tr*100:.1f}%  测试 {b_te*100:.1f}%")

    # 用训练期选每个候选特征的最优阈值
    cands = []
    for fld, op, ths in scans:
        best = None
        for th in ths:
            hits = [r for r in train if isinstance(r.get(fld), (int, float))
                    and (r[fld] >= th if op == ">=" else r[fld] <= th)]
            if len(hits) < 15:
                continue
            hp = sum(1 for r in hits if r["promoted"])
            lift = (hp / len(hits)) / b_tr
            if best is None or lift > best[0]:
                best = (lift, th, hp / len(hits))
        if best:
            cands.append((best[0], fld, op, best[1]))
    cands.sort(reverse=True)
    print(f"\n{'训练期最优特征':<18}{'阈值':>8}{'训练提升':>10}{'测试命中':>9}"
          f"{'测试精度':>10}{'测试提升':>10}")
    for lift_tr, fld, op, th in cands[:12]:
        hits = [r for r in test if isinstance(r.get(fld), (int, float))
                and (r[fld] >= th if op == ">=" else r[fld] <= th)]
        hp = sum(1 for r in hits if r["promoted"])
        prec = hp / len(hits) if hits else 0
        print(f"{fld+' '+op:<18}{th:>8}{lift_tr:>9.2f}x{len(hits):>9}"
              f"{prec*100:>9.1f}%{(prec/b_te if b_te else 0):>9.2f}x")

    # ── 3. 候选完整规则（组合 + 单条）的逐月表现 ──
    print("\n=== 候选规则的逐月表现 ===")
    rules = [
        ("R1 prev2<=-7", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7),
        ("R2 prev2<=-7 & prev>-8", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8),
        ("R3 prev2<=-7 & prev>-8 & ma10<=0", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8
            and (r.get("ma10") or 99) <= 0),
        ("R4 prev2<=-6", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -6),
        ("R5 prev2<=-8", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -8),
        ("R6 prev2<=-7 & prev>-8 & zt10<1", lambda r: isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8
            and (r.get("zt10") or 0) < 1),
    ]
    bym = defaultdict(list)
    for r in rows:
        bym[r["t0"][:7]].append(r)
    months = sorted(bym)
    print(f"{'规则':<34}" + "".join(f"{m[-2:]+'月':>12}" for m in months) + f"{'全样本':>14}")
    for name, fn in rules:
        line = f"{name:<34}"
        for m in months:
            sub = bym[m]
            b = stat(sub)[1]
            h = [r for r in sub if fn(r)]
            if len(h) < 5:
                line += f"{'n小':>12}"
                continue
            hp = sum(1 for r in h if r["promoted"])
            line += f"{hp/len(h)*100:>6.1f}%{hp/len(h)/b:>5.2f}x"
        h = [r for r in rows if fn(r)]
        hp = sum(1 for r in h if r["promoted"])
        line += f"{hp/max(len(h),1)*100:>7.1f}%{hp/max(len(h),1)/base:>6.2f}x"
        print(line)

    # ── 4. 滚动窗口稳定性 ──
    print("\n=== 滚动 30 交易日窗口稳定性 ===")
    days = sorted({r["t0"] for r in rows})
    byday = defaultdict(list)
    for r in rows:
        byday[r["t0"]].append(r)
    for name, fn in rules:
        res = []
        for i in range(29, len(days)):
            sub = [r for d in days[i - 29:i + 1] for r in byday[d]]
            if len(sub) < 40:
                continue
            b = stat(sub)[1]
            h = [r for r in sub if fn(r)]
            if len(h) < 5:
                continue
            hp = sum(1 for r in h if r["promoted"])
            res.append((hp / len(h)) / b if b else 0)
        if res:
            neg = sum(1 for l in res if l < 1.0)
            print(f"  {name:<34} 窗口{len(res):>3} 负提升{neg:>3} "
                  f"({neg/len(res)*100:>4.0f}%) 平均提升{sum(res)/len(res):.2f}x")

    (DATA / "mbl_rules_full.json").write_text(
        json.dumps({"rows": rows, "cands": cands}, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
