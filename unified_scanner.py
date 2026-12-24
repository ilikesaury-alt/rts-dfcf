"""
雪球飙升榜扫描器

雪球为主数据源。

长跑健壮性（P-robust）：
  - 主循环整个迭代体被 try/except 保护，任何意外异常（含非交易时段等待分支、
    倒计时打印）都打印告警并自动续跑，不杀进程
  - 每轮 DB 健康检查 + 连接自愈（失败重建）
  - 输出管道/终端异常时 stdout 降级到 devnull，不崩溃
"""

import contextlib
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

# `.env` 的位置：默认走 python-dotenv 自己的向上查找（开发态 = 仓库根那个）。
# `RTS_ENV_FILE` 显式指定 —— 桌面版打包态需要它：`.env` **不进包**（密钥不该躺在
# 安装目录里，且安装目录会被升级覆盖），改指用户目录下那份。
_ENV_FILE = os.environ.get("RTS_ENV_FILE")
if _ENV_FILE:
    load_dotenv(_ENV_FILE)
else:
    load_dotenv()  # 从 .env 加载环境变量（飞书 webhook 等）

from scanner import after_hours, crosssection, main_force_watch, mainboard_launch_watch
from scanner.announcement_prefetch import request_prefetch
from scanner.api import begin_quote_round, end_quote_round
from scanner.backtest import backfill_outcomes
from scanner.config import (
    AFTERNOON_END,
    DB_PATH,
    FEISHU_ENABLED,
    FEISHU_SOURCE,
    HIST_DISPLAY_TOP,
    HIST_WATCH_ENABLED,
    HOT_DISPLAY_TOP,
    HOT_WATCH_ENABLED,
    KLINE_FETCH_DAYS,
    KLINE_FETCH_DEADLINE,
    LOCAL_PANEL_PORT,
    LOG_DIR,
    NEW_FACE_LOOKBACK_DAYS,
    OFFBOARD_DISPLAY_TOP,
    OFFBOARD_WATCH_ENABLED,
    ONBOARD_ANOMALY_ENABLED,
    ONBOARD_DISPLAY_TOP,
    REFRESH_INTERVAL,
    now_beijing,
)
from scanner.data_health import check_kline_fingerprint
from scanner.data_source import get_adapter
from scanner.database import (
    get_today_recommendations,
    init_db,
    mark_reversed_recommendations,
    record_leaderboard_log,
    save_kline_to_db,
    save_recommendations,
)
from scanner.db.batch_conn import begin_round_batch, end_round_batch
from scanner.display import display
from scanner.feishu import crosssection_has_content, push_feishu
from scanner.fundamentals import start_fund_risk_warmup
from scanner.historical_watch import run_historical_watch
from scanner.hot_watch import run_hot_watch
from scanner.log_utils import log_results
from scanner.models import RecommendationRow
from scanner.offboard_watch import run_offboard_watch
from scanner.onboard_anomaly import run_onboard_anomaly
from scanner.orchestrator import scan_with_raw
from scanner.panel_md import save_panel_round
from scanner.ranking_snapshot import persist_ranking_snapshot
from scanner.round_profiler import RoundProfiler, profiler_enabled
from scanner.single_instance import SingleInstanceError, SingleInstanceLock, stop_existing_scanners
from scanner.terminal_copy import capture_stdout, hotkey_hint, install_hotkey
from scanner.trading_session import (
    is_trading_day,
    is_trading_time,
    next_session_label,
    seconds_until_next_session,
)
from scanner.utils import EXTERNAL_FAILURES, clear_screen
from scanner.volume_bias import _UNSET as _BIAS_UNSET_FROM_MAIN  # noqa: PLC2701 - 哨兵必须与 volume_bias 同一个对象

# 观察层等 fail-open 旁路统一用 logger.warning（带异常类型名）；无 handler 时
# logging.lastResort 打到 stderr，控制台可见且不污染 capture_stdout 采集的面板原文。
logger = logging.getLogger("unified_scanner")

if sys.platform == "win32":
    # sys.stdout 的静态类型是 TextIO（无 reconfigure 属性）；运行时的 TextIOWrapper
    # 才有（CPython 3.7+）。用 getattr 取值，同时满足类型检查与非控制台场景
    # （重定向/pty 下可能没有该属性，静默跳过即可）。
    _reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(_reconfigure):
        _reconfigure(encoding="utf-8")


_SOURCE_LABELS = {
    "xueqiu": "雪球",
}

_STDOUT_SILENCED = False


