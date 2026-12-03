"""研究脚本（非生产）：连板启动点「形态分类」+ 现有规则覆盖率检验。

两件事：
  1. 把正样本（首板晋级）按启动前形态打标签，统计各形态占比 —— 回答
     「连板启动点有哪几类、各占多少」；
  2. 把现有生产规则（常山北明式反包：强日≥9.5% → 分歧≤-5% → 假破位不破
     强日收盘×0.95 → 当日≥5%且站回强日收盘、主力净额>0）在同一批样本上跑，
     量化它的覆盖率 —— 回答「现有规则到底漏了多少」。

判定全部只看 t0 之前的日线（+ t0 当日快照），无前视。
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
STRONG_MIN_PCT = 9.5
SHAKEOUT_MAX_PCT = -5.0
HOLD_RATIO = 0.95


def _f(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def legacy_structure(pre: list[dict]) -> bool:
    """现有生产规则的**结构**部分：强日 → 分歧洗盘 → T0 站回强日收盘。

    detect_start 的三段里，前两段看历史、第三段看当日：
      ① 强启动日：往前找 pct≥9.5 的 bar（且不在连板中）
      ② 高位分歧：强日之后存在 pct≤-5 的 bar，low ≤ 强日收盘×1.03
         且 close ≥ 强日收盘×0.95（假破位不破强日收盘）
      ③ 当日：涨幅≥5%、现价站回强日收盘之上、主力净额>0
    本函数判定 ①②（历史结构），③ 的「站回强日收盘」由调用方在 T0 判定。
    """
    if len(pre) < 4:
        return False
    # 生产代码用的是 14 根 bar 的窗口（hist[-14:]），强日搜索从 hist[-3] 往前
    # ⇒ 最多回溯 13 根。此处必须复刻窗口，否则在长历史里会漏掉强日。
    hist = pre[-14:]
    if len(hist) < 4:
        return False
    strong = None
    for i in range(len(hist) - 3, -1, -1):
        pct = _f(hist[i].get("pct"))
        if pct is not None and pct >= STRONG_MIN_PCT:
            strong = hist[i]
            break
    if not strong or not strong.get("c"):
        return False
    s_close = strong["c"]
    for b in hist[hist.index(strong) + 1:]:
        pct, low, close = _f(b.get("pct")), _f(b.get("l")), _f(b.get("c"))
        if (pct is not None and pct <= SHAKEOUT_MAX_PCT and low is not None
                and close is not None and low <= s_close * 1.03
                and close >= s_close * HOLD_RATIO):
            return True
    return False


def legacy_hit(pre: list[dict], snap: dict | None) -> bool:
    """完整口径：结构成立 + T0 当日站回强日收盘（+ 主力净额>0，若有快照）。"""
    if not legacy_structure(pre):
        return False
    strong = None
    hist = pre[-14:]
    for i in range(len(hist) - 3, -1, -1):
        pct = _f(hist[i].get("pct"))
        if pct is not None and pct >= STRONG_MIN_PCT:
            strong = hist[i]
            break
    if not strong:
        return False
    if snap:
        main_net = _f(snap.get("main_net"))
        if main_net is not None and main_net <= 0:
            return False
    return True


def classify(pre: list[dict]) -> str:
    """启动前形态分类（按 GitHub 规则库的形态词汇）。"""
    n = len(pre)
    if n < 5:
        return "数据不足"
    b1 = pre[-1]
    p1 = _f(b1.get("pct")) or 0.0
    zt10 = sum(1 for x in pre[-10:] if (_f(x.get("pct")) or 0) >= LIMIT_MAIN)
    hi10 = max(x.get("c") or 0 for x in pre[-10:])
    lo10 = min(x.get("c") or 0 for x in pre[-10:]) or 0
    dist_high = (b1["c"] / hi10 - 1) * 100 if hi10 and b1.get("c") else None
    pos10 = ((b1["c"] - lo10) / (hi10 - lo10) * 100) if hi10 > lo10 else None
    cs20 = [x.get("c") for x in pre[-20:] if x.get("c")]
    ma20 = (b1["c"] / (sum(cs20) / len(cs20)) - 1) * 100 if len(cs20) == 20 and b1.get("c") else None
    vols = [x.get("v") for x in pre if x.get("v")]
    vol5 = (b1.get("v") / (sum(vols[-5:]) / 5)) if len(vols) >= 5 and b1.get("v") else None
    # 假破位：低点破前收但收盘拉回
    pierce = False
    if len(pre) >= 2 and pre[-2].get("c"):
        pierce = b1["l"] < pre[-2]["c"] and b1["c"] >= pre[-2]["c"] * 0.97

    # ── 形态判定（互斥，从上往下）──
    if zt10 >= 2:
        return "① 近10日多次涨停（间隔式）"
    if zt10 == 1:
        # 近 10 日有过 1 次涨停：间隔式涨停 or 涨停后回调
        if p1 <= -4:
            return "② 涨停后深回调"
        return "③ 间隔涨停（二波）"
    # 无近期涨停：看位置
    if dist_high is not None and dist_high <= -12:
        return "④ 深度调整后启动（低位）"
    if ma20 is not None and ma20 <= -8:
        return "⑤ 均线下方蓄势"
    if pierce:
        return "⑥ 假破位反包"
    if dist_high is not None and dist_high <= -5:
        return "⑦ 高位回调后启动"
    return "⑧ 平淡突破（无明显形态）"


def main() -> None:
    unified = json.loads((DATA / "mbl_unified.json").read_text(encoding="utf-8"))
    klines = json.loads((DATA / "mbl_kline.json").read_text(encoding="utf-8"))
    # 源A 的当日快照（turnover/vol_ratio/main_net）在本项目本地库里
    import sqlite3
    conn = sqlite3.connect(ROOT / "scanner.db")
    snaps: dict[tuple[str, str], dict] = {}
    for sym, date, payload in conn.execute(
        "SELECT symbol,date,payload_json FROM market_extra_cache WHERE data_type='fund_flow'"
    ):
        snaps[(sym, date)] = json.loads(payload)

    pos, neg = [], []
    for r in unified["pos"] + unified["neg"]:
        sym = r["symbol"]
        bars = klines.get(sym) or []
        pre = [b for b in bars if b["date"] < r["t0"]]
        if len(pre) < 5:
            continue
        row = dict(r)
        row["form"] = classify(pre)
        row["legacy_hit"] = legacy_hit(pre, snaps.get((sym, r["t0"])))
        row["legacy_struct"] = legacy_structure(pre)
        (pos if r["promoted"] else neg).append(row)

    print(f"样本：正（晋级）{len(pos)}  对照（未晋级）{len(neg)}\n")

    print("=== 正样本的启动前形态分布 ===")
    agg = defaultdict(lambda: [0, 0])
    for r in pos:
        agg[r["form"]][0] += 1
    for r in neg:
        agg[r["form"]][1] += 1
    tot_p = len(pos)
    for form in sorted(agg):
        a, b = agg[form]
        print(f"  {form:<26} 正{a:>4} ({a/tot_p*100:>5.1f}%)   对照{b:>4}   "
              f"晋级率={a/(a+b)*100 if (a+b) else 0:>5.1f}%")

    # ── 现有规则覆盖率 ──
    hp = sum(1 for r in pos if r["legacy_hit"])
    hn = sum(1 for r in neg if r["legacy_hit"])
    print("\n=== 现有规则（常山北明式反包）覆盖率 ===")
    print(f"  正样本命中 {hp}/{len(pos)} = {hp/max(len(pos),1)*100:.1f}%")
    print(f"  对照命中 {hn}/{len(neg)} = {hn/max(len(neg),1)*100:.1f}%")
    if hp + hn:
        print(f"  命中区晋级率 {hp/(hp+hn)*100:.1f}%")

    print("\n=== 现有规则命中样本的形态分布 ===")
    hit_forms = defaultdict(int)
    for r in pos:
        if r["legacy_hit"]:
            hit_forms[r["form"]] += 1
    for f, c in sorted(hit_forms.items(), key=lambda x: -x[1]):
        print(f"  {f:<26} {c}")

    (DATA / "mbl_forms.json").write_text(
        json.dumps({"pos": pos, "neg": neg}, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
