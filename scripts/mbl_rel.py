"""研究脚本（非生产）：给规则加**大盘基准**——区分「个股洗盘」与「大盘拖累」。

问题：10 月规则失效，因为 `prev2_pct <= -7` 在大盘暴跌日把「普跌」误判成
「个股洗盘」。GitHub 规则库（dragon-quant 抗跌性、龙头战法「龙头分离」）
都强调相对强度：真正的龙头是**大盘跌它不跌/少跌**。

做法：构造等权市场基准（全部主板票的当日涨幅中位数），算个股相对强度，
再检验「相对强度」能否把 10 月的失效样本剔除。

输出：scripts/data/mbl_features_rel.json（带 rel_* 字段）
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
LIMIT_MAIN = 9.8


def _f(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def main() -> None:
    rows = json.loads((DATA / "mbl_features_full.json").read_text(encoding="utf-8"))
    kl = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))

    # ── 等权市场基准：全部主板票当日涨幅中位数 ──
    day_pcts: dict[str, list[float]] = defaultdict(list)
    for bars in kl.values():
        for b in bars:
            p = _f(b.get("pct"))
            if p is not None and "2026-08-28" <= b["date"] <= "2026-12-03":
                day_pcts[b["date"]].append(p)
    mkt = {}
    for d, vals in day_pcts.items():
        vals.sort()
        mkt[d] = vals[len(vals) // 2]
    print(f"市场基准日 {len(mkt)} 天，示例："
          + ", ".join(f"{d}={mkt[d]:+.2f}%" for d in sorted(mkt)[::12]))

    # ── 给每行加相对强度 ──
    out = []
    for r in rows:
        bars = kl.get(r["symbol"]) or []
        by_date = {b["date"]: b for b in bars}
        t0 = r["t0"]
        seq = [d for d in sorted(by_date) if d < t0][-4:]
        if len(seq) < 3:
            continue
        row = dict(r)
        for i, d in enumerate(seq, 1):
            p = _f(by_date[d].get("pct"))
            m = mkt.get(d)
            row[f"rel{i}"] = round(p - m, 2) if (p is not None and m is not None) else None
            row[f"mkt{i}"] = m
        # 相对强度累计（T-1..T-3）
        rels = [row.get(f"rel{i}") for i in (1, 2, 3)]
        row["rel_sum3"] = round(sum(x for x in rels if x is not None), 2) if any(
            x is not None for x in rels) else None
        out.append(row)

    pos = [r for r in out if r["promoted"]]
    base = len(pos) / len(out)
    print(f"\n样本 {len(out)}（正 {len(pos)}） 基准 {base*100:.1f}%\n")

    print("=== 相对强度对比 ===")
    for fld in ("rel1", "rel2", "rel3", "rel_sum3"):
        pv = [r[fld] for r in pos if isinstance(r.get(fld), (int, float))]
        nv = [r[fld] for r in out if not r["promoted"]
              and isinstance(r.get(fld), (int, float))]
        if len(pv) < 30 or len(nv) < 30:
            continue
        ps = sorted(pv)
        ns = sorted(nv)
        print(f"  {fld:<10} 正中位 {ps[len(ps)//2]:>7.2f}  对照中位 {ns[len(ns)//2]:>7.2f}")

    print("\n=== 规则 + 相对强度过滤（逐月）===")
    bym = defaultdict(list)
    for r in out:
        bym[r["t0"][:7]].append(r)
    months = sorted(bym)

    def stat(sub):
        np_ = sum(1 for r in sub if r["promoted"])
        return np_, np_ / max(len(sub), 1)

    rules = [
        ("R2 prev2<=-7 & prev>-8",
         lambda r: isinstance(r.get("prev2_pct"), (int, float))
         and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8),
        ("R2+ rel2>=-3 (洗盘非大盘拖累)",
         lambda r: isinstance(r.get("prev2_pct"), (int, float))
         and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8
         and (r.get("rel2") if r.get("rel2") is not None else -99) >= -3),
        ("R2+ rel_sum3>=0 (3日跑赢大盘)",
         lambda r: isinstance(r.get("prev2_pct"), (int, float))
         and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8
         and (r.get("rel_sum3") if r.get("rel_sum3") is not None else -99) >= 0),
        ("R2+ rel1>=0 (T-1不弱于大盘)",
         lambda r: isinstance(r.get("prev2_pct"), (int, float))
         and r["prev2_pct"] <= -7 and (r.get("prev_pct") or 0) > -8
         and (r.get("rel1") if r.get("rel1") is not None else -99) >= 0),
    ]
    print(f"{'规则':<38}" + "".join(f"{m[-2:]+'月':>13}" for m in months) + f"{'全样本':>15}")
    for name, fn in rules:
        line = f"{name:<38}"
        for m in months:
            sub = bym[m]
            b = stat(sub)[1]
            h = [r for r in sub if fn(r)]
            if len(h) < 5:
                line += f"{'n小':>13}"
                continue
            hp = sum(1 for r in h if r["promoted"])
            line += f"{hp/len(h)*100:>6.1f}%{hp/len(h)/b:>6.2f}x"
        h = [r for r in out if fn(r)]
        hp = sum(1 for r in h if r["promoted"])
        line += f"{hp/max(len(h),1)*100:>7.1f}%{hp/max(len(h),1)/base:>7.2f}x"
        print(line)

    print("\n=== 滚动 30 交易日窗口稳定性 ===")
    days = sorted({r["t0"] for r in out})
    byday = defaultdict(list)
    for r in out:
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
            print(f"  {name:<38} 窗口{len(res):>3} 负提升{neg:>3} "
                  f"({neg/len(res)*100:>4.0f}%) 平均{sum(res)/len(res):.2f}x")

    (DATA / "mbl_features_rel.json").write_text(
        json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"\n已写出 {DATA/'mbl_features_rel.json'}")


if __name__ == "__main__":
    main()
