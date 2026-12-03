"""研究脚本（非生产）：用**生产代码**回放全市场样本，验证实现与实证一致。

目的：确保 scanner/mainboard_launch_watch.py 里新写的 detect_wash /
classify_form 与 scripts/mbl_features_full.py 的研究口径**逐条一致**
（研究结论只有在生产实现复现时才有意义）。

样本：scripts/data/mbl_features_rel.json（2920 条首板样本）
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.mainboard_launch_watch import classify_form, detect_wash  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"


def main() -> None:
    rows = json.loads((DATA / "mbl_features_rel.json").read_text(encoding="utf-8"))
    kl = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))

    hit = 0
    hit_p = 0
    base = len([r for r in rows if r["promoted"]]) / len(rows)
    bym = defaultdict(list)
    forms = defaultdict(lambda: [0, 0])
    for r in rows:
        bars = kl.get(r["symbol"]) or []
        hist = [b for b in bars if b["date"] < r["t0"]]
        if len(hist) < 20:
            continue
        # 生产代码读 bar 的字段是 date/open/high/low/close/volume/percent
        prod_bars = [{"date": b["date"], "open": b["o"], "high": b["h"], "low": b["l"],
                      "close": b["c"], "volume": b["v"], "percent": b["pct"]}
                     for b in hist]
        w = detect_wash(prod_bars)
        if w:
            hit += 1
            if r["promoted"]:
                hit_p += 1
            bym[r["t0"][:7]].append(r)
        form, _ = classify_form(prod_bars)
        forms[form][0] += 1 if r["promoted"] else 0
        forms[form][1] += 1

    print(f"回放样本 {len(rows)} 条")
    print(f"detect_wash 命中 {hit} 只，其中晋级 {hit_p} 只")
    print(f"精度 {hit_p/max(hit,1)*100:.1f}%  提升 {(hit_p/max(hit,1))/base:.2f}x  "
          f"召回 {hit_p/sum(1 for r in rows if r['promoted'])*100:.1f}%")
    print("（研究口径：命中 202 / 精度 39.1% / 提升 1.89x）\n")

    print("逐月：")
    for m in sorted({r["t0"][:7] for r in rows}):
        sub = [r for r in rows if r["t0"][:7] == m]
        h = bym.get(m, [])
        if not h:
            print(f"  {m}: 命中 0")
            continue
        hp = sum(1 for r in h if r["promoted"])
        b = sum(1 for r in sub if r["promoted"]) / len(sub)
        print(f"  {m}: 命中 {len(h):>4}  精度 {hp/len(h)*100:>5.1f}%  "
              f"提升 {hp/len(h)/b:.2f}x")

    print("\n形态标签分布（生产实现 classify_form）：")
    total_p = sum(v[0] for v in forms.values())
    for k in sorted(forms):
        p, n = forms[k]
        print(f"  {k:<16} 正{p:>4} ({p/max(total_p,1)*100:>5.1f}%)  共{n:>5}  "
              f"分支内晋级率 {p/max(n,1)*100:>5.1f}%")
    print("（研究口径：E 假破位 33.7% / C 深度调整 23.3% / B 涨停后回调 21.2% / "
          "A 间隔式 12.4%）")


if __name__ == "__main__":
    main()
