"""研究脚本（非生产）：最终评估 —— 环境依赖性 + 融合规则选型。

核心发现（本脚本量化）：
  规则 `prev2_pct <= -7` 的效果**高度依赖市场环境**：
    · 「洗盘后反包」环境（W48 类）：正样本 37% 有 T-2 大跌，对照仅 5%
      ⇒ 规则在此环境极有效（1.9x~2.3x）
    · 其他环境：正样本仅 5% 有 T-2 大跌 ⇒ 规则几乎无用（0.87x）
  ⇒ 结论不是「规则有效」而是「**规则是环境指标**」——它识别的是
    「当前市场是否处在洗盘接力生态」，而不是个股的买入信号。

因此生产上应当：
  ① 规则作为**环境闸门 + 个股形态**双条件使用；
  ② 或标注为「仅在特定环境启用」。

本脚本给出：环境判定指标（能否从**当日**数据判断当前环境）、
融合规则候选的最终对照表。
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"


def main() -> None:
    rows = json.loads((DATA / "mbl_features_rel.json").read_text(encoding="utf-8"))
    byday = defaultdict(list)
    for r in rows:
        byday[r["t0"]].append(r)
    days = sorted(byday)

    # ── 环境指标：当日「首板池」中 T-2 大跌的占比 ──
    # 这是**当日就能算**的量（当日涨停池 + 它们的 T-2 涨幅）⇒ 可做环境闸门。
    print("=== 环境指标：当日首板池里 T-2 跌幅≤-7% 的占比（当日可算）===")
    print(f"{'日期':<12}{'首板数':>7}{'T-2大跌占比':>12}{'当日基准':>10}{'环境':>8}")
    env = {}
    for d in days:
        sub = byday[d]
        if len(sub) < 15:
            continue
        n_big = sum(1 for r in sub
                    if isinstance(r.get("prev2_pct"), (int, float))
                    and r["prev2_pct"] <= -7)
        ratio = n_big / len(sub)
        base = sum(1 for r in sub if r["promoted"]) / len(sub)
        env[d] = (ratio, base, len(sub))
        flag = "洗盘生态" if ratio >= 0.15 else ("过渡" if ratio >= 0.08 else "常态")
        if len(env) % 1 == 0 and (d.endswith("-01") or d.endswith("-15")
                                 or d.endswith("-30") or len(env) % 8 == 0):
            print(f"{d:<12}{len(sub):>7}{ratio*100:>11.1f}%{base*100:>9.1f}%{flag:>8}")

    # ── 用环境指标切分，看规则在不同环境下的表现 ──
    print("\n=== 按环境分层的规则表现 ===")
    for th, label in ((0.08, "高洗盘环境 (占比>=8%)"), (0.15, "极高洗盘环境 (>=15%)")):
        hi = [r for d in days if env.get(d, (0,))[0] >= th for r in byday[d]]
        lo = [r for d in days if env.get(d, (0,))[0] < th for r in byday[d]]
        print(f"\n-- {label} --")
        for nm, sub in (("高环境", hi), ("低环境", lo)):
            if not sub:
                continue
            base = sum(1 for r in sub if r["promoted"]) / len(sub)
            h = [r for r in sub if isinstance(r.get("prev2_pct"), (int, float))
                 and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8]
            hp = sum(1 for r in h if r["promoted"])
            print(f"  {nm}: n={len(sub):>5} 基准{base*100:>5.1f}%  规则命中{len(h):>4} "
                  f"精度{hp/max(len(h),1)*100:>5.1f}% "
                  f"({hp/max(len(h),1)/base if base else 0:.2f}x)")

    # ── 最终规则候选对照 ──
    print("\n=== 最终规则候选（全样本 / 各月 / bootstrap CI）===")
    import random
    random.seed(7)

    def r_base(r):
        return (isinstance(r.get("prev2_pct"), (int, float))
                and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8)

    def r_rel(r):
        return (r_base(r)
                and (r.get("rel_sum3") if r.get("rel_sum3") is not None else -99) >= 0)

    def r_env(r):
        """环境闸门 + 个股形态：当日环境达标才启用规则。"""
        d = r["t0"]
        e = env.get(d)
        if not e or e[0] < 0.08:
            return False
        return r_base(r)

    bym = defaultdict(list)
    for r in rows:
        bym[r["t0"][:7]].append(r)
    months = sorted(bym)

    for name, fn in (("R-base prev2<=-7&prev>-8", r_base),
                     ("R-rel +3日跑赢大盘", r_rel),
                     ("R-env 环境闸门+base", r_env)):
        base_all = sum(1 for r in rows if r["promoted"]) / len(rows)
        h = [r for r in rows if fn(r)]
        hp = sum(1 for r in h if r["promoted"])
        print(f"\n{name}: 命中 {len(h)}  精度 {hp/max(len(h),1)*100:.1f}%  "
              f"提升 {hp/max(len(h),1)/base_all:.2f}x")
        print("  逐月：", end="")
        for m in months:
            sub = bym[m]
            b = sum(1 for r in sub if r["promoted"]) / len(sub)
            hh = [r for r in sub if fn(r)]
            if len(hh) < 5:
                print(f" {m[-2:]}月:n小", end="")
                continue
            hp2 = sum(1 for r in hh if r["promoted"])
            print(f" {m[-2:]}月:{hp2/len(hh)*100:.0f}%({hp2/len(hh)/b:.2f}x)", end="")
        print()
        lifts = []
        for _ in range(800):
            samp = [random.choice(rows) for _ in range(len(rows))]
            hh = [r for r in samp if fn(r)]
            if len(hh) < 5:
                continue
            b = sum(1 for r in samp if r["promoted"]) / len(samp)
            hp2 = sum(1 for r in hh if r["promoted"])
            lifts.append((hp2 / len(hh)) / b if b else 0)
        lifts.sort()
        if lifts:
            print(f"  bootstrap 95% CI [{lifts[int(len(lifts)*0.025)]:.2f}x, "
                  f"{lifts[int(len(lifts)*0.975)]:.2f}x]")

    # ── 现有规则在同一批样本上的表现 ──
    print("\n=== 现有规则（常山北明式反包）在全市场样本上的覆盖率 ===")
    forms = json.loads((DATA / "mbl_forms.json").read_text(encoding="utf-8"))
    key = {(r["symbol"], r["t0"]) for r in rows}
    hp = sum(1 for r in forms["pos"] if (r["symbol"], r["t0"]) in key and r["legacy_hit"])
    hn = sum(1 for r in forms["neg"] if (r["symbol"], r["t0"]) in key and r["legacy_hit"])
    np_all = sum(1 for r in rows if r["promoted"])
    print(f"  命中 {hp+hn} 只（正 {hp} / 对照 {hn}），命中区晋级率 "
          f"{hp/max(hp+hn,1)*100:.1f}%（基准 {np_all/len(rows)*100:.1f}%）")
    print(f"  覆盖正样本 {hp}/{np_all} = {hp/max(np_all,1)*100:.1f}%")


if __name__ == "__main__":
    main()
