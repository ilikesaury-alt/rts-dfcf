"""研究脚本（非生产）：规则失效是**真实**还是**噪声**？—— 二项检验 + 合并检验。

问题：10 月规则 0.59x，但 10 月只有 31 个命中样本、4 个晋级。
需要判断：这是「规则真的在 10 月失效」还是「小样本噪声」。

做法：
  1. 对每个月的命中率做**二项检验**（对比当月基准率）；
  2. 用 **Cochran-Mendelsohn / 合并检验**跨月判断总体方向；
  3. 计算「要多大样本才能得出显著结论」—— 回答该等多少数据。
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"


def binom_sf(k: int, n: int, p: float) -> float:
    """P(X >= k) for Binom(n, p)。"""
    if n == 0:
        return 1.0
    if p <= 0:
        return 1.0 if k == 0 else 0.0
    if p >= 1:
        return 1.0
    total = 0.0
    for i in range(k, n + 1):
        total += math.comb(n, i) * p ** i * (1 - p) ** (n - i)
    return min(total, 1.0)


def rule_r2(r):
    return (isinstance(r.get("prev2_pct"), (int, float))
            and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8)


def rule_r2_rel(r):
    return (rule_r2(r)
            and (r.get("rel_sum3") if r.get("rel_sum3") is not None else -99) >= 0)


def main() -> None:
    rows = json.loads((DATA / "mbl_features_rel.json").read_text(encoding="utf-8"))
    bym = defaultdict(list)
    for r in rows:
        bym[r["t0"][:7]].append(r)

    for rule_name, fn in (("R2 prev2<=-7 & prev>-8", rule_r2),
                          ("R2+rel_sum3>=0", rule_r2_rel)):
        print(f"\n{'='*70}\n=== {rule_name} 的逐月二项检验 ===")
        print(f"{'月份':<9}{'基准率':>8}{'命中':>6}{'晋级':>6}{'命中率':>8}"
              f"{'提升':>8}{'P(≥观测)':>10}{'显著?':>8}")
        tot_hits = tot_hp = tot_base_hp = tot_n = 0
        for m in sorted(bym):
            sub = bym[m]
            np_ = sum(1 for r in sub if r["promoted"])
            base = np_ / len(sub)
            h = [r for r in sub if fn(r)]
            hp = sum(1 for r in h if r["promoted"])
            p = binom_sf(hp, len(h), base) if h else 1.0
            sig = "是" if p < 0.05 else "否"
            print(f"{m:<9}{base*100:>7.1f}%{len(h):>6}{hp:>6}"
                  f"{hp/len(h)*100 if h else 0:>7.1f}%"
                  f"{(hp/len(h)/base if h and base else 0):>7.2f}x{p:>10.4f}{sig:>8}")
            tot_hits += len(h)
            tot_hp += hp
            tot_base_hp += np_
            tot_n += len(sub)

        base_all = tot_base_hp / tot_n
        p = binom_sf(tot_hp, tot_hits, base_all)
        print(f"{'合计':<9}{base_all*100:>7.1f}%{tot_hits:>6}{tot_hp:>6}"
              f"{tot_hp/tot_hits*100:>7.1f}%{tot_hp/tot_hits/base_all:>7.2f}x"
              f"{p:>10.4f}{'是' if p < 0.05 else '否':>8}")

    # ── 样本量需求 ──
    print(f"\n{'='*70}\n=== 样本量需求：要把提升度做到显著，需要多少命中样本？ ===")
    base_all = sum(1 for r in rows if r["promoted"]) / len(rows)
    print(f"总体基准率 {base_all*100:.1f}%\n")
    print(f"{'目标命中率':>10}{'需命中数':>10}{'需正样本数':>12}{'说明':>24}")
    for target in (0.30, 0.35, 0.40, 0.45, 0.50):
        # 二项检验 P(X>=k | n, p=base) < 0.05 ⇒ 求 n
        need = None
        for n in range(20, 2000, 10):
            k = int(target * n)
            if binom_sf(k, n, base_all) < 0.05:
                need = n
                break
        if need:
            print(f"{target*100:>9.0f}%{need:>10}{int(need/base_all):>12}"
                  f"{'（当前 236 个命中）':>24}")

    # ── 逐月命中数的现实检查 ──
    print(f"\n{'='*70}\n=== 各月命中样本量（决定该月的结论可信度）===")
    for m in sorted(bym):
        h = [r for r in bym[m] if rule_r2(r)]
        print(f"  {m}: 命中 {len(h):>4} 只")


if __name__ == "__main__":
    main()
