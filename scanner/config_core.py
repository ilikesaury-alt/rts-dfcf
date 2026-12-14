# scanner/config_core.py — 基础设施与运行时配置（原 config.py 的一部分）
# 2026-09-13 从 config.py 拆出：时区/时间、数据源策略、请求超时、路径、环境变量读取、
# 交易时段、早盘/尾盘加分。定义集中在此，由 scanner/config.py 统一 re-export，
# 保持 `from scanner.config import ...` 导入路径不变。

import os
from datetime import datetime, timedelta, timezone
from datetime import time as dtime

BEIJING_TZ = timezone(timedelta(hours=8), name="CST")


def now_beijing() -> datetime:
    """Return current datetime in Beijing timezone (UTC+8)."""
    return datetime.now(BEIJING_TZ)


# 数据源策略："auto"（雪球优先+AKShare兜底）/ "xueqiu" / "akshare"
# 通过环境变量 RTS_DATA_SOURCE 可覆盖，用于雪球反爬封禁时强制切换。
DATA_SOURCE = os.environ.get("RTS_DATA_SOURCE", "auto")

REFRESH_INTERVAL = 60
REQUEST_TIMEOUT = 15
# 连接超时（秒）：与 REQUEST_TIMEOUT 组成 (connect, read) 元组，
# 避免连不上的主机在 connect 阶段长时间挂起拖垮整个扫描周期。
REQUEST_CONNECT_TIMEOUT = 5
NEW_FACE_LOOKBACK_DAYS = 3

# 单轮 K 线串行拉取 deadline（秒）：超过即停止补拉，剩余票回退旧缓存。
# 防止 API 故障时串行重试让单轮扫描假死数十分钟。
KLINE_FETCH_DEADLINE = 45

# 收益回填窗口（自然日，2026-08-30）：backfill_outcomes 的默认扫描范围。
# 实时扫描每个刷新周期都调用它，此前是全表重算（SELECT 全部 recommendations
# + 逐 symbol 全量 K 线）—— 库里 3904 条推荐 / 942 只票，随数据增长线性拖长
# 扫描周期。超过窗口的历史行 K 线早已定稿、不会再变，重算纯属浪费。
# 需要全量重算（修数 / 迁移）时显式传 since_days=0。
BACKFILL_OUTCOMES_WINDOW_DAYS = 45

# 分时数据（分时强度/开盘强度/实时量比）单相拉取 deadline（秒）。
# minute API 挂死时单只请求最坏 ~48s（15s×3 重试），40 只候选 6 线程并发
# 会让 as_completed 无限等待最长 ~5 分钟；加 deadline 后超时部分降级为
# 无分时信号（None），与 K 线 KLINE_FETCH_DEADLINE 的限时语义对齐。
MINUTE_FETCH_PHASE_DEADLINE = 30

# 分时兜底全阶段总预算（秒，2026-08-17 审查新增）：K 线补拉失败时的分时今日 bar 兜底
# （minute_bar.merge_minute_today_bar）对每只补拉失败票 join(TODAY_BAR_MINUTE_TIMEOUT=8s) 串行，
# 单只限时存在但 N 只串行叠加无总量上限——API 整体故障时 100 只 × 8s = 800s 停滞，
# 违反"单轮扫描有界"承诺（KLINE_FETCH_DEADLINE 只包住拉取阶段，不含兜底阶段）。
# 给整个兜底阶段设总预算，超时即停止剩余票兜底（维持旧缓存回退），与
# KLINE_FETCH_DEADLINE / MINUTE_FETCH_PHASE_DEADLINE 的限时语义对齐。
MINUTE_FALLBACK_PHASE_DEADLINE = 30

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://xueqiu.com/",
}

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# DB 路径：默认仓库根 scanner.db；环境变量 RTS_DB_PATH 可覆盖（分支隔离用）。
# 实验分支（如 redesign-pick-gate）可设 RTS_DB_PATH 指向独立库，避免其改动
# （excluded 标记/新表/新列）写入主库后切回 master 时污染展示与回测口径。
# 解析逻辑留在 config_core（子模块），但绑定 DB_PATH 在 config 聚合层（见 config.py），
# 以便 reload scanner.config 时重新读取 RTS_DB_PATH 环境变量（测试/分支隔离依赖此语义）。
def resolve_log_dir() -> str:
    """解析日志目录：默认仓库根 `logs`；`RTS_LOG_DIR` 可覆盖（桌面版打包用，2026-10-19）。

    与 `resolve_db_path` 同款：解析逻辑留在这里，**绑定**在 `scanner.config` 聚合层 ——
    这样 reload `scanner.config` 能重读环境变量（`tests/test_config.py` 依赖该语义）。

    ⚠ 为什么需要这个开关：安装态 `resources/` 可能只读，而扫描器的**全部运行时落盘**
    （CSV / 单实例锁 / 各类 .log / K 线指纹）都走本目录（`log_utils` /
    `single_instance` / `panel_reporter` / `local_panel_server`），故与 `RTS_DB_PATH`
    同理需要一个可写目录覆盖；Electron 打包态指向 `userData/logs`。
    不设时行为与改前逐字节相同（默认仍是仓库根 `logs/`）。
    """
    return os.environ.get("RTS_LOG_DIR") or os.path.join(BASE_DIR, "logs")


