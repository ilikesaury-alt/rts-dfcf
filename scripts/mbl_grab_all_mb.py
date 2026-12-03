"""研究脚本（非生产）：补齐 10/13-11/12 缺口 —— 全市场主板日线自算涨停。

背景：本地 market_extra_cache 的取数域自 2026-10-16 起只剩创业板 ⇒
10/13-11/12 的主板连板样本全缺。而东财涨停池只保留最近 15 个交易日。

方案：直接抓**全部主板票**的雪球日线（400 天），自算涨停/连板。
雪球批量报价接口可拿全市场代码表（逐页），随后逐票取 K 线。

复用 session ⇒ 约 0.2s/票。主板约 3000 只 ⇒ 约 10 分钟。
输出 scripts/data/mbl_kline_all_mb.json（symbol -> bars）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.api import fetch_kline, make_session  # noqa: E402
from scanner.net import EASTMONEY_HEADERS  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
OUT = DATA / "mbl_kline_all_mb.json"
CLIST = "https://push2delay.eastmoney.com/api/qt/clist/get"
FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
MAIN_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")
DAYS = 400
SAVE_EVERY = 100


def fetch_universe() -> list[tuple[str, str]]:
    """主板代码表。

    优先用东财 clist（权威、含新上市）；失败则退回本地 market_extra_cache 里
    出现过的全部主板代码（8/28-10/15 曾覆盖全市场 5300 标的，含 3198 只主板）。
    """
    out: list[tuple[str, str]] = []
    for pn in range(1, 40):
        s = requests.Session()
        s.trust_env = False
        try:
            r = s.get(CLIST, params={
                "pn": pn, "pz": 200, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                "fid": "f3", "fs": FS, "fields": "f12,f14",
            }, headers=EASTMONEY_HEADERS, timeout=20)
            r.encoding = "utf-8"
            data = (r.json() or {}).get("data") or {}
            diff = data.get("diff") or []
            if not diff:
                break
            for row in diff:
                code = str(row.get("f12") or "")
                name = str(row.get("f14") or "")
                if code.startswith(MAIN_PREFIXES) and "ST" not in name.upper():
                    out.append((code, name))
            total = int(data.get("total") or 0)
            if len(diff) and pn * 200 >= total:
                break
            time.sleep(0.2)
        except Exception as e:  # noqa: BLE001
            print(f"  universe page {pn} 失败: {type(e).__name__}", flush=True)
            break
    if len(out) >= 2000:
        return out
    # 退回本地代码表
    import sqlite3
    conn = sqlite3.connect(ROOT / "scanner.db")
    rows = conn.execute(
        "SELECT DISTINCT symbol, payload_json FROM market_extra_cache "
        "WHERE data_type='fund_flow'"
    ).fetchall()
    local: dict[str, str] = {}
    for sym, payload in rows:
        code = sym[-6:]
        if not code.startswith(MAIN_PREFIXES):
            continue
        name = str(json.loads(payload).get("name") or "")
        if "ST" in name.upper():
            continue
        local[code] = name
    print(f"  退回本地代码表：{len(local)} 只", flush=True)
    return sorted(local.items())


def main() -> None:
    universe = fetch_universe()
    print(f"主板票 {len(universe)} 只", flush=True)
    cache = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    todo = [c for c, _ in universe if c not in cache]
    print(f"已有 {len(cache)}，待抓 {len(todo)}", flush=True)

    session = make_session()
    t0 = time.time()
    ok = fail = 0
    for i, code in enumerate(todo, 1):
        sym = ("SH" if code[0] == "6" else "SZ") + code
        rows = None
        for _ in range(2):
            try:
                bars = fetch_kline(session, sym, DAYS)
            except Exception:  # noqa: BLE001
                bars = None
            if bars:
                rows = [{"date": b["date"], "o": b["open"], "h": b["high"], "l": b["low"],
                         "c": b["close"], "v": b["volume"], "pct": b["percent"]}
                        for b in bars]
                break
            time.sleep(0.3)
        if rows:
            cache[sym] = rows
            ok += 1
        else:
            fail += 1
        if i % SAVE_EVERY == 0:
            OUT.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            el = time.time() - t0
            print(f"  {i}/{len(todo)} ok={ok} fail={fail} {el:.0f}s "
                  f"({el/i:.2f}s/票)", flush=True)
    OUT.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    print(f"done ok={ok} fail={fail} total={len(cache)}", flush=True)


if __name__ == "__main__":
    main()
