"""2026 年主板「短期翻倍连板」票的启动前画像（只读本地缓存，不联网）。

样本口径：
  · 域：主板（000/001/002/003/600/601/603/605），剔除 ST/退市
  · 事件：≥2 连板序列（连续 pct≥9.8），序列首日 T0 起 20 个交易日内最高收盘
    ≥ 2 × T-1 收盘（短期翻倍）；数据截至 2026-12-23（不含 12-24 盘中 bar）
  · 启动前特征取 T-1 及之前；对照组 = 同期全部 ≥2 连板序列中未翻倍者

数据文件（scripts/data/，gitignored）：
  _launch_kline_700.json  事件票 700 日线（2025-01-23 起）
  _mb_quotes.json         主板快照（名称 / 流通股本）
  _launch_industry.json   事件票行业与概念（雪球 F10）
  mbl_kline_all_mb.json   对照组 K 线（2025-10-29 起）

用法：
    python scripts/launch_double_profile.py [--list]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.mbl_rules import classify_form, setup_evidence, wash_signal  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
MAINBOARD_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")
CUTOFF = "2026-12-23"
LIMIT_PCT = 9.8


def _is_bad_name(name: str) -> bool:
    up = (name or "").upper()
    return "ST" in up or "退" in (name or "")


def _mbl_bar(x: dict) -> dict:
    return {
        "date": x["date"],
        "open": x["o"],
        "high": x["h"],
        "low": x["l"],
        "close": x["c"],
        "volume": x["v"],
        "percent": x["pct"],
    }


def _quantile(vals: list[float], p: float) -> float:
    s = sorted(vals)
    return s[int(p * (len(s) - 1))]


def find_episodes(kl: dict[str, list[dict]], quotes: dict[str, dict]) -> list[dict]:
    eps: list[dict] = []
    for sym, bars in kl.items():
        name = quotes.get(sym, {}).get("name") or ""
        if _is_bad_name(name):
            continue
        bars = [b for b in bars if b["date"] <= CUTOFF]
        idx0 = next((k for k, b in enumerate(bars) if b["date"] >= "2026-01-01"), len(bars))
        b = bars[idx0:]
        n = len(b)
        i = 0
        while i < n:
            if (b[i]["pct"] or 0) < LIMIT_PCT:
                i += 1
                continue
            j = i
            while j + 1 < n and (b[j + 1]["pct"] or 0) >= LIMIT_PCT:
                j += 1
            if j - i + 1 >= 2 and i > 0:
                idx = idx0 + i
                pre = bars[:idx]
                if len(pre) >= 20:
                    base = pre[-1]["c"]
                    win = b[i : min(n, i + 20)]
                    peak = max(x["c"] for x in win)
                    ret = peak / base - 1
                    if ret >= 1.0:
                        eps.append(
                            {
                                "sym": sym,
                                "name": name,
                                "d0": b[i]["date"],
                                "idx": idx,
                                "base": base,
                                "peak": peak,
                                "ret": ret,
                                "ln": j - i + 1,
                                "days_to_double": next(
                                    (k + 1 for k, x in enumerate(win) if x["c"] >= 2 * base), None
                                ),
                                "days_to_peak": max(
                                    range(len(win)), key=lambda k: win[k]["c"]
                                )
                                + 1,
                                "t0_close_to_peak": peak / b[i]["c"] - 1,
                            }
                        )
            i = j + 1
    return eps


def episode_features(ep: dict, bars: list[dict], quotes: dict[str, dict]) -> dict:
    idx = ep["idx"]
    pre = bars[:idx]
    t1 = pre[-1]
    t0 = bars[idx]
    close = t1["c"]
    fs = (quotes.get(ep["sym"], {}) or {}).get("float_shares")
    hist = [_mbl_bar(x) for x in pre]

    def ret(n: int) -> float | None:
        return close / pre[-1 - n]["c"] - 1 if len(pre) > n else None

    f: dict = {
        "price": close,
        "float_cap_yi": close * fs / 1e8 if fs else None,
        "form": classify_form(hist)[0],
        "wash": bool(wash_signal(hist)),
        "setup": bool(setup_evidence(hist)),
        "t0_gap": t0["o"] / close - 1,
        "t0_low": t0["l"] / close - 1,
        "t0_vr": t0["v"] / st.mean(x["v"] for x in pre[-20:]),
        "t0_turn": t0["v"] / fs * 100 if fs else None,
        "t0_amt_yi": t0["v"] * t0["c"] / 1e8,
        "pct_t1": t1["pct"],
        "pct_t2": pre[-2]["pct"],
    }
    for n in (5, 10, 20, 60, 120, 250):
        f[f"ret{n}"] = ret(n)
    for n in (20, 60, 120, 250):
        if len(pre) >= n:
            hi = max(x["h"] for x in pre[-n:])
            lo = min(x["l"] for x in pre[-n:])
            f[f"dist_high{n}"] = close / hi - 1
            f[f"pos{n}"] = (close - lo) / (hi - lo) if hi > lo else None
    f["range20"] = (
        max(x["h"] for x in pre[-20:]) / min(x["l"] for x in pre[-20:]) - 1
        if len(pre) >= 20
        else None
    )
    if len(pre) >= 60:
        v5 = st.mean(x["v"] for x in pre[-5:])
        v20 = st.mean(x["v"] for x in pre[-20:])
        v60 = st.mean(x["v"] for x in pre[-60:])
        f["vr5_60"] = v5 / v60 if v60 else None
        f["vr20_60"] = v20 / v60 if v60 else None
        f["zt60"] = sum(1 for x in pre[-60:] if (x["pct"] or 0) >= LIMIT_PCT)
        f["ma20_dev"] = close / st.mean(x["c"] for x in pre[-20:]) - 1
        f["ma60_dev"] = close / st.mean(x["c"] for x in pre[-60:]) - 1
    f["zt10"] = sum(1 for x in pre[-10:] if (x["pct"] or 0) >= LIMIT_PCT)
    if len(pre) >= 120:
        f["zt120"] = sum(1 for x in pre[-120:] if (x["pct"] or 0) >= LIMIT_PCT)
    if fs and len(pre) >= 20:
        f["turn20"] = st.mean(x["v"] for x in pre[-20:]) / fs * 100
    return f


def load_control_runs(quotes: dict[str, dict]) -> list[dict]:
    raw = json.loads((DATA / "mbl_kline_all_mb.json").read_text(encoding="utf-8"))
    fill: dict[str, dict[str, dict]] = defaultdict(dict)
    con = sqlite3.connect(ROOT / "scanner.db")
    for sym, date, o, h, lo, c, v, pct in con.execute(
        "select symbol,date,open,high,low,close,volume,percent from daily_kline "
        "where date > '2026-12-03' and date <= ?",
        (CUTOFF,),
    ):
        fill[sym][date] = {"date": date, "o": o, "h": h, "l": lo, "c": c, "v": v, "pct": pct}
    con.close()

    rows: list[dict] = []
    for sym, bars in raw.items():
        if not sym[-6:].startswith(MAINBOARD_PREFIXES):
            continue
        name = quotes.get(sym, {}).get("name") or ""
        if _is_bad_name(name):
            continue
        by_date = {b["date"]: b for b in bars}
        by_date.update(fill.get(sym, {}))
        bars = [b for b in sorted(by_date.values(), key=lambda x: x["date"]) if b["date"] <= CUTOFF]
        idx0 = next((k for k, b in enumerate(bars) if b["date"] >= "2026-01-01"), len(bars))
        b = bars[idx0:]
        n = len(b)
        i = 0
        while i < n:
            if (b[i]["pct"] or 0) < LIMIT_PCT:
                i += 1
                continue
            j = i
            while j + 1 < n and (b[j + 1]["pct"] or 0) >= LIMIT_PCT:
                j += 1
            if j - i + 1 >= 2 and i > 0:
                idx = idx0 + i
                pre = bars[:idx]
                if len(pre) >= 20:
                    base = pre[-1]["c"]
                    peak = max(x["c"] for x in b[i : min(n, i + 20)])
                    hist = [_mbl_bar(x) for x in pre]
                    fs = (quotes.get(sym, {}) or {}).get("float_shares")
                    rows.append(
                        {
                            "doubling": peak / base - 1 >= 1.0,
                            "form": classify_form(hist)[0],
                            "wash": bool(wash_signal(hist)),
                            "ret20": base / pre[-21]["c"] - 1,
                            "ma20_dev": base / st.mean(x["c"] for x in pre[-20:]) - 1,
                            "zt10": sum(1 for x in pre[-10:] if (x["pct"] or 0) >= LIMIT_PCT),
                            "price": base,
                            "float_cap_yi": base * fs / 1e8 if fs else None,
                            "pct_t1": pre[-1]["pct"],
                            "pct_t2": pre[-2]["pct"],
                        }
                    )
            i = j + 1
    return rows


def _show(out: list[str], label: str, vals: list[float], digits: int = 2, suffix: str = "") -> None:
    vals = [v for v in vals if v is not None]
    out.append(
        f"{label:18s} n={len(vals):3d}  中位={st.median(vals):8.{digits}f}{suffix}  "
        f"p25={_quantile(vals, 0.25):8.{digits}f}  p75={_quantile(vals, 0.75):8.{digits}f}"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="打印全部事件明细")
    args = ap.parse_args()

    kl = json.loads((DATA / "_launch_kline_700.json").read_text(encoding="utf-8"))
    quotes = json.loads((DATA / "_mb_quotes.json").read_text(encoding="utf-8"))
    ind = json.loads((DATA / "_launch_industry.json").read_text(encoding="utf-8"))
    eps = find_episodes(kl, quotes)
    out: list[str] = []

    out.append(f"事件 {len(eps)} 起，涉及 {len({e['sym'] for e in eps})} 只票")
    out.append(f"连板数 中位={st.median([e['ln'] for e in eps]):.0f}  首板→翻倍天数 中位={st.median([e['days_to_double'] for e in eps]):.0f}")
    out.append(f"20日峰值涨幅 中位=+{st.median([e['ret'] for e in eps]) * 100:.0f}%  首板收盘→峰值 中位=+{st.median([e['t0_close_to_peak'] for e in eps]) * 100:.0f}%")

    feats = [episode_features(e, [b for b in kl[e["sym"]] if b["date"] <= CUTOFF], quotes) for e in eps]
    out.append("\n[启动前 T-1 特征（84 起事件）]")
    _show(out, "股价(元)", [f.get("price") for f in feats])
    _show(out, "流通市值(亿)", [f.get("float_cap_yi") for f in feats], 1)
    _show(out, "前20日涨幅", [f.get("ret20") for f in feats])
    _show(out, "前60日涨幅", [f.get("ret60") for f in feats])
    _show(out, "前120日涨幅", [f.get("ret120") for f in feats])
    _show(out, "距20日高", [f.get("dist_high20") for f in feats])
    _show(out, "距60日高", [f.get("dist_high60") for f in feats])
    _show(out, "距250日高", [f.get("dist_high250") for f in feats])
    _show(out, "20日区间位置", [f.get("pos20") for f in feats])
    _show(out, "250日区间位置", [f.get("pos250") for f in feats])
    _show(out, "20日振幅", [f.get("range20") for f in feats])
    _show(out, "5日/60日均量", [f.get("vr5_60") for f in feats])
    _show(out, "20日换手率", [f.get("turn20") for f in feats])
    _show(out, "MA20偏离", [f.get("ma20_dev") for f in feats])
    _show(out, "近60日涨停数", [f.get("zt60") for f in feats], 1)
    _show(out, "近120日涨停数", [f.get("zt120") for f in feats], 1)
    _show(out, "T-1涨幅", [f.get("pct_t1") for f in feats])
    _show(out, "T-2涨幅", [f.get("pct_t2") for f in feats])

    forms = Counter(f.get("form") for f in feats)
    out.append(f"\n启动前形态：{dict(sorted(forms.items()))}")
    out.append(f"近10日有涨停：{sum(f.get('zt10', 0) >= 1 for f in feats)}/{len(feats)}  "
               f"（≥2次 {sum(f.get('zt10', 0) >= 2 for f in feats)} 起）")
    out.append(f"洗盘判据(T-2≤-7%∧-8%<T-1≤5%)：{sum(f.get('wash') for f in feats)}/{len(feats)}  "
               f"洗盘池准入(形态B/C)：{sum(f.get('setup') for f in feats)}/{len(feats)}")
    out.append(f"首板日盘中跌破前收：{sum(f['t0_low'] < 0 for f in feats)}/{len(feats)}")
    _show(out, "首板开盘溢价", [f.get("t0_gap") for f in feats])
    _show(out, "首板最低涨幅", [f.get("t0_low") for f in feats])
    _show(out, "首板量比(20日)", [f.get("t0_vr") for f in feats])
    _show(out, "首板换手率", [f.get("t0_turn") for f in feats])
    _show(out, "首板成交额(亿)", [f.get("t0_amt_yi") for f in feats])

    out.append(f"\n首板一字板：{sum(f['t0_low'] >= 0.097 for f in feats)}/{len(feats)}")
    out.append("\n事件月份分布：" + str(sorted(Counter(e["d0"][:7] for e in eps).items())))

    uniq = {}
    for e in eps:
        uniq.setdefault(e["sym"], e)
    ic: Counter = Counter()
    cc: Counter = Counter()
    for sym in uniq:
        for x in ind.get(sym, {}).get("industry", []):
            ic[x] += 1
        for x in ind.get(sym, {}).get("concept", []):
            cc[x] += 1
    out.append("\n行业前10：" + str(ic.most_common(10)))
    out.append("概念前15（去互联互通/融资融券）：" + str(
        [(k, v) for k, v in cc.most_common(40)
         if k not in ("融资融券", "沪股通", "深股通")][:15]
    ))

    ctrl = load_control_runs(quotes)
    doubling = sum(r["doubling"] for r in ctrl)
    out.append(f"\n[对照组：同期全部 ≥2连板 序列] 合计 {len(ctrl)} 起，其中翻倍 {doubling} 起（{doubling / len(ctrl):.1%}）")
    for form in "ABCDEFG":
        sub = [r for r in ctrl if r["form"] == form]
        if sub:
            k = sum(r["doubling"] for r in sub)
            out.append(f"  {form}: n={len(sub):4d} 翻倍={k:3d}  {k / len(sub):5.2%}")
    for label, cond in [
        ("前20日涨幅>0", lambda r: r["ret20"] > 0),
        ("前20日涨幅≤0", lambda r: r["ret20"] <= 0),
        ("站上MA20", lambda r: r["ma20_dev"] > 0),
        ("低于MA20", lambda r: r["ma20_dev"] <= 0),
        ("前20日>0且站上MA20", lambda r: r["ret20"] > 0 and r["ma20_dev"] > 0),
        ("前20日≤0且低于MA20", lambda r: r["ret20"] <= 0 and r["ma20_dev"] <= 0),
        ("近10日有涨停", lambda r: r["zt10"] >= 1),
        ("洗盘判据", lambda r: r["wash"]),
        ("流通市值<50亿", lambda r: r["float_cap_yi"] and r["float_cap_yi"] < 50),
        ("流通市值≥100亿", lambda r: r["float_cap_yi"] and r["float_cap_yi"] >= 100),
    ]:
        sub = [r for r in ctrl if cond(r)]
        k = sum(r["doubling"] for r in sub)
        out.append(f"  {label:16s} n={len(sub):4d} 翻倍率={k / len(sub):5.2%}")

    if args.list:
        out.append("\n[事件明细]")
        for e in sorted(eps, key=lambda x: x["d0"]):
            out.append(
                f"{e['d0']} {e['sym']} {e['name']:6s} {e['ln']}板 "
                f"峰值+{e['ret'] * 100:.0f}% 翻倍{e['days_to_double']}日"
            )
    print("\n".join(out))


if __name__ == "__main__":
    main()
