"""盘后例行维护任务（主循环非交易时段自动触发，每交易日一次）。

为什么需要（2026-12-15）：一批离线旁路脚本是「每日收盘后必跑」的，漏跑会静默损坏
数据，但靠人记着手动跑反复出问题：
  · `backfill_kline.py --days 400`：主循环只定稿今日 bar、不补历史缺口；掉榜票次日
    K 线永久缺失 → 标签空洞（2026-12-08 累积 564 行，根因就是脚本从未自动跑）；
  · `scripts/mbl_backfill_pool.py --all`：启动画像池要全主板日线，本地库不补则 T-1 画像
    因补数滞后被陈旧闸剔除，「涨停前命中」失效。
统一在这里登记，主循环收盘后触发一次，脚本自身幂等（INSERT OR REPLACE / 跳过已最新），
重复跑安全。

纪律（与 unified_scanner 的其它盘后钩子同款）：
  · fail-open：单个脚本失败/超时只告警 + 记 finalize.log，不杀主循环、不影响别的任务；
  · 后台线程执行：补数耗时数分钟，不能让主循环在非交易时段干等（开盘前要能响应）；
  · 每交易日一次：进程内日期标记；同一天重复触发直接跳过；
  · 只读库 + 写历史 bar（`date <= latest_closed_trading_day()`），与交易时段对今日
    bar 的定稿写入不冲突；
  · 双窗口：交易日收盘后（post）补当日，次日开盘前（pre）重试昨日补数失败。
    `mbl_backfill_pool` 只在 post 跑：pre 窗口全主板补数实测 650s，开盘瞬间
    抢主循环写库/网络（2026-12-21），而 post 失败次日收盘还会再补。
    失败子进程的完整 stdout/stderr 落 `logs/after_hours_<name>.log`，
    finalize.log 只留摘要（此前只留末行，进程被杀时输出全丢，无法定位）。
    两窗口按 `date:phase` 各跑一次。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from scanner.config import AFTERNOON_END, LOG_DIR, MORNING_START, now_beijing
from scanner.trading_session import is_trading_day, is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

#: 盘后任务清单：(名字, 相对仓库根的脚本路径, 参数, 超时秒)。新增例行脚本在这里加一行。
JOBS: tuple[tuple[str, str, list[str], int], ...] = (
    ("backfill_kline", "backfill_kline.py", ["--days", "400", "--quiet"], 1800),
    ("mbl_backfill_pool", "scripts/mbl_backfill_pool.py", ["--all", "--workers", "12"], 1800),
)

_state: dict[str, Any] = {"key": "", "running": False}
_lock = threading.Lock()
#: 该任务只在收盘后窗口跑；开盘前全量补数会拖慢首轮数据（2026-12-21 实测 650s）。
_POST_ONLY_JOB = "mbl_backfill_pool"


def _dump_failure(name: str, started: Any, output: str) -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(Path(LOG_DIR) / f"after_hours_{name}.log", "a", encoding="utf-8") as f:
            f.write(f"\n=== {started.isoformat()} ===\n{output}\n")
    except OSError:
        pass


def _log(line: str) -> None:
    """告警/完成写 finalize.log（与定稿、指纹校验同一审计日志）。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "finalize.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _run_jobs(today: str, phase: str = "post") -> None:
    """后台线程：逐个跑 JOBS，单任务失败只告警，全部完成清 running。"""
    try:
        for name, rel, extra, timeout in JOBS:
            started = now_beijing()
            if name == _POST_ONLY_JOB and phase == "pre":
                continue
            cmd = [sys.executable, str(ROOT / rel), *extra]
            full_output = ""
            try:
                proc = subprocess.run(  # noqa: S603 - cmd 由硬编码 JOBS 构造，无外部输入
                    cmd,
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                )
                ok = proc.returncode == 0
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                tail = detail[-1] if detail else ""
                full_output = (
                    f"returncode={proc.returncode}\n--- stdout ---\n{proc.stdout or ''}"
                    f"\n--- stderr ---\n{proc.stderr or ''}"
                )
            except subprocess.TimeoutExpired:
                ok, tail = False, f"超时 {timeout}s"
                full_output = tail
            except EXTERNAL_FAILURES as e:
                ok, tail = False, f"{type(e).__name__}: {e}"
                full_output = tail
            elapsed = (now_beijing() - started).total_seconds()
            status = "OK" if ok else "FAILED"
            line = f"{today} {started.strftime('%H:%M:%S')} after_hours[{name}] {status} {elapsed:.0f}s {tail[:120]}"
            print(f"\r  [盘后维护] {name} {status} ({elapsed:.0f}s)  ", flush=True)
            _log(line)
            if not ok:
                _dump_failure(name, started, full_output)
    finally:
        with _lock:
            _state["running"] = False


def _phase(now: Any) -> str | None:
    """触发窗口：交易日收盘后 post / 开盘前 pre；其余（含午间）不触发。"""
    if not is_trading_day(now.date()) or is_trading_time(now):
        return None
    t = now.time()
    if t >= AFTERNOON_END:
        return "post"
    if t < MORNING_START:
        return "pre"
    return None


def run_after_hours() -> None:
    """主循环非交易时段钩子：收盘后补当日 / 开盘前重试，各触发一次，立即返回（后台线程跑）。"""
    now = now_beijing()
    phase = _phase(now)
    if phase is None:
        return
    today = now.date().isoformat()
    key = f"{today}:{phase}"
    with _lock:
        if _state["key"] == key or _state["running"]:
            return
        _state.update({"key": key, "running": True})
    thread = threading.Thread(target=_run_jobs, args=(today, phase), name="after-hours", daemon=True)
    thread.start()


def reset_for_tests() -> None:
    with _lock:
        _state.update({"key": "", "running": False})


__all__ = ["JOBS", "run_after_hours", "reset_for_tests"]