def resolve_db_path() -> str:
    """解析 DB 路径：默认仓库根 scanner.db；RTS_DB_PATH 可覆盖（分支隔离用）。"""
    return os.environ.get("RTS_DB_PATH") or os.path.join(BASE_DIR, "scanner.db")


# 外来分支排除标记前缀（2026-09-03）：redesign-pick-gate 分支的 redesign_gate 会在
# 共享主库写入 reason='redesign:*' 的 excluded=1 标记（L0 池窄→撤销当日全部推荐），
# 切回 master 后这些标记会遮蔽核心低吸/回马枪区。master 启动（init_db）时自愈清除。
# ⚠ 若日后把 redesign gate 合入 master，务必同步移除此清陳逻辑（否则每次启动会撤销
# gate 的过滤结果）。
FOREIGN_EXCLUDED_PREFIXES = ("redesign:",)


# ── 环境变量读取助手 ──
# 开关：环境变量可覆盖（RTS_ENABLE_ZT_POOL / RTS_ENABLE_FUND_FLOW），0/1/false/true
def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    """浮点阈值的环境变量读取：缺省/脏值回退 default（不让阈值解析炸掉启动）。"""
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    try:
        return float(v)
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


# ── 雪球握手：外部 cookie 逃生口 + 失败退避（2026-12-14）──
# 腾讯 EdgeOne 人机验证会把握手挡在门口（判据是 TLS 指纹，UA/请求头伪装无效），
# 故留一个外部 cookie 覆盖口：`.env` 写 RTS_XQ_COOKIE=xq_a_token=...; u=...;
# device_id=...（浏览器 DevTools→Application→Cookies 整段复制）。注入后先做一次
# /v5/ 轻探针验活，失效自动回落到握手 —— 不改变断链时的手动恢复路径。
XQ_HANDSHAKE_URL = "https://xueqiu.com/hq"
# 握手全败后的冷却基数/上限（秒）：指数退避，冷却期内不再请求 /hq，避免每轮撞 WAF。
XQ_HANDSHAKE_COOLDOWN_BASE = _env_float("RTS_XQ_HANDSHAKE_COOLDOWN", 120.0)
XQ_HANDSHAKE_COOLDOWN_MAX = _env_float("RTS_XQ_HANDSHAKE_COOLDOWN_MAX", 1800.0)


