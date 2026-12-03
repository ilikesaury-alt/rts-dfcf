"""研究脚本（非生产）：用全市场主板日线自算涨停/连板 —— 补齐 10/13-11/12 缺口。

数据源：scripts/data/mbl_kline_all_mb.json（雪球全市场主板 400 天日线）
口径：主板 10% 涨停 ⇒ pct ≥ 9.8（雪球 pct 为四舍五入两位，9.8 容差足够）；
      交易日历 = 有票出现的日期集合；连板 = 相邻交易日连续涨停。

输出：scripts/data/mbl_events_full.json
      [{symbol,name,t0,next,promoted,board_days:[...]}]
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(__file__).resolve().parent / "data"
SRC = DATA / "mbl_kline_all_mb.json"
OUT = DATA / "mbl_events_full.json"
LIMIT_MAIN = 9.8
START = "2026-08-28"
END = "2026-12-03"


def main() -> None:
    raw = json.loads(SRC.read_text(encoding="utf-8"))
    print(f"源数据 {len(raw)} 只票")

    # 交易日历：每天有多少只票有 bar，取覆盖数最多的连续日期
    day_count: dict[str, int] = defaultdict(int)
    for bars in raw.values():
        for b in bars:
            if START <= b["date"] <= END:
                day_count[b["date"]] += 1
    days = sorted(day_count)
    # 过滤掉覆盖数异常的日（半日市/数据不全）
    med = sorted(day_count.values())[len(day_count) // 2]
    good = [d for d in days if day_count[d] >= med * 0.6]
    print(f"交易日 {len(good)}（{good[0]}..{good[-1]}），日均覆盖 {med}")
    dropped = [d for d in days if d not in good]
    if dropped:
        print(f"  剔除低覆盖日：{dropped}")

    day_idx = {d: i for i, d in enumerate(good)}

    pos, neg = [], []
    for sym, bars in raw.items():
        by_date = {b["date"]: b for b in bars}
        seq = [(d, by_date[d]) for d in good if d in by_date]
        flags = [(_f(b.get("pct")) or 0) >= LIMIT_MAIN for _, b in seq]
        for i, (d, b) in enumerate(seq):
            if not flags[i]:
                continue
            if i == 0 or i + 1 >= len(seq):
                continue          # 首日无前值 / 末日无次日 ⇒ 不可判定
            if flags[i - 1]:
                continue          # 连板中（不是首板）
            promoted = flags[i + 1]
            row = {"symbol": sym, "name": "", "t0": d, "next": seq[i + 1][0],
                   "promoted": promoted}
            (pos if promoted else neg).append(row)

    print(f"正样本（首板晋级）{len(pos)}  对照（首板未晋级）{len(neg)}")
    print(f"基准晋级率 {len(pos)/max(len(pos)+len(neg),1)*100:.1f}%")

    import collections
    bym = collections.Counter(r["t0"][:7] for r in pos + neg)
    for m in sorted(bym):
        sub = [r for r in pos + neg if r["t0"][:7] == m]
        p = sum(1 for r in sub if r["promoted"])
        print(f"  {m}: n={len(sub):>5} 基准{p/len(sub)*100:>5.1f}%")

    OUT.write_text(json.dumps({"pos": pos, "neg": neg}, ensure_ascii=False),
                   encoding="utf-8")
    print(f"已写出 {OUT}")


def _f(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


if __name__ == "__main__":
    main()