def _silence_stdout():
    """输出管道关闭/磁盘满等 OSError 后把 stdout 降级到 devnull（只降级一次）。"""
    global _STDOUT_SILENCED
    if _STDOUT_SILENCED:
        return
    _STDOUT_SILENCED = True
    # open(..., encoding=...) 已返回 TextIOWrapper，不可再包一层（write 会收到 bytes）
    # 注意：不关闭旧 stdout——pytest 等工具可能持有其引用
    # （句柄需长期存活并赋给 sys.stdout，故不能用 with 管理文件对象）
    with contextlib.suppress(OSError):  # 静音失败无补救手段；仅捕获 I/O 异常
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def _log_exception(message: str, exc: BaseException | None = None):
    """异常详情追加到 logs/scanner_error.log，供长跑后排查（控制台可能被清屏）。"""
    try:
        import traceback

        os.makedirs(LOG_DIR, exist_ok=True)
        log_path = os.path.join(LOG_DIR, "scanner_error.log")
        # 防止日志无限增长：超过 5MB 时截断保留最后 1MB
        try:
            if os.path.exists(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
                with open(log_path, "r", encoding="utf-8") as f:
                    content = f.read()
                # 保留最后 1MB
                keep = content[-1024 * 1024 :]
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write(keep)
        except OSError:
            pass  # 日志轮转失败不应阻断异常记录本身
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n[{now_beijing().strftime('%Y-%m-%d %H:%M:%S')}] {message}")
            if exc is not None:
                f.write("\n" + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except OSError:
        pass  # 本函数即异常兜底路径，落盘失败不能再抛


def _ensure_conn(conn):
    """DB 健康检查：SELECT 1 失败则重建连接，实现 SQLite 锁死/连接损坏自愈。

    2026-09-11 补强：原仅 `SELECT 1`，无法发现「上轮异常残留未提交事务」——
    此时 SELECT 正常但后续写操作会持续抛 "database is locked"（自愈永不触发）。
    现在额外做一次 rollback 清理残留事务（无事务时是无害 no-op，不改变只读语义）。
    """
    try:
        conn.execute("SELECT 1")
        # 清理可能的残留未提交事务：无未提交事务时为 no-op，安全。
        # 失败（如 WAL 锁死）同样走重连分支——这正是需要自愈的场景。
        conn.rollback()
        return conn
    except sqlite3.Error:
        # 关闭失败无害，下一步即重建连接
        with contextlib.suppress(sqlite3.Error):
            conn.close()
        print("  [!] 数据库连接异常，已重建")
        return init_db()


# 收盘定稿标记：记录已完成「今日 bar → 最终收盘 bar」覆盖的日期，防止重复拉取。
_finalize_date: str | None = None


def _finalize_today_klines(conn, adapter) -> None:
    """收盘后自动定稿今日 K 线（每个交易日只执行一次，fail-open）。

    盘中扫描把「未收盘的今日 bar」（盘中价 + 部分量能）写入 daily_kline，若收盘后
    无定稿覆盖，残留 bar 永久留在库里——次日复盘/回测/个股报告读到错误收盘价
    （2026-08-18 拓斯达案例：盘中 36.27 残留，真实收盘 37.90，DB 一度显示 -3.36%）。
    backfill_kline.py 收盘后手动跑也能兜底，这里在主循环非交易时段自动做一次。
    """
    global _finalize_date
    now = now_beijing()
    today = now.date()
    if _finalize_date == today.isoformat():
        return
    if not is_trading_day(today) or is_trading_time(now):
        return
    if now.time() < AFTERNOON_END:
        return  # 开盘前/午间不算收盘后，跳过
    # 等数据源完成收盘结算（一般 15:00 即定稿，留 2 分钟余量防尾盘最后一笔延迟）
    target = datetime.combine(today, AFTERNOON_END, tzinfo=now.tzinfo) + timedelta(minutes=2)
    remaining = (target - now).total_seconds()
    if remaining > 0:
        print(f"\r  🌙 非交易时段 | 等待收盘定稿 ({remaining:.0f}s)  ", end="", flush=True)
        time.sleep(min(remaining, 120))
    # 只取「盘中未定稿」的今日 bar（finalized=0）：定稿成功的票写回后 finalized=1，
    # 下一轮循环天然只补剩余票 —— deadline 截断导致的半成品因此可续传，不需要
    # 额外的进程内状态。（迁移前写入的历史行 finalized 默认 1，不会被重复定稿。）
    symbols = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT symbol FROM daily_kline WHERE date=? AND COALESCE(finalized, 0) = 0",
            (today.isoformat(),),
        ).fetchall()
    ]
    if not symbols:
        return
    # 定稿前快照：记录今日 bar 现有收盘价，定稿后统计「修正」数（与盘中残留不同的票数），
    # 写入 logs/finalize.log 供审计——某日修正数异常大 = 盘中残留集中（数据源/机制异常信号）。
    old_closes = {
        r[0]: r[1]
        for r in conn.execute("SELECT symbol, close FROM daily_kline WHERE date=?", (today.isoformat(),)).fetchall()
    }
    deadline = now_beijing().timestamp() + KLINE_FETCH_DEADLINE
    refreshed = 0
    corrected = 0
    attempted = 0
    for sym in symbols:
        if now_beijing().timestamp() >= deadline:
            break
        attempted += 1
        try:
            kline = adapter.fetch_kline(sym, KLINE_FETCH_DAYS)
            if kline:
                today_bars = [k for k in kline if k["date"] == today.isoformat()]
                if today_bars:
                    save_kline_to_db(conn, sym, today_bars)
                    refreshed += 1
                    new_close = today_bars[-1]["close"]
                    if old_closes.get(sym) is not None and abs(old_closes[sym] - new_close) > 0.011:
                        corrected += 1
        except EXTERNAL_FAILURES:
            continue  # fail-open：单只失败跳过，backfill_kline 手动兜底
        except Exception as e:
            # 兜底：第三方行情库（akshare/pywencai）可能抛任意类型的异常，不能因为
            # 未纳入 EXTERNAL_FAILURES 就中断整个定稿流程。但也不静默吞掉——
            # 打印类型+信息，便于区分「外部依赖抖动」与「我们的代码 bug」。
            print(f"  [!] 刷新K线异常 {sym}: {type(e).__name__}: {e}")
            continue
    # pending = 被 deadline 截断、本轮根本没尝试的票数（非拉取失败数）。
    pending = len(symbols) - attempted
    line = (
        f"{today.isoformat()} {now_beijing().strftime('%H:%M:%S')} "
        f"refreshed={refreshed}/{len(symbols)} corrected={corrected} pending={pending}"
    )
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "finalize.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    # 全部工作完成后才标记当日已定稿：此前置位若中途抛异常（如 DB 锁/`conn.execute`
    # 未包 try），当日会被误标为已定稿而实际零写入，且进程不重启不再重试。
    # 2026-08-30 追加：pending>0（deadline 截断）时同样不置位——实测单日待定稿
    # 140 只，串行拉取撞上 KLINE_FETCH_DEADLINE=45s 是常态，无条件置位会让剩余
    # 票的盘中残留 bar 当天永不再试（拓斯达同族污染）。截断票保持 finalized=0，
    # 下轮循环自动续传。单只拉取失败（已计入 attempted）不阻置位：失败票由
    # backfill_kline 手动兜底，且 finalized 仍为 0，data_health 计数可见。
    if pending == 0:
        _finalize_date = today.isoformat()
    tail = f"（修正 {corrected} 只）" + (f"，剩余 {pending} 只下轮续传" if pending else "")
    print(f"\r  [收盘定稿] 覆盖 {refreshed}/{len(symbols)} 只今日K线为最终收盘价{tail}  ", flush=True)


# 复权指纹校验标记：记录当日已完成的 kline_fingerprint 比对（每交易日一次）。
_drift_checked_date: str | None = None


def _check_kline_fingerprint_once(conn) -> None:
    """收盘后校验 daily_kline 锚定窗口价格指纹（M1.2，每交易日一次，fail-open）。

    前复权（qfq）价会被除权事件静默重算全部历史 → 回测/rescore 跨期不可复现。
    首次运行自动锚定窗口；漂移时告警 + 写 finalize.log（同一变更只告警一次）。
    任何异常只告警不阻断（与 _finalize_today_klines 同纪律）。
    """
    global _drift_checked_date
    now = now_beijing()
    today = now.date().isoformat()
    if _drift_checked_date == today:
        return
    if not is_trading_day(now.date()):
        return
    try:
        line = check_kline_fingerprint(conn)
        _drift_checked_date = today
    except EXTERNAL_FAILURES as e:
        print(f"\r  [!] 复权指纹校验失败（明日重试）: {e}  ", end="", flush=True)
        return
    if line:
        print(f"\r  {line}  ", flush=True)
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(os.path.join(LOG_DIR, "finalize.log"), "a", encoding="utf-8") as f:
                f.write(f"{today} {now.strftime('%H:%M:%S')} {line}\n")
        except OSError:
            pass  # 日志落盘失败不阻断（控制台已可见）


# 档位快照落库标记：记录已完成当日 ranking_snapshot 写入的日期（每交易日一次）。
_snapshot_done_date: str | None = None


