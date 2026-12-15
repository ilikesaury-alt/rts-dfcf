"""研究脚本（非生产）：验证「关键低点不破涨停阳线」维度对判据① B/C 分支是否有增量。

背景：GitHub shouldnotappearcalm/a-share-skill 的「三阴不破阳」——涨停后连续调整，
调整期间低点始终未有效跌破涨停阳线的关键低点。本脚本在既有 2920 全样本上，
对判据①命中样本（R2: prev2<=-7 & prev>-8）的 B/C 分支检验两个特征：

  key_low_hold = 1 if min(T-2 low, T-1 low) >= 涨停日 low else 0
  key_low_dist = (min(T-2 low, T-1 low) / 涨停日 low - 1) * 100

涨停日 = T-2 之前最近一根 pct>=9.8 的 bar（严格早于洗盘日，避免前视 / 与洗盘日混淆）。
流程：全样本 Mann-Whitney → B/C+R2 内分组晋级率 + 阈值扫描 → 按交易日 60/40 切分样本外验证。
只读离线，不改生产代码 / 不写库 / 不出交易建议。
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
BC = ("B 涨停后回调", "C 深度调整")
ZT = 9.8


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def keypoint_features(bars: list[dict], t0: str) -> dict:
    """用 date < t0 的历史 bar 算关键低点特征，严格无前视。"""
    pre = [b for b in bars if b["date"] < t0]
    if len(pre) < 4:
        return {}
    b1, b2 = pre[-1], pre[-2]          # T-1 企稳, T-2 洗盘
    l1, l2 = _num(b1.get("l")), _num(b2.get("l"))
    if not l1 or not l2:
        return {}
    key = None
    for b in reversed(pre[:-2]):       # 严格早于洗盘日
        if (_num(b.get("pct")) or 0) >= ZT:
            key = _num(b.get("l"))
            break
    if not key:
        return {}
    m = min(l1, l2)
    return {
        "key_low_hold": 1.0 if m >= key else 0.0,
        "key_low_dist": round((m / key - 1) * 100, 2),
    }


def stat(sub: list[dict]) -> tuple[int, float]:
    n = sum(1 for r in sub if r["promoted"])
    return n, n / max(len(sub), 1)


def hit(rows: list[dict], fld: str, op: str, th: float) -> list[dict]:
    return [r for r in rows if isinstance(r.get(fld), (int, float))
            and (r[fld] >= th if op == ">=" else r[fld] <= th)]


def mw(pv: list[float], nv: list[float]) -> float:
    n1, n2 = len(pv), len(nv)
    u = sum(1 for a in pv for b in nv if a > b) + 0.5 * sum(1 for a in pv for b in nv if a == b)
    sigma = math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
    z = (u - n1 * n2 / 2) / sigma if sigma else 0
    return math.erfc(abs(z) / math.sqrt(2))


def main() -> None:
    rows = json.loads((DATA / "mbl_features_full.json").read_text(encoding="utf-8"))
    kl = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))
    for r in rows:
        r.update(keypoint_features(kl.get(r["symbol"]) or [], r["t0"]))
    rows = [r for r in rows if r.get("prev_pct") is not None]
    rows = sorted(rows, key=lambda r: r["t0"])
    hc = [r for r in rows
          if r.get("branch") in BC
          and isinstance(r.get("prev2_pct"), (int, float)) and r["prev2_pct"] <= -7
          and (r.get("prev_pct") or 0) > -8]
    all_base = stat(rows)[1]
    hp, hprec = stat(hc)
    have = [r for r in hc if isinstance(r.get("key_low_dist"), (int, float))]
    print(f"全样本 {len(rows)}（基准 {all_base*100:.1f}%）")
    print(f"B/C+R2 命中 {len(hc)}  晋级 {hp}  精度 {hprec*100:.1f}%  "
          f"提升 {hprec/all_base:.2f}x  其中有涨停日锚点 {len(have)}\n")

    # ⓪ 全样本显著性
    print("=== 全样本 Mann-Whitney 显著性（关键低点是否独立有效）===")
    print(f"{'特征':<16}{'正中位':>10}{'负中位':>10}{'p':>10}")
    for fld in ("key_low_hold", "key_low_dist"):
        pv = [r[fld] for r in rows if r["promoted"] and isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in rows if not r["promoted"] and isinstance(r.get(fld), (int, float))]
        if len(pv) < 30 or len(nv) < 30:
            continue
        print(f"{fld:<16}{sorted(pv)[len(pv)//2]:>10.2f}"
              f"{sorted(nv)[len(nv)//2]:>10.2f}{mw(pv, nv):>10.4f}")
    print()

    # ① 分组晋级率（hold=1 vs hold=0）
    print("=== B/C+R2 内 hold 分组晋级率 ===")
    for v in (1.0, 0.0):
        s = [r for r in hc if r.get("key_low_hold") == v]
        if len(s) < 10:
            print(f"hold={v:g}  样本 {len(s)}（<10 跳过）")
            continue
        p, prec = stat(s)
        print(f"hold={v:g}  样本 {len(s):>3}  晋级 {p:>3}  精度 {prec*100:>5.1f}%  "
              f"增量 {prec/hprec:>5.2f}x")
    print()

    # ② 显著性 + 阈值扫描（B/C+R2 内）
    print("=== B/C+R2 内 Mann-Whitney 显著性 ===")
    for fld in ("key_low_hold", "key_low_dist"):
        pv = [r[fld] for r in hc if r["promoted"] and isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in hc if not r["promoted"] and isinstance(r.get(fld), (int, float))]
        if len(pv) < 10 or len(nv) < 10:
            continue
        print(f"{fld:<16}{sorted(pv)[len(pv)//2]:>10.2f}"
              f"{sorted(nv)[len(nv)//2]:>10.2f}{mw(pv, nv):>10.4f}")
    print()

    scans = [("key_low_hold", ">=", [1.0]),
             ("key_low_dist", ">=", [-4, -3, -2, -1, 0, 1, 2])]
    print("=== B/C+R2 内阈值扫描（lift 相对 B/C+R2 基线）===")
    print(f"{'特征':<16}{'方向':<6}{'阈值':>7}{'命中':>7}{'精度':>8}{'增量':>8}")
    cands_tr: list = []
    for fld, op, ths in scans:
        for th in ths:
            s = hit(hc, fld, op, th)
            if len(s) < 15:
                continue
            p, prec = stat(s)
            print(f"{fld:<16}{op:<6}{th:>7}{len(s):>7}{prec*100:>7.1f}%"
                  f"{prec/hprec:>7.2f}x")

    # ②b 逐月稳定性（判据①有效性集中 11 月，看该特征是否只在强期生效）
    from collections import defaultdict
    bym: dict = defaultdict(list)
    for r in hc:
        bym[r["t0"][:7]].append(r)
    print("\n=== 逐月稳定性（B/C+R2 基线 vs 守低点 hold>=1）===")
    print(f"{'月份':<9}{'命中':>6}{'基线':>9}{'守低点n':>9}{'守低点精度':>11}{'增量':>8}")
    for m in sorted(bym):
        sub = bym[m]
        _, b = stat(sub)
        s = hit(sub, "key_low_hold", ">=", 1.0)
        if len(s) < 5:
            print(f"{m:<9}{len(sub):>6}{b*100:>8.1f}%{len(s):>9}   n<5")
            continue
        _, prec = stat(s)
        print(f"{m:<9}{len(sub):>6}{b*100:>8.1f}%{len(s):>9}{prec*100:>10.1f}%"
              f"{prec/b if b else 0:>7.2f}x")

    # ③ 按交易日 60/40 切分样本外验证
    days = sorted({r["t0"] for r in hc})
    split_day = days[int(len(days) * 0.6)]
    tr = [r for r in hc if r["t0"] < split_day]
    te = [r for r in hc if r["t0"] >= split_day]
    _, tr_base = stat(tr)
    _, te_base = stat(te)
    print(f"\n=== 样本外验证（训练 {len(tr)} {tr[0]['t0']}~{tr[-1]['t0']} / "
          f"测试 {len(te)} {te[0]['t0']}~{te[-1]['t0']}）===")
    print(f"基线：训练 {tr_base*100:.1f}%  测试 {te_base*100:.1f}%")
    for fld, op, ths in scans:
        for th in ths:
            s = hit(tr, fld, op, th)
            if len(s) < 8:
                continue
            _, prec_tr = stat(s)
            cands_tr.append((prec_tr / tr_base if tr_base else 0, fld, op, th))
    cands_tr.sort(reverse=True)
    print(f"\n{'训练最优':<20}{'阈值':>7}{'训练增量':>10}{'测试命中':>9}"
          f"{'测试精度':>9}{'测试增量':>10}")
    for lift_tr, fld, op, th in cands_tr[:8]:
        s = hit(te, fld, op, th)
        _, prec = stat(s)
        print(f"{fld+' '+op:<20}{th:>7}{lift_tr:>9.2f}x{len(s):>9}"
              f"{prec*100:>8.1f}%{(prec/te_base if te_base else 0):>9.2f}x")


if __name__ == "__main__":
    main()
