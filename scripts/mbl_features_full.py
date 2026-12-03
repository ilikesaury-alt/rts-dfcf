"""研究脚本（非生产）：用**全市场 K 线自算**的完整样本重跑特征分析。

主样本 = scripts/data/mbl_events_full.json（3198 只主板票 400 天日线自算涨停）。
比 mbl_unified.json 更好：① 覆盖 8/28-12/03 无缺口；② 用收盘价而非尾盘快照；
③ 对照组完整（2320 只）。

输出 scripts/data/mbl_features_full.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
LIMIT_MAIN = 9.8


def _f(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def feat(pre: list[dict]) -> dict:
    f: dict = {}
    b1, b2, b3 = pre[-1], pre[-2], pre[-3]
    f["prev_pct"] = _f(b1.get("pct"))
    f["prev2_pct"] = _f(b2.get("pct"))
    f["prev3_pct"] = _f(b3.get("pct"))
    f["cum3"] = round(sum(x for x in (f["prev_pct"], f["prev2_pct"], f["prev3_pct"])
                          if x is not None), 2)
    if b2.get("c"):
        f["pierce_prev2c"] = round((b1["l"] / b2["c"] - 1) * 100, 2)
        f["pierce_recover"] = 1 if (b1["l"] < b2["c"] and b1["c"] >= b2["c"] * 0.97) else 0
    hi10 = max(x.get("c") or 0 for x in pre[-10:])
    lo10 = min(x.get("c") or 0 for x in pre[-10:]) or 0
    if hi10 and b1.get("c"):
        f["dist_high10"] = round((b1["c"] / hi10 - 1) * 100, 2)
    if hi10 > lo10 and b1.get("c"):
        f["pos10"] = round((b1["c"] - lo10) / (hi10 - lo10) * 100, 1)
    for n_ in (5, 10, 20, 60):
        cs = [x.get("c") for x in pre[-n_:] if x.get("c")]
        if len(cs) == n_ and b1.get("c"):
            f[f"ma{n_}"] = round((b1["c"] / (sum(cs) / n_) - 1) * 100, 2)
    vols = [x.get("v") for x in pre if x.get("v")]
    if len(vols) >= 5 and b1.get("v"):
        f["vol5"] = round(b1["v"] / (sum(vols[-5:]) / 5), 2)
    prev5v = [x.get("v") for x in pre[-6:-1] if x.get("v")]
    if prev5v and b1.get("v"):
        f["vol_shrink"] = round(b1["v"] / (sum(prev5v) / len(prev5v)), 2)
    zt10 = sum(1 for x in pre[-10:] if (_f(x.get("pct")) or 0) >= LIMIT_MAIN)
    f["zt10"] = zt10
    f["zt_gap"] = 1 if (zt10 > 0 and (f["prev_pct"] or 0) < LIMIT_MAIN) else 0
    if b1.get("c") and b1.get("h"):
        op = b1.get("o") or b1["c"]
        f["upper_shadow"] = round((b1["h"] - max(b1["c"], op)) / b1["c"] * 100, 2)
    f["flat_days"] = sum(1 for x in pre[-10:] if abs(_f(x.get("pct")) or 0) <= 2.0)
    f["limit_down_prev"] = 1 if (f["prev_pct"] or 0) <= -9.8 else 0
    return f


def branch_of(r):
    zt10 = r.get("zt10") or 0
    dist = r.get("dist_high10")
    ma20 = r.get("ma20")
    if zt10 >= 2:
        return "A 间隔式"
    if zt10 == 1:
        return "B 涨停后回调"
    if dist is not None and dist <= -12:
        return "C 深度调整"
    if ma20 is not None and ma20 <= -8:
        return "D 均线下方"
    if r.get("pierce_recover"):
        return "E 假破位"
    if dist is not None and dist <= -5:
        return "F 高位回调"
    return "G 平淡"


def main() -> None:
    ev = json.loads((DATA / "mbl_events_full.json").read_text(encoding="utf-8"))
    kl = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))
    rows = []
    for r in ev["pos"] + ev["neg"]:
        bars = kl.get(r["symbol"]) or []
        pre = [b for b in bars if b["date"] < r["t0"]]
        if len(pre) < 60:
            continue
        f = feat(pre)
        if f.get("prev_pct") is None:
            continue
        row = {**r, **f}
        row["branch"] = branch_of(row)
        rows.append(row)
    pos = [r for r in rows if r["promoted"]]
    neg = [r for r in rows if not r["promoted"]]
    base = len(pos) / len(rows)
    print(f"样本：正 {len(pos)} 对照 {len(neg)}  基准晋级率 {base*100:.1f}%\n")

    fields = ["prev_pct", "prev2_pct", "prev3_pct", "cum3", "pierce_prev2c",
              "pierce_recover", "dist_high10", "pos10", "ma5", "ma10", "ma20",
              "ma60", "vol5", "vol_shrink", "zt10", "zt_gap", "upper_shadow",
              "flat_days", "limit_down_prev"]
    print("=== 中位数对比 + Mann-Whitney p ===")
    import math
    print(f"{'字段':<20}{'正':>10}{'对照':>10}{'差':>10}{'p':>10}")
    for fld in fields:
        pv = [r[fld] for r in pos if isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in neg if isinstance(r.get(fld), (int, float))]
        if len(pv) < 30 or len(nv) < 30:
            continue
        ps = sorted(pv)
        ns = sorted(nv)
        pm = ps[len(ps) // 2]
        nm = ns[len(ns) // 2]
        n1, n2 = len(pv), len(nv)
        u = sum(1 for a in pv for b in nv if a > b) + 0.5 * sum(1 for a in pv for b in nv if a == b)
        mu = n1 * n2 / 2
        sigma = math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12)
        z = (u - mu) / sigma if sigma else 0
        p = math.erfc(abs(z) / math.sqrt(2))
        print(f"{fld:<20}{pm:>10.2f}{nm:>10.2f}{pm-nm:>10.2f}{p:>10.4f}")

    (DATA / "mbl_features_full.json").write_text(
        json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    print(f"\n已写出 {DATA/'mbl_features_full.json'}（{len(rows)} 行）")


if __name__ == "__main__":
    main()
