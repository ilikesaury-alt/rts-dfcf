"""研究脚本（非生产）：批量抓雪球日线 —— 复用 session + 增量落盘。

要点：
  · 一个 session 复用于多票（雪球 token 握手一次即可），避免每票重连 ~9s；
  · 每 N 只落盘一次，进程被杀也不丢已抓数据；
  · 失败重试 2 次。

输出 scripts/data/mbl_kline.json（增量合并）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scanner.api import fetch_kline, make_session  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
OUT = DATA / "mbl_kline.json"
DAYS = 400
SAVE_EVERY = 25


def main() -> None:
    unified = json.loads((DATA / "mbl_unified.json").read_text(encoding="utf-8"))
    need = sorted({r["symbol"] for r in unified["pos"] + unified["neg"]})
    cache = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    todo = [s for s in need if s not in cache]
    print(f"需 {len(need)} 只，已有 {len(need) - len(todo)}，待抓 {len(todo)}", flush=True)

    session = make_session()
    t0 = time.time()
    ok = 0
    fail = 0
    for i, sym in enumerate(todo, 1):
        rows = None
        for attempt in range(2):
            try:
                bars = fetch_kline(session, sym, DAYS)
            except Exception:  # noqa: BLE001
                bars = None
            if bars:
                rows = [
                    {"date": b["date"], "o": b["open"], "h": b["high"], "l": b["low"],
                     "c": b["close"], "v": b["volume"], "pct": b["percent"]}
                    for b in bars
                ]
                break
            time.sleep(0.5)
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
    print(f"done ok={ok} fail={fail} total={len(cache)} "
          f"in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
