"""研究脚本（非生产）：验证「量能维度」对判据①（洗盘后企稳）B/C 分支是否有增量。

背景：GitHub 调研发现现有 A~G 形态纯用价格，缺量能维度（如「缩倍量回调」）。
本脚本在既有 2920 全样本上，对判据①命中样本（R2: prev2<=-7 & prev>-8）
的 B/C 分支，检验三个洗盘窗口量能特征的区分力 + 样本外稳定性。

量能特征（口径 = 判据①决策窗口 T-2/T-1，非 T0）：
  vwash_r5    = T-2 量 / T-2 前 5 日均量   （洗盘日放量 or 缩量）
  vsettle_r5  = T-1 量 / T-1 前 5 日均量   （企稳日是否缩量）
  vsettle_rwash = T-1 量 / T-2 量          （企稳相对洗盘是否缩量）

流程：① 基线（B/C + R2）；② 单变量双向阈值扫描；③ 60/40 时间切分样本外验证。
只读，不改生产代码 / 不写库 / 不出交易建议。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
BC = ("B 涨停后回调", "C 深度调整")


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def vol_features(bars: list[dict], t0: str) -> dict:
    """用 date < t0 的历史 bar 算洗盘窗口量能，避免前视。"""
    pre = [b for b in bars if b["date"] < t0]
    if len(pre) < 8:
        return {}
    b1, b2 = pre[-1], pre[-2]          # T-1 企稳, T-2 洗盘
    v1, v2 = _num(b1.get("v")), _num(b2.get("v"))
    if not v1 or not v2:
        return {}
    out: dict = {}
    w5 = [_num(b.get("v")) for b in pre[-7:-2]]
    w5 = [v for v in w5 if v]
    s5 = [_num(b.get("v")) for b in pre[-6:-1]]
    s5 = [v for v in s5 if v]
    if w5:
        out["vwash_r5"] = round(v2 / (sum(w5) / len(w5)), 2)
    if s5:
        out["vsettle_r5"] = round(v1 / (sum(s5) / len(s5)), 2)
    out["vsettle_rwash"] = round(v1 / v2, 2)
    return out


def stat(sub: list[dict]) -> tuple[int, float]:
    n = sum(1 for r in sub if r["promoted"])
    return n, n / max(len(sub), 1)


def hit(rows: list[dict], fld: str, op: str, th: float) -> list[dict]:
    return [r for r in rows if isinstance(r.get(fld), (int, float))
            and (r[fld] >= th if op == ">=" else r[fld] <= th)]


def main() -> None:
    rows = json.loads((DATA / "mbl_features_full.json").read_text(encoding="utf-8"))
    kl = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))
    for r in rows:
        r.update(vol_features(kl.get(r["symbol"]) or [], r["t0"]))
    rows = [r for r in rows if r.get("prev_pct") is not None]
    rows = sorted(rows, key=lambda r: r["t0"])

    # 判据①命中 + B/C 门禁（与生产 detect_start 同口径）
    hc = [r for r in rows
          if r.get("branch") in BC
          and isinstance(r.get("prev2_pct"), (int, float)) and r["prev2_pct"] <= -7
          and (r.get("prev_pct") or 0) > -8]
    all_base = stat(rows)[1]
    hp, hprec = stat(hc)

    # ⓪ 全样本显著性：确认量能维度是「整体无效」还是「仅对判据①无增量」
    import math
    print("=== 全样本 Mann-Whitney 显著性（量能维度是否独立有效）===")
    print(f"{'特征':<16}{'正中位':>10}{'负中位':>10}{'p':>10}")
    for fld in ("vwash_r5", "vsettle_r5", "vsettle_rwash"):
        pv = [r[fld] for r in rows if r["promoted"] and isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in rows if not r["promoted"] and isinstance(r.get(fld), (int, float))]
        if len(pv) < 30 or len(nv) < 30:
            continue
        pm = sorted(pv)[len(pv) // 2]
        nm = sorted(nv)[len(nv) // 2]
        n1, n2 = len(pv), len(nv)
        u = sum(1 for a in pv for b in nv if a > b) + 0.5 * sum(1 for a in pv for b in nv if a == b)
        sigma = math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
        z = (u - n1 * n2 / 2) / sigma if sigma else 0
        print(f"{fld:<16}{pm:>10.2f}{nm:>10.2f}{math.erfc(abs(z)/math.sqrt(2)):>10.4f}")
    print()
    print(f"全样本 {len(rows)}（基准 {all_base*100:.1f}%）")
    print(f"B/C+R2 命中 {len(hc)}  晋级 {hp}  精度 {hprec*100:.1f}%  "
          f"提升 {hprec/all_base:.2f}x\n")

    flds = ["vwash_r5", "vsettle_r5", "vsettle_rwash"]
    ths = [0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.2, 1.5, 2.0]

    # ⓪ 显著性检验（Mann-Whitney，与 mbl_features_full.py 同款）
    import math
    print("=== B/C+R2 内 Mann-Whitney 显著性（正 vs 未晋级）===")
    print(f"{'特征':<16}{'正中位':>10}{'负中位':>10}{'p':>10}")
    for fld in flds:
        pv = [r[fld] for r in hc if r["promoted"] and isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in hc if not r["promoted"] and isinstance(r.get(fld), (int, float))]
        if len(pv) < 10 or len(nv) < 10:
            continue
        pm = sorted(pv)[len(pv) // 2]
        nm = sorted(nv)[len(nv) // 2]
        n1, n2 = len(pv), len(nv)
        u = sum(1 for a in pv for b in nv if a > b) + 0.5 * sum(1 for a in pv for b in nv if a == b)
        sigma = math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
        z = (u - n1 * n2 / 2) / sigma if sigma else 0
        p = math.erfc(abs(z) / math.sqrt(2))
        print(f"{fld:<16}{pm:>10.2f}{nm:>10.2f}{p:>10.4f}")
    print()

    # ① 单变量双向扫描（基线 = hc 的精度，看相对增量）
    print("=== B/C+R2 内量能单变量扫描（lift 相对 B/C+R2 基线）===")
    print(f"{'特征':<16}{'方向':<6}{'阈值':>7}{'命中':>7}{'精度':>8}{'增量':>8}")
    best: list = []
    for fld in flds:
        for op in (">=", "<="):
            for th in ths:
                s = hit(hc, fld, op, th)
                if len(s) < 15:
                    continue
                p, prec = stat(s)
                print(f"{fld:<16}{op:<6}{th:>7}{len(s):>7}{prec*100:>7.1f}%"
                      f"{prec/hprec:>7.2f}x")
                best.append((prec / hprec, fld, op, th, len(s), prec))

    # ② 60/40 时间切分：训练期选最优阈值 → 测试期检验
    days = sorted({r["t0"] for r in hc})
    split_day = days[int(len(days) * 0.6)]
    tr = [r for r in hc if r["t0"] < split_day]
    te = [r for r in hc if r["t0"] >= split_day]
    _, tr_base = stat(tr)
    _, te_base = stat(te)
    print(f"\n=== 样本外验证（训练 {len(tr)} {tr[0]['t0']}~{tr[-1]['t0']} / "
          f"测试 {len(te)} {te[0]['t0']}~{te[-1]['t0']}）===")
    print(f"基线：训练 {tr_base*100:.1f}%  测试 {te_base*100:.1f}%")
    cands = []
    for fld in flds:
        for op in (">=", "<="):
            for th in ths:
                s = hit(tr, fld, op, th)
                if len(s) < 8:
                    continue
                _, prec = stat(s)
                cands.append((prec / tr_base if tr_base else 0, fld, op, th))
    cands.sort(reverse=True)
    print(f"\n{'训练最优':<20}{'阈值':>7}{'训练增量':>10}{'测试命中':>9}"
          f"{'测试精度':>9}{'测试增量':>10}")
    for lift_tr, fld, op, th in cands[:8]:
        s = hit(te, fld, op, th)
        _, prec = stat(s)
        print(f"{fld+' '+op:<20}{th:>7}{lift_tr:>9.2f}x{len(s):>9}"
              f"{prec*100:>8.1f}%{(prec/te_base if te_base else 0):>9.2f}x")


if __name__ == "__main__":
    main()
