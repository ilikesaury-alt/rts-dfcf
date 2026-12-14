"""等待雪球解除反爬后自动回填 K 线（旁路守卫，不挂主循环）。

每 PROBE_INTERVAL 秒探测一次握手（只看 xq_a_token，不拉 K 线）；恢复后执行
backfill_kline.py --days N。超过 MAX_WAIT 秒放弃；Ctrl+C 退出。
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TZ = dt.timezone(dt.timedelta(hours=8))


def _log(fp, msg: str) -> None:
    line = f"[{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    fp.write(line + "\n")
    fp.flush()


def _probe() -> bool:
    """握手是否拿到 xq_a_token（拿到即视为雪球恢复）。"""
    from scanner.api import make_session

    return bool(make_session().cookies.get("xq_a_token"))


def main() -> int:
    ap = argparse.ArgumentParser(description="雪球恢复后自动回填 K 线")
    ap.add_argument("--interval", type=int, default=180, help="探测间隔秒数（默认 180）")
    ap.add_argument("--max-wait", type=int, default=7200, help="最长等待秒数（默认 7200）")
    ap.add_argument("--days", type=int, default=400, help="回填天数（默认 400）")
    ap.add_argument("--log", default=str(ROOT / "logs" / "wait_backfill_kline.log"))
    args = ap.parse_args()

    log_path = pathlib.Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    deadline = time.monotonic() + args.max_wait
    try:
        with log_path.open("a", encoding="utf-8") as fp:
            _log(fp, f"=== 守卫启动：间隔 {args.interval}s / 上限 {args.max_wait}s / 回填 --days {args.days} ===")
            n = 0
            while time.monotonic() < deadline:
                n += 1
                ok = _probe()
                if ok:
                    _log(fp, f"第 {n} 次探测：雪球握手恢复（拿到 xq_a_token）")
                    break
                _log(fp, f"第 {n} 次探测：仍被拦截（无 token），{args.interval}s 后重试")
                time.sleep(args.interval)
            else:
                _log(fp, f"=== 等待超时（{args.max_wait}s），放弃回填 ===")
                return 1

            _log(fp, "=== 开始回填 ===")
            rc = subprocess.run(
                [sys.executable, str(ROOT / "backfill_kline.py"), "--days", str(args.days)],
                cwd=ROOT,
                env=env,
            ).returncode
            _log(fp, f"=== 回填结束 exit={rc} ===")
            return 0
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，守卫退出。", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
