"""盘后例行维护任务（主循环非交易时段自动触发，每交易日一次）。

为什么需要（2026-12-15）：一批离线旁路脚本是「每日收盘后必跑」的，漏跑会静默损坏
数据，但靠人记着手动跑反复出问题：
  · `backfill_kline.py --days 400`：主循环只定稿今日 bar、不补历史缺口；掉榜票次日
    K 线永久缺失 → 标签空洞（2026-12-08 累积 564 行，根因就是脚本从未自动跑）；
  · `scripts/mbl_backfill_pool.py --all`：洗盘池要全主板日线，本地库不补则判据①
    因补数滞后被陈旧闸剔除，「涨停前命中」失效。
统一在这里登记，主循环收盘后触发一次，脚本自身幂等（INSERT OR REPLACE / 跳过已最新），
重复跑安全。

纪律（与 unified_scanner 的其它盘后钩子同款）：
  · fail-open：单个脚本失败/超时只告警 + 记 finalize.log，不杀主循环、不影响别的任务；
  · 后台线程执行：补数耗时数分钟，不能让主循环在非交易时段干等（开盘前要能响应）；
  · 每交易日一次：进程内日期标记；同一天重复触发直接跳过；
  · 只读库 + 写历史 bar（date < today），与交易时段对今日 bar 的定稿写入不冲突。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from scanner.config import LOG_DIR, now_beijing
from scanner.trading_session import is_trading_day, is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

#: 盘后任务清单：(名字, 相对仓库根的脚本路径, 参数, 超时秒)。新增例行脚本在这里加一行。
JOBS: tuple[tuple[str, str, list[str], int], ...] = (
    ("backfill_kline", "backfill_kline.py", ["--days", "400", "--quiet"], 1800),
    ("mbl_backfill_pool", "scripts/mbl_backfill_pool.py", ["--all", "--workers", "12"], 1800),
)

_state: dict[str, Any] = {"date": "", "running": False}
_lock = threading.Lock()


def _log(line: str) -> None:
    """告警/完成写 finalize.log（与定稿、指纹校验同一审计日志）。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "finalize.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _run_jobs(today: str) -> None:
    """后台线程：逐个跑 JOBS，单任务失败只告警，全部完成清 running。"""
    try:
        for name, rel, extra, timeout in JOBS:
            cmd = [sys.executable, str(ROOT / rel), *extra]
            started = now_beijing()
            try:
                proc = subprocess.run(  # noqa: S603 - cmd 由硬编码 JOBS 构造，无外部输入
                    cmd, cwd=ROOT, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout,
                )
                ok = proc.returncode == 0
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                tail = detail[-1] if detail else ""
            except subprocess.TimeoutExpired:
                ok, tail = False, f"超时 {timeout}s"
            except EXTERNAL_FAILURES as e:
                ok, tail = False, f"{type(e).__name__}: {e}"
            elapsed = (now_beijing() - started).total_seconds()
            status = "OK" if ok else "FAILED"
            line = f"{today} {started.strftime('%H:%M:%S')} after_hours[{name}] {status} {elapsed:.0f}s {tail[:120]}"
            print(f"\r  [盘后维护] {name} {status} ({elapsed:.0f}s)  ", flush=True)
            _log(line)
    finally:
        with _lock:
            _state["running"] = False


def run_after_hours() -> None:
    """主循环非交易时段钩子：每个交易日收盘后触发一次，立即返回（后台线程跑）。

    触发窗口 = 交易日 && 已过收盘时间（AFTERNOON_END）&& 非交易时段。开盘前/午间
    不算「盘后」，跳过（与 `_persist_ranking_snapshot_once` 同款判断）。
    """
    now = now_beijing()
    today = now.date().isoformat()
    if not is_trading_day(now.date()) or is_trading_time(now):
        return
    from scanner.config import AFTERNOON_END
    if now.time() < AFTERNOON_END:
        return
    with _lock:
        if _state["date"] == today:
            return
        if _state["running"]:
            return
        _state.update({"date": today, "running": True})
    thread = threading.Thread(target=_run_jobs, args=(today,), name="after-hours", daemon=True)
    thread.start()


def reset_for_tests() -> None:
    with _lock:
        _state.update({"date": "", "running": False})


__all__ = ["JOBS", "run_after_hours", "reset_for_tests"]
