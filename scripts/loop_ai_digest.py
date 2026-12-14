"""旁路循环执行 ai_digest（不挂主循环）。

用法：
    python scripts/loop_ai_digest.py                       # 默认 --source cs-terminal
    python scripts/loop_ai_digest.py -- --source mbl --brief
    python scripts/loop_ai_digest.py --interval 600 -- --mode analyze --source print

`--` 之后的全部参数原样转发给 ai_digest；每轮跑完后等待 INTERVAL 秒，
非 0 退出只记日志、不中断；Ctrl+C 优雅退出。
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
TZ = dt.timezone(dt.timedelta(hours=8))

EXIT_MEANING = {
    0: "OK",
    1: "未配置凭据",
    2: "上游失败",
    3: "触红线",
    4: "读库失败",
    5: "幻觉巡检发现编造数字",
}


def _now() -> str:
    return dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def _log(fp, msg: str) -> None:
    line = f"[{_now()}] {msg}"
    print(line, flush=True)
    fp.write(line + "\n")
    fp.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="循环执行 ai_digest（旁路）；`--` 后参数原样转发")
    ap.add_argument("--interval", type=int, default=300, help="两轮之间的等待秒数（默认 300）")
    ap.add_argument("--max-rounds", type=int, default=0, help="最多跑几轮（0=无限，默认）")
    ap.add_argument("--log", default=str(ROOT / "logs" / "loop_ai_digest.log"), help="日志文件路径")

    # `--` 之后的参数原样转发；未指定则用 cs-terminal
    argv = sys.argv[1:]
    sep = argv.index("--") if "--" in argv else len(argv)
    digest_args = argv[sep + 1:] if sep < len(argv) else ["--source", "cs-terminal"]
    args = ap.parse_args(argv[:sep])

    log_path = pathlib.Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [sys.executable, "-m", "scanner.ai_digest", *digest_args]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    rnd = 0
    try:
        with log_path.open("a", encoding="utf-8") as fp:
            _log(fp, f"=== 启动：{' '.join(cmd)} | 间隔 {args.interval}s | 上限 {args.max_rounds or '无限'}轮 ===")
            while args.max_rounds <= 0 or rnd < args.max_rounds:
                rnd += 1
                _log(fp, f"--- 第 {rnd} 轮开始 ---")
                started = time.monotonic()
                rc = subprocess.run(cmd, cwd=ROOT, env=env).returncode
                secs = time.monotonic() - started
                _log(fp, f"--- 第 {rnd} 轮结束 exit={rc}({EXIT_MEANING.get(rc, '未知')}) 耗时={secs:.0f}s ---")
                if args.max_rounds > 0 and rnd >= args.max_rounds:
                    break
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，退出循环。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