def _persist_ranking_snapshot_once(conn) -> None:
    """收盘后写当日综合排序档位快照（每交易日一次，fail-open）。

    在 _finalize_today_klines 之后调用（K 线定稿先落，快照回放用的 accum 口径
    才是收盘定稿值）。任何异常只告警 + 记 finalize.log，不杀主循环——快照缺失
    的日期由消费端回退现算兜底。
    """
    global _snapshot_done_date
    now = now_beijing()
    today = now.date().isoformat()
    if _snapshot_done_date == today:
        return
    if not is_trading_day(now.date()) or is_trading_time(now):
        return
    if now.time() < AFTERNOON_END:
        return  # 开盘前/午间不算收盘后，跳过
    try:
        n = persist_ranking_snapshot(conn, today)
        _snapshot_done_date = today
        line = f"{today} {now.strftime('%H:%M:%S')} ranking_snapshot rows={n}"
        print(f"\r  [档位快照] 落库 {n} 行  ", flush=True)
    except Exception as e:
        line = f"{today} {now.strftime('%H:%M:%S')} ranking_snapshot FAILED: {e}"
        print(f"\r  [!] 档位快照落库失败（消费端将回退现算）: {e}  ", flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "finalize.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _new_rec_symbols(today_syms: set[str], prev_syms: set[str], prev_date: str, today: str) -> set[str]:
    """本轮**新进入**今日推荐池的票集 —— v1 主表「新票优先」第 1 排序键的输入。

    纯函数（抽出来是为了可单测：这段逻辑原先内联在主循环里，而主循环无法单测）。

    为什么用**集合差集**而不是 recommendations.time / first_time：后者在
    dal.save_recommendations 的 UPDATE 分支里被「分数提高」覆盖，故 MIN(time) 的真实
    语义是「最后一次提分时刻」而非首次出现 —— 实测最新交易日 129 行 / 58 个写入时刻、
    每轮 1~3 行，拿时间戳判「新票」会把这批「老票提分」全部误标。

    四种状态（见 tests/test_new_entry_symbols.py）：
      - 无基线（prev_date != today，含本进程首轮与跨交易日首轮）→ 空集。
        「全部都是新的」是平凡事实，全表打「新」等于零信息；且推荐池按 date 重置，
        不清空上一交易日的快照会让「昨日也推荐过」的票在今日首轮被判成「不是新票」。
      - 取数失败（today_syms 空）→ 空集。⚠ 调用方**不得**用空集覆盖快照，
        否则下一轮会把全部票误判为新票（覆盖动作由调用方条件化，不在本函数内）。
      - 跨交易日 + 有票 → 空集（同第 1 条：无同日基线）。
      - 同日续轮 → today_syms - prev_syms。
    """
    if not today_syms or prev_date != today:
        return set()
    return today_syms - prev_syms


def _panel_enabled(flag_off: bool) -> tuple[bool, str, str]:
    """面板上报开关判定（design §3.1 三开关，**勿新增第四个**）。

    返回 `(enabled, url, secret)`。`enabled=False` 时调用方**不得 import** 本模块 ——
    验收 1「未配置时行为与当前版本一致、无新依赖」就靠这一条。

    | 开关 | 语义 | 优先级 |
    |---|---|---|
    | `--no-panel` | 命令行关闭 | 最高 |
    | `RTS_PANEL=0` | 即使配了 URL 也关闭 | 次之 |
    | `RTS_PANEL_URL`/`RTS_PANEL_SECRET` 未配置 | 静默不启动 | 最低 |
    """
    if flag_off:
        return False, "", ""
    if os.environ.get("RTS_PANEL", "1").strip() in ("0", "false", "False", "no", "off"):
        return False, "", ""
    url = (os.environ.get("RTS_PANEL_URL") or "").strip()
    secret = (os.environ.get("RTS_PANEL_SECRET") or "").strip()
    if not url or not secret:
        return False, "", ""
    return True, url, secret


def _local_panel_enabled() -> tuple[bool, int]:
    """桌面版**本地看板**开关（Issue A，2026-10-19）。返回 `(enabled, port)`。

    | 开关 | 语义 |
    |---|---|
    | `RTS_LOCAL_PANEL` | **缺省即关**（`0`/空/其他 → 关）：关闭时行为与改前**逐字节相同**，连模块都不导入 |
    | `RTS_LOCAL_PANEL_PORT` | 端口覆盖（默认 `config.LOCAL_PANEL_PORT`）；非法/越界值回退默认 |

    ⚠ 与 `_panel_enabled`（云端上报 `RTS_PANEL`）是**两个独立开关**（design D3）：
    可并存（既推云端又本地 serve），也可互斥。桌面版由 Electron 注入 `=1`；
    既有云端面板用户不设置本开关 ⇒ 零影响。

    ⚠ **不做 CLI 参数**（design §6.3 明文：开关与 CLI 无关）—— `unified_scanner.py`
    的 `--no-panel` 只关云端上报，**不得**顺手把本地看板一起关掉。
    """
    raw = (os.environ.get("RTS_LOCAL_PANEL") or "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        return False, LOCAL_PANEL_PORT
    port = LOCAL_PANEL_PORT
    try:
        candidate = int((os.environ.get("RTS_LOCAL_PANEL_PORT") or "").strip())
    except ValueError:
        candidate = 0
    if 1 <= candidate <= 65535:
        port = candidate
    return True, port


def _tasks_enabled() -> tuple[bool, int]:
    """桌面版动作面开关（2026-11-15）。返回 `(enabled, port)`。

    `RTS_TASKS` **缺省关**：关闭时连 `tasks_server` 模块都不导入，与
    `RTS_LOCAL_PANEL` 同纪律。端口 `RTS_TASKS_PORT` 脏值一律回退 8900
    （与 `tasks_server._tasks_enabled()` 同口径，别让两端分叉）。
    """
    raw = (os.environ.get("RTS_TASKS") or "").strip().lower()
    if raw not in ("1", "true", "yes", "on"):
        return False, 8900
    try:
        candidate = int((os.environ.get("RTS_TASKS_PORT") or "").strip())
    except ValueError:
        candidate = 0
    return True, candidate if 1 <= candidate <= 65535 else 8900


def _feishu_payload(cs_enabled: bool):
    """飞书卡片载荷选择（纯函数；默认口径与 2026-11-27 生产行为逐字一致）。

    - `FEISHU_SOURCE=crosssection`（默认）：取横截面快照；本层关闭时传
      `{"enabled": False}` ⇒ 推送层判空不推（不是回退旧卡片）。
    - `FEISHU_SOURCE=view`：返回 None ⇒ 推送层走旧 ScanView 四区路径，这是真正的回滚杠杆。
    """
    if FEISHU_SOURCE != "crosssection":
        return None
    return crosssection.snapshot_payload() if cs_enabled else {"enabled": False}


def _observe_crosssection(conn, adapter, board_items: list[dict] | None) -> None:
    """横截面观察层接线点（2026-11-13；2026-11-19 加次日标签回填）。

    开关 `RTS_CROSSSECTION=0` 时**连取数都不发生**（用户可一键回滚，不残留请求量）。
    取数/计算/落库/回填异常按 `EXTERNAL_FAILURES` 兜住——观察层绝不影响主循环。
    回填与 B 段同节奏（交易时段每轮，NULL 集小、K 线池命中后零请求）。
    """
    if not crosssection.CS_ENABLED:
        return
    try:
        crosssection.observe(conn, board_items)
        filled = crosssection.backfill_next_day(conn, adapter)
        if filled:
            logger.info("横截面次日标签回填 %d 行", filled)
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面观察跳过（不影响主循环）: %s: %s", type(e).__name__, e)


def _observe_mainboard_launch(conn, adapter, board_items: list[dict] | None) -> None:
    """主板连扳启动点观察区接线点：外部取数失败留空，不影响主循环。"""
    if not mainboard_launch_watch.MBL_ENABLED:
        return
    try:
        mainboard_launch_watch.observe(conn, adapter, board_items)
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点观察跳过（不影响主循环）: %s: %s", type(e).__name__, e)


def _observe_main_force(conn, adapter=None) -> None:
    """主力异动观察层接线点：f62 相邻快照增量 + 次日处置/结果回填，异常不影响主循环。"""
    if not main_force_watch.MF_ENABLED:
        return
    try:
        main_force_watch.observe(conn, adapter)
        main_force_watch.backfill_outcomes(conn)
    except EXTERNAL_FAILURES as e:
        logger.warning("主力异动观察跳过（不影响主循环）: %s: %s", type(e).__name__, e)


def _observe_surge_prewatch(conn, xq_raw: list[dict] | None) -> None:
    """异动追踪前置阶段接线点：60 秒级飙升榜首入提示，异常不影响主循环。"""
    if not main_force_watch.MF_ENABLED:
        return
    try:
        main_force_watch.observe_prewatch(conn, xq_raw)
    except EXTERNAL_FAILURES as e:
        logger.warning("飙升榜前置提示跳过（不影响主循环）: %s: %s", type(e).__name__, e)


def run_scanner(interval: int, no_feishu: bool, no_panel: bool = False) -> None:
    """单进程扫描循环。"""
    conn = init_db()
    adapter = get_adapter()
    # 财务风险冷启动预热（性能）：首轮问财/THS 拉取实测 17.8s，挪到后台线程；
    # 宽限期内主循环 fail-open 跳过该过滤（既有语义），预热完成后自然命中缓存。
    start_fund_risk_warmup()

    print(f"  雪球飙升榜扫描器  |  每{interval}s刷新  |  DB: {DB_PATH}")
    print(f"  新面孔: 过去{NEW_FACE_LOOKBACK_DAYS}天未出现 = 新  |  交易时段: 09:30-11:30 / 13:00-15:00")
    print(f"  {'=' * 60}")

    # 终端「一键复制」（按 c 把本轮两个表格区的完整原文送进系统剪贴板，2026-11-03）。
    # 仅真控制台装得上（重定向/服务态无按键可读 ⇒ install_hotkey 返回 False）；
    # 装了才提示用户，装不上终端保持原样（不新增噪声）。提示语走 hotkey_hint 单源。
    copy_hotkey_on = install_hotkey()
    if copy_hotkey_on:
        print(hotkey_hint())

    # 上一轮扫描的榜单排名快照：综合排序「排名」列据此显示雪球榜单排名变化（+N 升 / -N 降）。
    last_ranks: dict[str, int] = {}
    # 榜单可观测性：上一轮飙升榜成员集合，用于算本轮重叠率（探测上游样本口径抖动）。
    prev_board_syms: set[str] = set()
    # v1 主表「新票优先」的跨轮状态（2026-09-21）：上一轮的今日推荐票集 + 其所属日期。
    # 与 last_ranks 同款循环态。**不看 DB 时间戳**：recommendations.time 在「分数提高」
    # 时会被 save_recommendations 的 UPDATE 分支覆盖，故 MIN(time)/first_time 的语义是
    # 「最后一次提分时刻」而非首次出现，拿它判新票会把「老票提分」误标成新票
    # （口径取舍见 scanner/view/assemble.py 的 build_scan_view docstring）。
    prev_rec_syms: set[str] = set()
    prev_rec_date: str = ""
    # 面板上报（2026-09-29 起，G3 旁路）：唯一改动是 render/push 之后的一次 report()。
    # 未配置 URL/_SECRET 时 enabled=False 且**连模块都不导入**（验收 1）。
    panel_on, panel_url, panel_secret = _panel_enabled(no_panel)
    # 桌面版本地看板（Issue A，2026-10-19）：与云端上报**并列且独立**（D3）。
    # 关闭时（缺省）连模块都不导入 —— 验收 8「行为与改前一致」靠这一条。
    local_on, local_port = _local_panel_enabled()
    if local_on:
        try:
            from scanner import local_panel_server
            from scanner.local_view_cache import cache_latest, load_latest

            local_panel_server.start_server(local_port)
            # 重启回放（m021）：本轮尚未跑完时先亮出上次已知的一轮，避免白屏。
            _restored = load_latest(conn)
            if _restored:
                cache_latest(_restored)
            print(f"  🖥  本地看板: http://{local_panel_server.BIND_HOST}:{local_port}/ （只读·仅本机）")
        except Exception as e:
            # 端口冲突等只告警、不阻断扫描（fail-open，与 panel_reporter 同纪律）
            print(f"  [!] 本地看板启动失败（扫描不受影响）: {type(e).__name__}: {e}")
            local_on = False
    # 桌面版动作面（`RTS_TASKS=1` 才起；缺省关，连模块都不导入）。
    # AI 分析主入口 = `python -m scanner.ai_digest`，由任务服务白名单执行；
    # 与只读数据面逻辑隔离（独立端口 + 同源反代），扫描主循环语义零改动。
    tasks_on, tasks_port = _tasks_enabled()
    if tasks_on:
        try:
            from scanner import tasks_server

            tasks_server.start_server(tasks_port)
            print(f"  ⚙  动作面: http://{tasks_server.BIND_HOST}:{tasks_port}/api/tasks/health （仅本机）")
        except Exception as e:
            print(f"  [!] 动作面启动失败（扫描不受影响）: {type(e).__name__}: {e}")
            tasks_on = False
    # 本地看板的进程内轮号（仅供展示；「取最新一轮」从不按它排序，同 panel seq 口径）。
    local_seq = 0
    # 进程内单调轮号：仅供面板**展示**与幂等覆盖列，任何「取最新一轮」的判定都用
    # (date, time) —— 重启后 seq 重排会读到旧轮（design §5.1 复核修 2）。
    round_seq = 0
    # 分阶段计时（RTS_ROUND_PROFILE=1 才生效，默认关闭零开销）：纯观测、不改口径。
    _prof = RoundProfiler(enabled=profiler_enabled())

    try:
        while True:
            try:
                # 每轮迭代（含非交易时段）开头清屏，保证每次输出都是干净终端：
                # 表头/状态行/回马枪等不再与上一轮残留叠加。display() 内部仍会再
                # 清一次（保持「清屏→渲染」自包含语义），此处覆盖所有输出路径。
                clear_screen()
                # 本轮起始时刻（2026-09-11）：交易分支末尾的倒计时据此扣除本轮
                # 扫描耗时，使实际刷新周期稳定在 interval 秒，而非 interval+耗时。
                _round_started = time.monotonic()
                _prof.start()
                now = now_beijing()
                if not is_trading_time(now):
                    # 连接自愈前置（2026-09-04 审查修复）：非交易分支此前直接用 conn，
                    # 连接隔夜锁死/损坏时收盘定稿与档位快照整夜反复失败走主循环
                    # 兜底，直到开盘交易分支才自愈。快照是历史存证，应在定稿前
                    # 确保连接可用。
                    conn = _ensure_conn(conn)
                    # 收盘后自动定稿今日K线（每个交易日一次）：盘中残留的部分 bar 用
                    # 最终收盘 bar 覆盖，防止次日复盘/回测读到脏数据（拓斯达案例）。
                    _finalize_today_klines(conn, adapter)
                    # 定稿后写当日综合排序档位快照（每交易日一次，fail-open）：
                    # 历史归因存证，ranking 代码演进不篡改历史（见 ranking_snapshot.py）。
                    _persist_ranking_snapshot_once(conn)
                    # 复权漂移指纹校验（M1.2，每交易日一次，fail-open）：qfq 除权重算
                    # 会静默改写历史价格，指纹漂移即告警（详见 kline_drift.py）。
                    _check_kline_fingerprint_once(conn)
                    # 盘后例行维护（每交易日一次，后台线程 fail-open）：补 K 线缺口
                    # 与主板日线（backfill_kline / mbl_backfill_pool），漏跑会静默损坏数据。
                    after_hours.run_after_hours()
                    wait = seconds_until_next_session(now)
                    label = next_session_label(now)
                    print(f"\r  🌙 非交易时段 | {label} ({wait // 60}分后)  ", end="", flush=True)
                    # 分段 sleep，每段最多 60 秒，剩余不足 60 秒时按实际剩余时间睡，
                    # 避免 wait<60 时仍睡 60 秒错过开盘第一分钟数据。
                    remaining = wait
                    while remaining > 0:
                        sleep_secs = min(60, remaining)
                        time.sleep(sleep_secs)
                        remaining -= sleep_secs
                        if is_trading_time():
                            break
                    continue

                conn = _ensure_conn(conn)
                begin_round_batch(conn)
                begin_quote_round()

                xq_raw = adapter.fetch_biaosheng()
                _prof.mark("biaosheng")
                # 横截面观察层（2026-11-13）：放在榜单熔断判断**之前** —— 即使雪球
                # 榜空（`continue` 跳过整轮），东财创业板全集的快照与信号仍要记，
                # 这样本层与飙升榜真正解耦。异常已在接线点内 fail-open。
                _observe_crosssection(conn, adapter, xq_raw or [])
                _prof.mark("crosssection")
                if not xq_raw:
                    _observe_mainboard_launch(conn, adapter, [])
                    _prof.mark("mainboard")
                    _observe_main_force(conn, adapter)
                    _prof.mark("main_force")
                    end_quote_round()
                    end_round_batch(conn, commit=True)
                    print("\r  [!] 飙升榜数据为空，等待刷新...", end="", flush=True)
                    time.sleep(interval)
                    continue

                for item in xq_raw:
                    sym = item.get("symbol", "")
                    item["source_tag"] = "xueqiu"

                # 榜单可观测性（2026-08-19）：每轮把飙升榜成分+排名分布落库。
                # 探测雪球上游口径漂移（排序键/分页/样本过滤变更 → 中位数/重叠率/涨跌结构突变）。
                # fail-open：落库失败不阻塞扫描主流程。
                try:
                    prev_board_syms = record_leaderboard_log(conn, "biaosheng", xq_raw, prev_board_syms)
                except EXTERNAL_FAILURES as e:
                    # 收窄为 EXTERNAL_FAILURES（2026-09-04 审查修复）：与全模块
                    # 异常纪律对齐，编程错误冒泡到主循环兜底记录完整 traceback。
                    print(f"  [!] 榜单可观测性落库失败: {e}")
                _observe_surge_prewatch(conn, xq_raw)
                _prof.mark("surge_prewatch")

                res = scan_with_raw(xq_raw, conn, adapter)
                _prof.mark("scan_with_raw")
                # 排在 scan_with_raw 之后：collect_market_extra 已落库本轮 f62，
                # 主板启动点读到的是新快照（榜空轮在上方单独观察，不落 f62）。
                _observe_mainboard_launch(conn, adapter, xq_raw or [])
                _prof.mark("mainboard")
                _observe_main_force(conn, adapter)
                _prof.mark("main_force")
                new_faces = res.new_faces
                momentum = res.momentum
                rebound_list = res.rebound
                short_term_list = res.short_term
                all_gem = res.gem_stocks
                filtered_large_cap = res.filtered_large_cap
                # 各桶已在 scan_with_raw 内排序（new_face 用 candidates.new_face_sort_key，其余按 score 降序）

                current_rank_map = {s.symbol: s.rank for s in all_gem}

                # 先落库再展示（2026-08-21 审查修复）：save_recommendations 原在
                # display() 之后，而综合排序（display_priority）从 DB 读今日推荐——
                # 导致终端恒渲染上一轮数据（当日首轮推荐不显示、之后每轮滞后一个
                # 刷新周期），与同轮已实时推送的飞书不一致。移到读取
                # today_recs/mark_reversed/display 之前，终端与本轮扫描同源。
                # 本轮候选随后由 mark_reversed 经 active_syms 跳过、不被反转评估，
                # 行为等价；orchestrator 的 excluded 置 0/1 更新仍在其内部先行完成。
                # 注：原此处第一个参数含 `+ pool_picks`（v2 池选桶），随 v2 池管道于
                # 2026-09-28 删除。落库类别自此只剩 v1 五桶 + core_dip（core_dip 由
                # save_core_dips 单独落库）。复原见 git 51b80d8:unified_scanner.py。
                save_recommendations(conn, new_faces, momentum + rebound_list + short_term_list)

                # 为综合推荐补拉今日所有推荐票的实时行情（全量刷新，防止 current_quotes 含陈旧缓存）
                live_quotes: dict[str, dict] = {}
                today_recs: list[RecommendationRow] = []
                today_syms: set[str] = set()
                try:
                    today_recs = get_today_recommendations(conn)
                    today_syms = {r["symbol"] for r in today_recs}
                    if today_syms:
                        extra = adapter.fetch_market_caps_batch(list(today_syms))
                        _prof.mark("relive_quotes")
                        for sym, d in extra.items():
                            # 行情降级条目（current<=0，如停牌/字段缺失被强转 0）不入
                            # live_quotes：0.00% 会被 mark_reversed 误当"已转负"、被
                            # display 误显为真实涨幅（2026-08-14 fail-open 修复）。
                            if not d.get("current"):
                                continue
                            live_quotes[sym] = {
                                "percent": d.get("percent", 0.0),
                                "current": d.get("current", 0.0),
                                "high_pct": d.get("high_pct"),
                            }
                except Exception as e:
                    print(f"  [!] 补拉推荐票行情失败: {e}")

                # 2026-08-13 反转盲区修复：今日已推荐（榜上主类别）但当前不在候选池的票，满足
                # ①已转负且回落≥REVERSAL_TURNED_RED_DROP(5.0) 或 ②回落≥REVERSAL_OVERSHOOT_DROP(10.0)
                # （无论红绿）即标 excluded=1 移出综合排序（保留落库记录）——大幅回吐即使未转负也
                # "不敢买"（如 +12%→+2%）。回马枪跟踪池不参与。
                # 硬过滤只评估当前轮次候选，够不着掉出候选池的旧推荐。excluded 按最新轮次刷新：
                # 重新成为候选的票由 orchestrator 的 passed_syms 置回 0。
                try:
                    active_syms = {c.stock.symbol for c in (new_faces + momentum + rebound_list + short_term_list)}
                    reversed_syms = mark_reversed_recommendations(conn, today_recs, active_syms, live_quotes)
                    if reversed_syms:
                        _names = "、".join(reversed_syms[:8])
                        _more = f" 等{len(reversed_syms)}只" if len(reversed_syms) > 8 else ""
                        print(f"  [反转移出] {len(reversed_syms)} 只推荐后回落过大，移出综合排序：{_names}{_more}")
                except Exception as e:
                    print(f"  [!] 推荐后回落移出失败: {e}")

                # 沪深飙升·极有可能大涨独立区（2026-09-11 合入）：复用本轮已抓取的
                # 飙升榜（同源同排序键），两批批量补全 + 前 N 名单票 detail ≈ 3-5s。
                # 外部取数失败时留空该区（fail-open）；编程错误冒泡到主循环兜底。
                hot_rows = None
                if HOT_WATCH_ENABLED:
                    try:
                        hot_rows = run_hot_watch(adapter, conn, xq_raw, top_n=HOT_DISPLAY_TOP)
                        _prof.mark("hot_watch")
                    except EXTERNAL_FAILURES as e:
                        # 本区是独立观察维度，外部取数失败不拖累主线；编程错误冒泡到主循环
                        print(f"  [!] 沪深飙升区跳过: {type(e).__name__}: {e}")
                        _log_exception("hot_watch 独立区异常", e)
                        hot_rows = None

                # ── 沪深飙升区 B 段「榜外异动」（2026-09-18）──
                # 动机：飙升榜天然滞后（好票等上榜已涨一截），且榜外票结构上永远进不来。
                # B 段把**已在手但从未被消费**的资金流快照（market_extra_cache 的 fund_flow
                # 行，创业板全集）拿来，在**榜外创业板**里找 T1 量先动·价未动 / T2 启动首日。
                # 与 A 段同区不同段、不混排；样本域与主线互斥（exclude_symbols 剔除今日
                # 已推荐票，同 v1 回捞区先例）⇒ 同屏不会出现同一只票两种结论。
                # 计算不依赖榜单，但主循环在 xq_raw 为空时整轮 continue，
                # 故「榜单熔断仍可产出」不成立；外部取数失败时留空本段（fail-open）。
                offboard_rows = None
                # 本轮量比去偏系数 k(m)：由榜外段算一次，榜内异动段**复用同一个值**。
                # 为什么不能各算各的：`market_bias` 要读 DB 的 MAX(updated) 折算已交易
                # 分钟数 m，两次读库之间若有写入，两段会拿到不同的 m ⇒ 不同的 k ⇒
                # 同一个 `MOMENTUM_LAUNCH_VOL` 被套两个尺度（2026-11-12 审查发现）。
                _bias_box: list = []
                if OFFBOARD_WATCH_ENABLED:
                    try:
                        offboard_rows = run_offboard_watch(
                            adapter,
                            conn,
                            xq_raw,
                            exclude_symbols=today_syms,
                            top_n=OFFBOARD_DISPLAY_TOP,
                            bias_out=_bias_box,
                        )
                        _prof.mark("offboard")
                    except EXTERNAL_FAILURES as e:
                        print(f"  [!] 飙升榜外段跳过: {type(e).__name__}: {e}")
                        _log_exception("offboard_watch 独立区异常", e)
                        offboard_rows = None

                # ── 沪深飙升区「榜内异动」段（2026-09-30）──
                # 填 A 段与 B 段之间的空档：A 段要求「已涨 + 热度跃升」，B 段要求
                # 「没上榜」，而「刚上榜、涨幅还小、量已经动了」这一档两侧都没覆盖。
                # 本段只看 T1「量先动·价未动」，门槛/分层/排序全部复用榜外段单源
                # （offboard_gate + classify_tier 的 T1 分支），只把样本域从榜外
                # 换成榜内 —— 不是新口径，是同口径换域。
                # exclude 含 A 段已展示的票，避免同屏出现同一只票两次。
                # 外部取数失败时留空本段（同 B 段）；落库只进 onboard_anomaly_log。
                onboard_rows = None
                if ONBOARD_ANOMALY_ENABLED:
                    try:
                        _seen = today_syms | {c.symbol for c in (hot_rows or [])}
                        onboard_rows = run_onboard_anomaly(
                            conn,
                            adapter,
                            xq_raw,
                            exclude_symbols=_seen,
                            top_n=ONBOARD_DISPLAY_TOP,
                            # 复用榜外段本轮算出的 k（榜外段没跑则退回本段自算）
                            bias=_bias_box[0] if _bias_box else _BIAS_UNSET_FROM_MAIN,
                        )
                        _prof.mark("onboard")
                    except EXTERNAL_FAILURES as e:
                        print(f"  [!] 榜内异动段跳过: {type(e).__name__}: {e}")
                        _log_exception("onboard_anomaly 独立区异常", e)
                        onboard_rows = None

                # ── v1 回捞独立区（2026-09-16）──
                # 2026-09-28 起终端区块已隐藏（render_terminal 不再画，用户决策「终端隐藏、
                # 飞书保留」）；行数据仍照常计算 —— 飞书卡片与面板 gate 视图的
                # 「回捞」组仍消费 hist_rows。
                # 动机：飙升榜天然滞后——好票等上榜单时已涨一截，追进去性价比差。本区把
                # 「系统自己在前 N 个交易日认可过的票（v1 五桶产出）」拿出来，用一套**只
                # 看价量、不看今日榜单**的规则重新过一遍：回调到位 + 未缩量。
                # 为什么不是「沿用 v1 规则」：v1 的 is_new 由历史在榜记录决定，昨天进过 v1
                # 的票今天必然判不出 new_face；2026-09-16 实测原样跑 v1 仅 1/15 过门。
                # 样本域与 v1 池选互斥（today_syms 在此剔除），故同屏不会出现同一只票两种结论。
                # 与 hot_watch 同款：外部取数失败留空本区，编程错误冒泡到主循环。
                hist_rows = None
                if HIST_WATCH_ENABLED:
                    try:
                        # today 走缺省（now_beijing 当日）：与 get_today_recommendations 的
                        # 缺省口径同源 —— 本区候选的排除集正是后者产出的 today_syms。
                        hist_rows = run_historical_watch(
                            conn,
                            adapter,
                            exclude_symbols=today_syms,
                            top_n=HIST_DISPLAY_TOP,
                        )
                        _prof.mark("historical")
                    except EXTERNAL_FAILURES as e:
                        print(f"  [!] 前日v1回捞区跳过: {type(e).__name__}: {e}")
                        _log_exception("historical_watch 独立区异常", e)
                        hist_rows = None

                # 决策层已于 2026-09-14 按用户决策整体删除：主循环不再构建/落库
                # decision_picks，也不再向 display 注入决策层文本行。其中仅剩的
                # scanner.decision.market_gate（择时门）又随 2026-09-21 终选参考区删除
                # 一并移除 —— 展示通路现已无任何门控/短名单环节。
                # 历史沿革（2026-09-13 测评 A2）：决策层的落库副作用曾从视图层
                # build_scan_view 移出到此处显式执行，理由是一个"只算不画"的视图函数
                # 不该写库；该教训在删除后依然成立——视图层至今保持零写库副作用。

                # 历史推荐跟踪已并入回马枪（2026-08-07）：tracker 模块删除，不再单独查询
                # display() 返回本轮 ScanView，飞书复用同一份（避免两端选择分叉）。
                # ── v1 主表「新票优先」的输入（2026-09-21）──
                # 差集口径与四条边界见 _new_rec_symbols 的 docstring（含「为何不读
                # recommendations.time」：该列会被提分覆盖）。此处只负责维护跨轮快照。
                _rec_date = now_beijing().date().isoformat()
                new_syms = _new_rec_symbols(today_syms, prev_rec_syms, prev_rec_date, _rec_date)
                # today_recs 取数失败（today_syms 空）时**不**覆盖快照：否则空集覆盖后
                # 下一轮会把全部票误判为新票（本行条件即该约束）。
                if today_syms:
                    prev_rec_syms = set(today_syms)
                prev_rec_date = _rec_date

                # 真实市场指数（创业板指 pct）：供市况标签与板块建议，缓存命中无额外请求。
                _market_pct = adapter.fetch_market_index()
                _prof.mark("pre_display")
                # 面板文本采集（tee stdout）：渲染时把「打印出去的东西」原样记下来，
                # 供按 c 复制用（不重渲染、不重算 ⇒ 复制到的与屏幕所见逐字一致）。
                with capture_stdout():
                    view = display(
                        len(all_gem),
                        interval,
                        filtered_large_cap=filtered_large_cap,
                        conn=conn,
                        live_quotes=live_quotes,
                        rank_map=current_rank_map,
                        today_pool=res.today_pool,
                        last_ranks=last_ranks,
                        hot_rows=hot_rows,
                        offboard_rows=offboard_rows,
                        onboard_rows=onboard_rows,
                        hist_rows=hist_rows,
                        market_idx_pct=_market_pct,
                        new_symbols=new_syms,
                    )
                    # 横截面观察层终端块（2026-11-13）：在 tee 内打印 ⇒ 自动进入
                    # save_panel_round / 一键复制 / 面板上报，且**不改** ScanView /
                    # view/render / panel_serialize / feishu 的任何既有字段。
                    # 标题用 `≡`（非 `◆`/`—`），避免污染 ai_digest/panel.py 的区块解析。
                    if crosssection.CS_ENABLED:
                        try:
                            print(crosssection.format_terminal_block())
                        except EXTERNAL_FAILURES as e:
                            logger.warning("横截面块渲染跳过（不影响主循环）: %s: %s", type(e).__name__, e)
                    if mainboard_launch_watch.MBL_ENABLED:
                        try:
                            print(mainboard_launch_watch.format_terminal_block())
                        except EXTERNAL_FAILURES as e:
                            logger.warning("主板启动点块渲染跳过（不影响主循环）: %s: %s", type(e).__name__, e)
                    if main_force_watch.MF_ENABLED:
                        try:
                            print(main_force_watch.format_terminal_block())
                            next_day_block = main_force_watch.format_next_day_block()
                            if next_day_block:
                                print(next_day_block)
                        except EXTERNAL_FAILURES as e:
                            logger.warning("主力异动块渲染跳过（不影响主循环）: %s: %s", type(e).__name__, e)
                _prof.mark("display")
                # 快照本轮榜单排名供下一轮展示排名变化（上一轮为 None 时显示纯名次）。
                last_ranks = dict(current_rank_map)
                # 面板逐轮存档（<LOG_DIR>/panel_md/股票池.md；fail-open，纯展示层）：
                # 与「按 c 复制」同一份 tee 采集文本，不重渲染不重算；每轮整份覆盖，
                # 文件里只留最近一次。写盘异常在 save_panel_round 内部吞掉，绝不断主循环。
                save_panel_round()
                # 本轮主连接写入合并为一次物理提交；随后的公告预取/本地看板
                # 由独立连接写入，必须先释放主连接写锁。
                end_quote_round()
                end_round_batch(conn, commit=True)

                # ── 候选票公告预取（m025，非阻塞旁路）──
                # 位置：**紧跟 save_panel_round 之后**（渲染已完成、view 是终稿）。
                # 取的是 `view` 里四区已按展示上限截断的票 ⇒ 正是终端展示、也正是
                # ai_digest 会分析的那批（不是全市场）。`request_prefetch` 只取票 +
                # 过闸 + 起 daemon 线程，零网络零 DB，主循环立刻继续走倒计时；
                # 开关（`RTS_ANN_PREFETCH`）/ 节流 / 开关判定都在它内部读 config 单源。
                # 内外两层 fail-open：函数自身 catch EXTERNAL_FAILURES，这里再兜一层，
                # 保证挂点出任何外部问题都不影响本轮收尾（与 panel_on / local_on 同款）。
                if view is not None:
                    try:
                        request_prefetch(view)
                    except EXTERNAL_FAILURES as e:
                        print(f"    [!] 公告预取跳过: {type(e).__name__}: {e}", flush=True)

                log_results(new_faces, momentum + rebound_list + short_term_list)
                if not no_feishu and FEISHU_ENABLED:
                    # 默认只推横截面 ≡ 区；RTS_FEISHU_SOURCE=view 显式回旧四区卡片。
                    # 取一次传给推送层，判空/去重/渲染全以它为准（无推荐时段横截面照推）。
                    cs_payload = _feishu_payload(crosssection.CS_ENABLED)
                    pushed = push_feishu(
                        view,
                        len(all_gem),
                        filtered_large_cap=filtered_large_cap,
                        cs_payload=cs_payload,
                    )
                    has_rows = crosssection_has_content(cs_payload)
                    if not pushed and has_rows:
                        print("\r  📤 飞书推送跳过（冷却中/无变化）", end="", flush=True)

                # ── 面板上报（D1 跨网，唯一挂点）──
                # 位置硬性要求：**紧跟 render/push 之后**，且在此 try 之内
                # （report() 自身不上抛，但兜底这层让挂点异常也走主循环续跑）。
                # 顺序无关性无所谓：view 在此已是终稿，report() 只序列化不再改它。
                if panel_on:
                    try:
                        from scanner.panel_reporter import report as _panel_report

                        round_seq += 1
                        _now = now_beijing()
                        _panel_report(
                            view,
                            url=panel_url,
                            secret=panel_secret,
                            conn=conn,
                            seq=round_seq,
                            date=_now.date().isoformat(),
                            time=_now.strftime("%H:%M:%S"),
                            durationMs=int((time.monotonic() - _round_started) * 1000),
                        )
                    except Exception as e:
                        print(f"    [!] 面板上报跳过: {type(e).__name__}: {e}", flush=True)

                # ── 桌面版本地看板缓存（Issue A 挂点）──
                # 与上面的云端上报**互相独立**：本地侧只需要 `serialize_view` 的
                # 幂等序列化（无网络、无 collect_stocks），故不共用同一次调用 ——
                # 复用会让「面板上报」的行为随本地开关变化，破坏 M0 已验证链路。
                if local_on:
                    try:
                        from scanner.local_view_cache import cache_latest, persist_latest
                        from scanner.panel_serialize import serialize_view as _serialize

                        local_seq += 1
                        _lnow = now_beijing()
                        _payload = _serialize(
                            view,
                            extra={
                                "seq": local_seq,
                                "date": _lnow.date().isoformat(),
                                "time": _lnow.strftime("%H:%M:%S"),
                                "durationMs": int((time.monotonic() - _round_started) * 1000),
                            },
                        )
                        cache_latest(_payload)
                        # 2026-10-19 审查修复：persist 自开短连接（不在主循环共享
                        # 连接上 commit，避免把本轮未打算提交的写提前落库）
                        persist_latest(_payload)
                    except Exception as e:
                        print(f"    [!] 本地看板缓存跳过: {type(e).__name__}: {e}", flush=True)

                try:
                    n = backfill_outcomes(conn)
                    if n:
                        print(f"  📊 回填 {n} 条收益数据", end="", flush=True)
                except Exception as e:
                    print(f"    [!] 回填失败: {type(e).__name__}: {e}", flush=True)
                _prof.mark("tail")
                _prof.finish()

                # 倒计时扣减本轮已耗时（2026-09-11）：原实现从固定的 interval 起算，
                # 实际周期 = interval + 本轮扫描耗时（含 K 线/分时/概念三阶段，随候选数
                # 波动可达数十秒），长跑下刷新节拍持续漂移、数据新鲜度下降。
                # 现在以本轮起始 monotonic 时刻为基准，保证「上轮起始 → 本轮起始」
                # ≈ interval。耗时已超 interval 时不补睡（立即进入下一轮）。
                _elapsed = time.monotonic() - _round_started
                _wait_total = max(0.0, interval - _elapsed)
                _remaining = _wait_total
                while _remaining > 0:
                    if not is_trading_time():
                        break
                    # 复制提示与倒计时同处一行（\r 原地刷新）：清屏后仍能看见怎么用。
                    _tip = "  💡 按 c 复制股票清单 |" if copy_hotkey_on else ""
                    print(f"\r{_tip}  ⏳ 下次刷新还有 {_remaining:.0f}s ...", end="", flush=True)
                    _step = min(5.0, _remaining)
                    time.sleep(_step)
                    _remaining -= _step
                print()
            except KeyboardInterrupt:
                end_quote_round()
                with contextlib.suppress(sqlite3.Error):
                    end_round_batch(conn, commit=False)
                raise
            except requests.RequestException as e:
                end_quote_round()
                with contextlib.suppress(sqlite3.Error):
                    end_round_batch(conn, commit=False)
                # 处理器内 print 不可裸调：stdout 管道已断（tee 读端被杀/SSH 断连）
                # 且本轮首个 print 前就抛网络异常时，此处再抛 BrokenPipeError 不会被
                # 同级 handler 捕获 → 守护进程终止（2026-09-29 审查修复）。
                _log_exception(f"网络错误: {e}")
                try:
                    print(f"\n  [!] 网络错误: {e}")
                except OSError:
                    _silence_stdout()
                time.sleep(min(interval, 60))
            except (BrokenPipeError, OSError) as e:
                end_quote_round()
                with contextlib.suppress(sqlite3.Error):
                    end_round_batch(conn, commit=False)
                _log_exception(f"输出异常（stdout 已降级）: {e}")
                _silence_stdout()
                time.sleep(min(interval, 30))
            except Exception as e:
                end_quote_round()
                with contextlib.suppress(sqlite3.Error):
                    end_round_batch(conn, commit=False)
                _log_exception("循环异常", e)
                try:
                    print(f"\n  [!] 循环异常，已自动续跑: {type(e).__name__}: {e}")
                except OSError:
                    _silence_stdout()
                time.sleep(min(interval, 60))
    finally:
        if tasks_on:
            try:
                from scanner import tasks_server

                tasks_server.stop_server()
            except Exception as e:
                _log_exception("停止任务服务失败", e)
        with contextlib.suppress(sqlite3.Error):
            conn.close()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="双源融合创业板飙升扫描器")
    parser.add_argument("interval", nargs="?", type=int, default=REFRESH_INTERVAL, help="刷新间隔（秒）")
    parser.add_argument("--no-feishu", action="store_true", help="禁用飞书推送")
    parser.add_argument("--no-lock", action="store_true", help="跳过单实例锁（仅供调试，慎用）")
    parser.add_argument("--no-panel", action="store_true", help="禁用 Web 面板上报（优先级最高，覆盖 .env）")
    args = parser.parse_args()

    interval = max(60, args.interval)

    # 单实例守卫：拿到锁才进扫描循环。拿不到说明已有进程在写同一份 DB / CSV，
    # 再起一个会导致重复请求数据源、重复推送，并互相抢 SQLite 写锁。
    lock = SingleInstanceLock(Path(LOG_DIR) / "scanner.lock")
    if not args.no_lock:
        try:
            stopped = stop_existing_scanners(Path(__file__).resolve())
        except SingleInstanceError as exc:
            print(f"  ⛔ {exc}")
            return 2
        if stopped:
            print(f"  已结束旧扫描器实例：PID {', '.join(str(pid) for pid in stopped)}")
        if not lock.acquire():
            print(f"  ⛔ 已有扫描器实例在运行{lock.holder_description()}，本次启动退出。")
            print("     （若是崩溃残留，锁会随进程退出由内核自动释放，无需手工删除）")
            return 2
        print(f"  🔒 已取得单实例锁：{lock.lock_path}（PID {os.getpid()}）")

    try:
        run_scanner(interval, args.no_feishu, args.no_panel)
    except KeyboardInterrupt:
        print("\n  👋 扫描器已停止")
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
