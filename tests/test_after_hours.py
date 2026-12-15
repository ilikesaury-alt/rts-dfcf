"""盘后例行维护调度（`scanner/after_hours.py`）。

纪律：收盘后 post 补当日 / 开盘前 pre 重试，两窗口按 `date:phase` 各一次；
fail-open、后台线程不阻塞主循环。
"""

from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace

import pytest

import scanner.after_hours as ah
from scanner.config import BEIJING_TZ


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ah.reset_for_tests()
    yield
    ah.reset_for_tests()


def _now(hour=16):
    """某个交易日（周一 2026-12-14）的指定时刻。"""
    return datetime(2026, 12, 14, hour, 0, tzinfo=BEIJING_TZ)


def test_no_trigger_before_close(monkeypatch):
    """午间（11:30）虽非交易时段，但不到收盘 ⇒ 不触发。"""
    monkeypatch.setattr(ah, "now_beijing", lambda: _now(hour=11))
    monkeypatch.setattr(ah, "is_trading_time", lambda now=None: False)
    monkeypatch.setattr(ah, "_run_jobs", lambda today: None)
    ah.run_after_hours()
    assert ah._state["key"] == ""


def test_no_trigger_non_trading_day(monkeypatch):
    """非交易日不触发。"""
    monkeypatch.setattr(ah, "now_beijing", lambda: _now())
    monkeypatch.setattr(ah, "is_trading_day", lambda d: False)
    monkeypatch.setattr(ah, "is_trading_time", lambda now=None: False)
    monkeypatch.setattr(ah, "_run_jobs", lambda today: None)
    ah.run_after_hours()
    assert ah._state["key"] == ""


def test_trigger_after_close(monkeypatch):
    """交易日收盘后触发一次，后台线程跑（立即返回）。"""
    monkeypatch.setattr(ah, "now_beijing", lambda: _now(hour=16))
    monkeypatch.setattr(ah, "is_trading_time", lambda now=None: False)
    started: list[str] = []
    monkeypatch.setattr(ah, "_run_jobs", lambda today: started.append(today))
    ah.run_after_hours()
    assert ah._state["key"] == "2026-12-14:post"
    for _ in range(100):
        if started:
            break
        time.sleep(0.01)
    assert started == ["2026-12-14"]


def test_trigger_before_open_retries_previous_day(monkeypatch):
    """开盘前窗口也触发一次（post 之外的第二窗口，用于重试昨日补数失败）。"""
    monkeypatch.setattr(ah, "now_beijing", lambda: _now(hour=8))
    monkeypatch.setattr(ah, "is_trading_time", lambda now=None: False)
    started: list[str] = []
    monkeypatch.setattr(ah, "_run_jobs", lambda today: started.append(today))
    ah.run_after_hours()
    assert ah._state["key"] == "2026-12-14:pre"
    for _ in range(100):
        if started:
            break
        time.sleep(0.01)
    assert started == ["2026-12-14"]


def test_once_per_day(monkeypatch):
    """同一天重复触发只跑一次。"""
    monkeypatch.setattr(ah, "now_beijing", lambda: _now(hour=16))
    monkeypatch.setattr(ah, "is_trading_time", lambda now=None: False)
    calls: list[str] = []
    monkeypatch.setattr(ah, "_run_jobs", lambda today: calls.append(today))
    ah.run_after_hours()
    ah.run_after_hours()
    ah.run_after_hours()
    for _ in range(100):
        if calls:
            break
        time.sleep(0.01)
    assert calls == ["2026-12-14"]


def test_fail_open_one_job_failure_continues(monkeypatch):
    """单个脚本失败只告警，后续脚本照跑（fail-open）。"""
    results: list[str] = []

    def _fake_run(cmd, **kw):
        name = cmd[1]
        results.append(name)
        rc = 1 if name.endswith("backfill_kline.py") else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="bad")

    monkeypatch.setattr(ah.subprocess, "run", _fake_run)
    monkeypatch.setattr(ah, "now_beijing", lambda: _now(hour=16))
    monkeypatch.setattr(ah, "_log", lambda line: None)

    ah._run_jobs("2026-12-14")
    assert len(results) == len(ah.JOBS)  # 失败的任务没有中断后续