def resolve_xq_cookie() -> str:
    """外部雪球 cookie 字符串：`RTS_XQ_COOKIE` 环境变量优先，回退项目根 `.env` 同名键。

    **惰性读取**（调用时才解析）：`python -m scanner.ai_digest` 这类入口先 import
    `scanner.api` 后跑 `load_dotenv()`，import 期就把值定死会永久读成空——与
    `ths_api.get_api_key()` 同一条理由。
    """
    v = os.environ.get("RTS_XQ_COOKIE", "").strip()
    if v:
        return v
    try:
        with open(os.path.join(BASE_DIR, ".env"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("RTS_XQ_COOKIE="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        return ""
    return ""


# ── 面板逐轮存档（panel_md）──
# 每轮把最近一次终端面板文本整份覆盖到 <LOG_DIR>/panel_md/股票池.md（只留最新一轮）。
PANEL_MD_ENABLED = _env_flag("RTS_PANEL_MD", True)  # 总闸：RTS_PANEL_MD=0 整体关闭
# 完整路径覆盖（空 = 用默认路径）；整份覆盖语义，指向外部文件会替换其原有内容。
PANEL_MD_PATH = os.environ.get("RTS_PANEL_MD_PATH", "").strip()


# 2026-09-28：以下两个开关随 v2 池管道退池一并删除，二者均已无任何读取方——
#   pipeline_mode()        —— 自身 docstring 早已写明「不再切换任何行为，仅为兼容保留」，
#                            唯一调用方 scripts/run_v2_once.py 已随 v2 工具链删除；
#   ENABLE_POOL_PIPELINE   —— RTS_ENABLE_POOL 的读取方只有 orchestrator，而 v2 管道已整体移除。
# ⚠ 保留一个无人读取的开关比没有更危险：它会让人以为回滚杠杆还在。复原见 git 51b80d8。


# 交易时段（用于 is_trading_time 判断盘中/盘后）
MORNING_START = dtime(9, 30)
MORNING_END = dtime(11, 30)
AFTERNOON_START = dtime(13, 0)
AFTERNOON_END = dtime(15, 0)

# 早盘/尾盘加分（时间维度）：早盘噪音轻度抑制、尾盘加速确认加分。
EARLY_TRADE_CUTOFF = 10 * 60 + 30  # 10:30
LATE_TRADE_START = 14 * 60  # 14:00
# -5→-2：原 -5 会把刚过 MIN_SCORE 的早盘票压到门槛下，导致 9:30-10:30 票迟迟不推。
# -2 保留早盘噪音轻度抑制，但不再系统性压杀早盘异动。
EARLY_BONUS = -2
LATE_BONUS = 3

# ── 桌面版本地看板（2026-10-19，Issue A）──
# `scanner/local_panel_server` 的默认监听端口。开关与端口覆盖都在 unified_scanner
# 读取（`RTS_LOCAL_PANEL` / `RTS_LOCAL_PANEL_PORT`），与 `RTS_PANEL`（云端上报）
# **两个独立开关**（design D3）：可并存、可互斥；未显式开启时连模块都不导入。
LOCAL_PANEL_PORT = 8899

__all__ = [
    "BEIJING_TZ",
    "now_beijing",
    "DATA_SOURCE",
    "REFRESH_INTERVAL",
    "REQUEST_TIMEOUT",
    "REQUEST_CONNECT_TIMEOUT",
    "NEW_FACE_LOOKBACK_DAYS",
    "KLINE_FETCH_DEADLINE",
    "BACKFILL_OUTCOMES_WINDOW_DAYS",
    "MINUTE_FETCH_PHASE_DEADLINE",
    "MINUTE_FALLBACK_PHASE_DEADLINE",
    "HEADERS",
    "BASE_DIR",
    "XQ_HANDSHAKE_URL",
    "XQ_HANDSHAKE_COOLDOWN_BASE",
    "XQ_HANDSHAKE_COOLDOWN_MAX",
    "resolve_xq_cookie",
    "LOCAL_PANEL_PORT",
    "resolve_db_path",
    "resolve_log_dir",
    "FOREIGN_EXCLUDED_PREFIXES",
    "PANEL_MD_ENABLED",
    "PANEL_MD_PATH",
    "_env_flag",
    "_env_float",
    "_env_str",
    "MORNING_START",
    "MORNING_END",
    "AFTERNOON_START",
    "AFTERNOON_END",
    "EARLY_TRADE_CUTOFF",
    "LATE_TRADE_START",
    "EARLY_BONUS",
    "LATE_BONUS",
]
