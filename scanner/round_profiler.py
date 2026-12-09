"""主循环单轮分阶段计时（纯观测，零业务副作用）。

目的：定位「一轮 ~10s 花在哪」。生产主循环串了十几个网络取数阶段，
静态阅读无法判断真实耗时分布，本模块在关键点打点，轮末落一行 JSONL。

开关：`RTS_ROUND_PROFILE=1`。默认关闭——关闭时所有方法都是 no-op，
不读环境变量以外的任何状态、不碰 DB、不碰 stdout，零开销。

输出：`<LOG_DIR>/round_profile.jsonl`，每行一轮：
    {"ts": "...", "total_ms": 9800, "stages": {"biaosheng": 320, "scan_with_raw": 4200, ...}}

⚠ 只观测不改口径：调用方插入 `mark()` 不改变任何取数/落库/展示行为。
⚠ 线程安全：主循环是单线程打点；scan_with_raw 内部阶段也在主线程。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import TextIO

from scanner.config import LOG_DIR, now_beijing

_PROFILE_FILE = Path(LOG_DIR) / "round_profile.jsonl"


class RoundProfiler:
    """单轮计时器。enabled=False 时 mark/finish 均为 no-op。"""

    def __init__(self, *, enabled: bool) -> None:
        self.enabled = enabled
        self._t0 = 0.0
        self._last = 0.0
        self._stages: dict[str, float] = {}
        self._fp: TextIO | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if not self.enabled:
            return
        self._t0 = time.monotonic()
        self._last = self._t0
        self._stages = {}
        set_active(self)

    def mark(self, stage: str) -> None:
        """记录从上一个 mark/start 到现在的耗时（毫秒），键为 stage。"""
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            self._stages[stage] = round((now - self._last) * 1000, 1)
            self._last = now

    def finish(self) -> None:
        """轮末落一行 JSONL 并关闭本轮。异常一律吞掉（观测件不得影响主循环）。"""
        if not self.enabled:
            return
        try:
            total = round((time.monotonic() - self._t0) * 1000, 1)
            payload = {
                "ts": now_beijing().isoformat(),
                "total_ms": total,
                "stages": dict(self._stages),
            }
            line = json.dumps(payload, ensure_ascii=False)
            Path(_PROFILE_FILE).parent.mkdir(parents=True, exist_ok=True)
            with open(_PROFILE_FILE, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except OSError:
            pass
        finally:
            self._stages = {}
            set_active(None)


def profiler_enabled() -> bool:
    """是否开启分阶段计时。显式 RTS_ROUND_PROFILE=1 才开。"""
    return os.environ.get("RTS_ROUND_PROFILE", "0") == "1"


# 进程内活跃 profiler：主循环 start 时挂载，orchestrator 等深层模块通过
# stage() 打细粒度点，无需改任何函数签名。默认 None（未开启时零开销）。
_active: RoundProfiler | None = None


def set_active(prof: RoundProfiler | None) -> None:
    global _active
    _active = prof


def stage(name: str) -> None:
    """深层模块细分打点；未开启时直接返回。"""
    prof = _active
    if prof is not None:
        prof.mark(name)
