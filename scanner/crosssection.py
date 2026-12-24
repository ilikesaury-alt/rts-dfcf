"""创业板全集横截面异动观察层（2026-11-13）。

## 为什么要有这个模块

雪球飙升榜（`hot_stock/new_list.json?order_by=rank_change`）是**热度榜**——排序键
是排名跃升，天然滞后：票先动、后上榜。本模块提供一条**与榜单解耦**的并列观察通道：
每轮取创业板全集的报价快照（默认雪球 screener `type=cyb` 分页；`RTS_CROSSSECTION_SOURCE=
eastmoney` 回退东财 `ulist.np/get`，零新增外部接口/字段），在本地环形缓冲里做
**横向（同一轮全集分位）+ 纵向（相邻轮差分）**比较，把「榜外、但当轮价量异动最靠前」
的票以 `≡` 段打印出来。

本层输出是**当前截面快照**：不承诺、也不度量对飙升榜的领先时长（`appearances` 无上榜时刻，
榜内票在信号侧被剔除，无法核对领先时长）。「持续」只是抗闪烁的展示分组，不是跟踪轨迹。

三条边界（违反即破坏既有口径）：

1. **并列观察层，不是结论源**：不写 `offboard_launch_log` / `offboard_rejections` /
   `recommendations` / `market_extra_cache`，不改 B 段任何冻结列与回测口径。
   唯一产物 = `crosssection_signal` 表（m027 建表 / m028 补存档维度）+ 终端 `≡` 块。
2. **无前视**：信号只能由**已经观测到**的快照算出；`round_seq` 就是产出时刻。
3. **不新增网络请求路径**：复用 `market_extra` 的 URL / 字段码 / 批次 / 代理绕过；
   每轮通过 `fetch_fund_flow_rank(force=True)` 跳过 300s 进程 TTL，但结果仍写回
   其缓存 ⇒ 本轮稍后 `collect_market_extra()` 命中同一份快照，不产生第二次请求。

## 口径

- **环形缓冲**：`deque(maxlen=CS_BUFFER_ROUNDS=8)`，每轮一份 `{symbol: 报价}` +
  墙钟时间；**只在内存**，不落全量快照。
- **差分**：`speed_1/3/5` = 现价相对 1/3/5 轮前的变化百分比（%）。**不假定每轮
  60 秒**：窗口实际经过秒数由相邻快照的墙钟差逐轮累加，再按
  `N × CS_NOMINAL_ROUND_SEC / 实际秒数` 折算到 N 分钟的标准窗口（60s/轮时系数
  = 1，即原始累计涨跌幅；90s/轮时 1 轮窗口 ×60/90，避免把 90 秒的涨幅当成
  1 分钟涨速）。`elapsed<=0`（时钟回拨/同秒快照）⇒ `None`；不足对应轮数 ⇒
  `None`（z-score 里当 0）。
- `amount_surge` = 本轮成交额增量 ÷ 过去 3 轮平均增量（`amount` 是当日累计，故用
  相邻两轮差）；不足 5 份快照或分母 ≤0 ⇒ `None`。
- **复合分**：`speed_1/speed_3/amount_surge/vol_ratio` 各自按**当轮全部有效行**
  做 z-score（均值/标准差的总体就是这些有效行；`std≈0` 保护；缺项的值按 0 参与
  均值/标准差）后加权求和；再算每票在当轮有效行中的**横截面分位**（严格低于
  本票的占比，并列取保守侧）。只保留 `>= CS_P95`。
- **有效行**：`price<=0 / volume<=0 / amount<=0` 一律剔除（停牌、未发行、无成交），
  既不参与分位也不当分母。信号另需 `amount >= CS_MIN_AMOUNT`（与 B 段同源，
  p95 之后再加的门，不回填进分位分母）。
- **榜内票不算榜外**：`board_items` 里的 symbol（6 位码或 `SZ300001` 兼容归一化）
  只用于跨源价差校验，最终信号剔除它们。
- **陈旧轮**：本轮 ≥`CS_STALE_RATIO` 的有效行 `(price, volume)` 与上一轮完全相同 ⇒
  判上游快照未更新，**该轮仍入环形缓冲（每轮一份快照）但不产出信号**，累计
  `stale_rounds` 并限频告警。
- **预热**：缓冲不满 `CS_WARMUP_ROUNDS=6` 轮不出信号（`speed_5` 需要当前 + 5 轮前）。

## 失败纪律

模块内部允许抛异常（网络/DB），由接线点（`unified_scanner`）按 `EXTERNAL_FAILURES`
兜住；**不吞编程错误**，也不让异常冒泡打断扫描。告警日志一律带异常类型名。

## 终端块

`format_terminal_block()` 以 `≡` 开头——**刻意不用** `◆` / `—`：`ai_digest/panel.py`
靠这两个符号切区块与段，新段若用它们会污染面板解析。该块在 `capture_stdout()` 内
打印，因此自动进入 `save_panel_round()` / 一键复制 / 面板上报，无需改 ScanView。

**展示分两组（2026-11-17）**：`持续`（当日累计 `>=CS_PERSIST_MIN` 轮，最多
`CS_TOP_PERSIST` 条，单源见 `config_crosssection`）在前，`新进`（当轮首现，最多
`CS_TOP_NEW` 条，压成一行摘要）在后，中间 2~`CS_PERSIST_MIN`-1 轮的票不展示。动因：用户反馈「变化太快、眼花缭乱不知道咋选」；实测当日展示行
相邻两轮重叠中位数只有 1/8，而反复出现 ≥5 轮的票有 180/756 只 —— 稳定子集本就在，
只是旧排序把单轮噪声（「全正·配合」在 1 轮窗口极易达成）排在了轮次前面。
分组只改展示，不增删票、不给方向、不改落库口径。

## 画像 / 分节（2026-11-19 方案二，用户决策）

终端 `≡` 段的数字列（1m/3m/5m/额涌/量比/分位）全部撤出终端（仍落库供回看），
改打**中文画像串**：`位置档·持续N轮·动向·主力资金`（单源 `profile_text()`）。

- **位置档**：按当日涨幅分 蓄势(<3%)/启动(3~7%)/加速(7~12%)/高位(≥12%)，
  阈值单源 `config_crosssection.CS_POS_*`。回答用户「低位启动 vs 已冲高」。
- **动向**：一致性×量价压成一个短语（量价齐升/稳步走强/反复放量/放量滞涨/
  一致回落/动向不明）。
- **主力资金**：**单源 = 东财 f62**（`market_extra_cache.fund_flow.main_net`，主循环
  每轮已在写，零新增请求），在 `observe()` 里合并进信号。⚠ 雪球 screener 的
  `main_net_inflows` **不是**这个口径（2026-11-20 实测：同日 57 只信号票 42% 符号
  相反、量级系统性偏大，且与雪球自身 `capital/history.json` 当日净额也矛盾），
  已从取数映射中剔除，勿再加回。展示拼成 `主力+4213万(占额6.8%)`/`主力-2.1亿(占额-3.2%)`
  ——净额给体量、占成交额比例给可比强度（`main_net / amount`，两者都是当日累计）。
  f62 缺失时显「资金—」、不带占额，展示资金闸 fail-open。
- **资金持续性**（2026-11-25）：画像可选尾段「近 K 轮新增主力净额」。f62 是**当日
  累计**净额，单看它分不清「早盘一笔大单撑着」还是「最近还在持续流入」；用本层
  ring 里已有快照相减即得区间新增（零新增请求）。窗口 `CS_FLOW_DELTA_ROUNDS=5`
  与 speed_5 对齐；基准轮缺值时向前回退，K 用**实际轮距**（不谎称 5 轮）。
  只进画像，不进排序/落库/判定，缺失整段不显示（fail-open）。

持续组内按**分位档**归堆（2026-11-26 实测定稿：persist 做准入、pct 做组内质量分层）：
`顶部(≥0.99) → 中部(0.97~0.99) → 边缘(<0.97)`（单源 `_pct_band()`，阈值在 config）；
档内按 `signal_sort_key`（双强>强持续>质量→轮次→额涌→量比）。旧描述性分节
（`_section()`）仍可用但不进主展示。新进组压成一行摘要（无逐行）。
三条边界不变：零新增请求、不给结论、不改落库口径。

**展示涨幅闸（2026-11-30 起默认 5%）**：`percent > CS_DISPLAY_MAX_PERCENT` 的票
不占展示位；与资金闸同款 —— 只过滤展示，不改信号/落库/排序，缺值 fail-open。
`CS_POS_HIGH`（≥12% 判「高位」）仍作画像分档；5% 上限使「高位加速」节恒空，是有意取舍。

**展示资金闸（2026-11-20，11-24 下调至 300 万）**：`main_net <= CS_DISPLAY_MIN_MAIN_NET`
（默认 300 万，严格大于才放行）的票不进终端/面板两组，避免资金不足的票占掉展示位；
当日下跌但主力净流入 >300 万的票保留（只看资金、不看涨跌）。缺值 fail-open 照常展示。`observe` 仍全部落库，排序键也不变 —— 只过滤展示，不制造第二结论源。

## 开关 / CLI

`RTS_CROSSSECTION=0` 整体关闭；`RTS_CROSSSECTION_TTL_SEC` 调快照节流。
离线核对：`python -m scanner.crosssection [--date YYYY-MM-DD] [--json] [--health]`
（只读库、不联网、不改库）；`--health` 的进程内字段是**本 CLI 进程**的初始值，
不代表运行中扫描器的实时状态。
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import math
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from statistics import median
from typing import Any, Mapping

import requests

from scanner import market_extra
from scanner.config import (
    BEIJING_TZ,
    CS_ACT_WINDOW_DAYS,
    CS_AMOUNT_SURGE_WEIGHT,
    CS_BUFFER_ROUNDS,
    CS_DISPLAY_MAX_PERCENT,
    CS_DISPLAY_MIN_MAIN_NET,
    CS_DIVERGENCE_TOL,
    CS_ENABLED,
    CS_FLOW_DELTA_ROUNDS,
    CS_LIMIT_UP_NEAR,
    CS_LIMIT_UP_PCT,
    CS_MIN_AMOUNT,
    CS_NOMINAL_ROUND_SEC,
    CS_P95,
    CS_PERSIST_MIN,
    CS_PICK_ENABLED,
    CS_PICK_MAX_PCT,
    CS_PICK_MIN_SEEN,
    CS_PICK_STICKY_ROUNDS,
    CS_SOURCE,
    CS_SPEED_1_WEIGHT,
    CS_SPEED_3_WEIGHT,
    CS_STALE_RATIO,
    CS_STALE_WARN_INTERVAL_SEC,
    CS_TOP_N,
    CS_TOP_NEW,
    CS_TOP_PERSIST,
    CS_TTL_SEC,
    CS_VOL_RATIO_WEIGHT,
    CS_WARMUP_ROUNDS,
    CS_XQ_CONCURRENCY,
    CS_XQ_PAGE_SIZE,
    CS_XQ_PAGES,
    CS_XQ_RANK_WINDOW,
)
from scanner.crosssection_daily import (
    pick_note,
    select_pick,
)
from scanner.crosssection_store import (  # noqa: F401 - 保留 crosssection 兼容导入面
    _hydrate_act_history,
    _hydrate_persist,
    _load_rows,
    _persist,
    _print_db_health,
    backfill_next_day,
)
from scanner.crosssection_view import (  # noqa: F401 - 同上
    _GROUP_MID,
    _GROUP_NEW,
    _GROUP_PERSIST,
    COLS_CS,
    PCT_BAND_ORDER,
    _consistency,
    _display_flow_ok,
    _display_group,
    _display_pct_ok,
    _flow_gate_note,
    _fmt_main_net,
    _fmt_num,
    _noise_gate_note,
    _pct_band,
    _pct_gate_note,
    _section,
    _signal_row,
    _volume_price,
    count_hidden_by_gate,
    display_ok,
    pick_display_row,
    profile_text,
    signal_sort_key,
)
from scanner.data_source import ak_to_xq
from scanner.db.queries import get_market_extra_snapshot
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES, is_st, to_float

logger = logging.getLogger(__name__)

_np: Any = None
try:
    _np = importlib.import_module("numpy")
except ImportError:  # pragma: no cover - akshare 未安装的极简环境
    _np = None

# Windows GBK 控制台会把中文输出打成 mojibake；`python -m` 独立入口不经过
# unified_scanner 的 stdout 设置，故按项目惯例（unified_scanner.py / backtest.py /
# 各 scripts 同款）在此自设 UTF-8。getattr 模式：重定向/pty 下没有 reconfigure。
if sys.platform == "win32":
    _reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(_reconfigure):
        _reconfigure(encoding="utf-8")

__all__ = [
    "observe",
    "health",
    "format_terminal_block",
    "signal_sort_key",
    "backfill_next_day",
    "latest_quotes",
    "main",
]

# 环形缓冲：主循环单线程写（observe），仅测试/CLI 读。deque 的 maxlen 自动淘汰最旧。
_ring: deque[dict[str, Any]] = deque(maxlen=CS_BUFFER_ROUNDS)
_lock = threading.Lock()
_state: dict[str, Any] = {
    "date": "",
    "last_ts": 0.0,
    "stale_rounds": 0,
    "last_stale_warn_ts": 0.0,
    "last_signals": [],
    #: `last_signals` 是**哪一轮**（HH:MM:SS）产出的。`no_data` 轮不清空 last_signals
    #: （避免一闪就空白），故终端必须交代「下面是上一轮的结果」，不能拿本轮时刻标它。
    "signals_time": "",
    # 「今日优选」候选集（方案 A：粘性窗口后 = 当轮信号 ∪ 粘性票），每轮重算。
    "pick_candidates": [],
    # 当日各票「出现过信号」的轮次数（层内持续性，2026-11-16）。跨日清零。
    "persist": {},
    # 跨日活跃度（2026-12-08）：`act_dates` = 票 → **窗口内**出现过的日期集合
    # （集合里只有窗口内的日期 ⇒ 计数 = len(集合)）；
    # `act_window` = today 之前最近 CS_ACT_WINDOW_DAYS 个「本层有信号的交易日」；
    # `act_ready` = 窗口是否满窗（不满 ⇒ 判据不适用，fail-open 放行）。
    # 跨日事实的**唯一真相是落库表**（`crosssection_signal` 按天保留 CS_KEEP_DAYS 天）
    # ⇒ 每日跨日首轮重新从库里恢复，不持增量状态（重启/隔夜都不丢口径）。
    "act_dates": {},
    "act_window": [],
    "act_ready": False,
    # 粘性窗口（2026-12-08，方案 A）：`sticky` = 票 → {"row": 最近一次在 p95+ 的信号行,
    # "round_no": 当时的轮次序号}；`round_no` = 当日已产出的信号轮次计数（跨日清零）。
    # 用途：票掉出 p95+ 后仍可作为「今日优选」候选（宽限 CS_PICK_STICKY_ROUNDS 轮）。
    "sticky": {},
    "round_no": 0,
    # 个股「重进持续组」计数：离开展示持续组后再次进入 +1（2026-12-02）。
    # seen=当日曾进过持续组，prev=上一轮持续组；两者只用于区分「首次进入」与「回锅」。
    "reentries": {},
    "seen_persist": set(),
    "prev_persist": set(),
    "health": {
        "enabled": CS_ENABLED,
        "state": "no_data",
        "valid_rows": 0,
        "stale_rounds": 0,
        "stale_round": False,
        "divergence": None,
        "max_divergence": None,
        "divergence_samples": 0,
        "divergence_ok": True,
        "native_speed": False,
        "sealed_skipped": 0,
        "buffer_depth": 0,
        "warmup": False,
        "signals": 0,
        "fund_gate_stale": False,
        "p95": CS_P95,
        "round_seq": None,
        "time": None,
        "date": "",
        "last_refresh": None,
    },
}


def _clock() -> float:
    """墙钟秒（测试可 patch；生产 = time.time）。

    时间源刻意收口在模块级函数：交易时段判定、快照时刻、round_seq 全走它，
    测试可 monkeypatch `cs._clock` 回放任意节拍的 6+ 轮快照。
    """
    return time.time()


def _now() -> datetime:
    """北京时间当前时刻。

    `now_beijing()` 定义在 `scanner/config_core.py`（经 `scanner.config` 聚合导出），
    `scanner/utils.py` 里**没有**同名函数；本模块要用可 patch 的假时钟，故用
    `BEIJING_TZ` + `_clock()` 自己组装，与其等价。
    """
    return datetime.fromtimestamp(_clock(), tz=BEIJING_TZ)


def latest_quotes() -> dict[str, dict[str, Any]]:
    """最近一轮横截面有效行快照拷贝（供并列观察层读现价/涨幅，零新增请求）。"""
    with _lock:
        if not _ring:
            return {}
        return {sym: dict(row) for sym, row in _ring[-1]["symbols"].items()}


def _hydrate_reentry_state(
    conn: sqlite3.Connection, date: str, start: int = 0, cutoff: int | None = None
) -> tuple[dict[str, int], set[str], set[str]]:
    """从当日落库轮次恢复「重进持续组」计数（重启/跨日首轮）。

    与写侧同源：只有**当轮进入展示持续组**（persist 累计≥CS_PERSIST_MIN 且过资金/涨幅闸）
    才算一次在位；离开后再次进入 +1，首次进入不计。按 round_seq 逐轮推进，
    persist 优先取当轮落库的进程内计数（m032），NULL 老行回退「截至当前轮」的
    累计数 —— 不用全日总数（后者会把未来轮次当已知）。

    fail-open：表缺失/查询失败 ⇒ 三个空容器，绝不阻断 observe。
    """
    reentries: dict[str, int] = {}
    seen: set[str] = set()
    prev: set[str] = set()
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(crosssection_signal)").fetchall()}
        pcol = ", persist" if "persist" in cols else ""
        rows = conn.execute(
            f"SELECT round_seq, symbol, percent, main_net{pcol} FROM crosssection_signal "  # noqa: S608 - 常量列名拼接
            "WHERE date=? AND round_seq>=? AND round_seq<=? ORDER BY round_seq, symbol",
            (date, start, int(cutoff or 235959)),
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面重进计数恢复失败（退化为从零计数）: %s: %s", type(e).__name__, e)
        return reentries, seen, prev

    grouped: dict[int, list[tuple[str, float | None, float | None, int | None]]] = defaultdict(list)
    for row in rows:
        round_seq, symbol, percent, main_net = row[:4]
        grouped[int(round_seq)].append((str(symbol), percent, main_net, row[4] if len(row) > 4 else None))

    def _seq_seconds(seq: int) -> int:
        return (seq // 10000) * 3600 + (seq // 100 % 100) * 60 + seq % 100

    cum: Counter[str] = Counter()
    last_seq: int | None = None
    for round_seq in sorted(grouped):
        # 整轮无信号时表里没有那一行 ⇒ 不能让 prev 穿过空档，否则「离开后又回来」
        # 会被误判成一直在位。跨过 >1.5 个名义轮距即视为断档。
        if last_seq is not None and _seq_seconds(round_seq) - _seq_seconds(last_seq) > CS_NOMINAL_ROUND_SEC * 1.5:
            prev = set()
        last_seq = round_seq
        shown: set[str] = set()
        for symbol, percent, main_net, stored in grouped[round_seq]:
            cum[symbol] += 1
            # m032：落库进程内计数优先；NULL 老行回退逐轮累计数（不用未来轮次）。
            live = stored if isinstance(stored, int) and stored >= 1 else cum[symbol]
            row = {"persist": live, "percent": percent, "main_net": main_net}
            if _display_group(row) == _GROUP_PERSIST and _display_flow_ok(row) and _display_pct_ok(row):
                shown.add(symbol)
        for symbol in shown - prev:
            if symbol in seen:
                reentries[symbol] = reentries.get(symbol, 0) + 1
            seen.add(symbol)
        prev = shown
    return reentries, seen, prev


def _advance_reentry_counts(reentries: dict[str, int], seen: set[str], prev: set[str], shown: set[str]) -> None:
    """离开展示持续组后再次进入 +1；首次进入不计。调用方持 `_lock`。"""
    for symbol in shown - prev:
        if symbol in seen:
            reentries[symbol] = reentries.get(symbol, 0) + 1
        seen.add(symbol)
    prev.clear()
    prev.update(shown)


# ── 数据源：雪球 screener（2026-11-16 新增，默认源）──
#
# 为什么换源：东财 `ulist.np/get` 是**无参全量**接口 —— 本层要 p95 就必须拉 3000 个
# secid（6 请求/轮）自己算分位，且每轮 force=True 强制新取数 ⇒ 计入 push2 家族
# **IP 级限频**（AGENTS.md 已记这个坑）。2026-11-16 10:58 起整族 TLS 断连，本层哑掉。
#
# 雪球 screener 提供**服务端排序分页**（`order_by=percent5m`），只取前 N 页即可，
# 且 `percent5m` 是原生字段（东财 ulist 根本没有这个字段，f11/f22 恒为 0）。
#
# ⚠ 口径差异（必须记住）：东财是真全市场分位（分母 ~1500），雪球是「前 N 页内位次」
# （分母 `CS_XQ_RANK_WINDOW = CS_XQ_PAGES × CS_XQ_PAGE_SIZE`，默认 15×100=1500，
# 即创业板全集）。尾部（percent5m<=0）拿不到真实分位 —— 但本层只留 >=CS_P95 的票，
# 那部分必落在前 N 页内，故不影响入选集合，只影响展示的分位值。
# 🔴 **翻页必须完整**：中途断页得到的是残缺分母 ⇒ 整轮丢弃（见 `_fetch_from_xueqiu` 尾段）。

_xq_session: Any = None
_xq_lock = threading.Lock()


def _xq_get_session() -> Any:
    """复用 `scanner.api` 的雪球会话（含 WAF 握手兜底 UA 轮试），惰性创建。"""
    global _xq_session
    with _xq_lock:
        if _xq_session is None:
            from scanner import api as _api  # 惰性：避免 import 期依赖重量级模块

            _xq_session = _api.make_session()
    return _xq_session


class _ValidatedSnapshot(dict):
    """雪球路径在取数循环内已完成 `_valid_snapshot` 的字段归一/过滤，带此标记。"""


_xq_workers: tuple[Any, list[Any]] | None = None
_xq_workers_lock = threading.Lock()


def _clone_xq_session(session: Any) -> Any:
    clone = requests.Session()
    clone.trust_env = getattr(session, "trust_env", False)
    clone.headers.update(session.headers)
    clone.cookies.update(session.cookies)
    probe = getattr(session, "proxies", None)
    if isinstance(probe, Mapping):
        clone.proxies.update(probe)
    return clone


def _xq_worker_sessions(session: Any, count: int) -> list[Any]:
    if not isinstance(session, requests.Session):
        return [session] * count
    global _xq_workers
    with _xq_workers_lock:
        if _xq_workers is None or _xq_workers[0] is not session:
            _xq_workers = (session, [_clone_xq_session(session) for _ in range(max(0, count - 1))])
        _main, clones = _xq_workers
        while len(clones) < count - 1:
            clones.append(_clone_xq_session(session))
        for clone in clones[: count - 1]:
            clone.cookies.clear()
            clone.cookies.update(session.cookies)
            clone.headers.clear()
            clone.headers.update(session.headers)
            clone.trust_env = getattr(session, "trust_env", False)
        return [session, *clones[: count - 1]]


def _xq_fetch_page(session: Any, page: int) -> list[dict] | None:
    try:
        resp = session.get(
            "https://stock.xueqiu.com/v5/stock/screener/quote/list.json",
            params={
                "page": page,
                "size": CS_XQ_PAGE_SIZE,
                "order": "desc",
                "order_by": "percent5m",
                "market": "CN",
                "type": "cyb",
            },
            timeout=15,
        )
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面雪球取数失败（第 %d 页）: %s: %s", page, type(e).__name__, e)
        return None
    if resp.status_code != 200:
        logger.warning("横截面雪球取数 HTTP %s（第 %d 页）", resp.status_code, page)
        return None
    try:
        payload = resp.json()
    except ValueError as e:
        logger.warning("横截面雪球取数非 JSON（第 %d 页）: %s", page, e)
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    return list((data.get("list") if isinstance(data, dict) else None) or [])


def _absorb_xq_rows(out: dict[str, dict], rows: list[dict]) -> None:
    for row in rows:
        sym = _normalize_symbol(row.get("symbol"))
        if not sym:
            continue
        name = str(row.get("name") or "")
        if is_st(name):
            continue
        price = _fast_float(row.get("current"))
        volume = _fast_float(row.get("volume"))
        amount = _fast_float(row.get("amount"))
        if price is None or volume is None or amount is None:
            continue
        if price <= 0 or volume <= 0 or amount <= 0:
            continue
        pct = _fast_float(row.get("percent"), 0.0) or 0.0
        out[sym] = {
            "price": price,
            "percent": pct,
            "volume": volume,
            "amount": amount,
            "vol_ratio": _fast_float(row.get("volume_ratio")),
            "name": name,
            "percent5m": _fast_float(row.get("percent5m")),
            "turnover": _fast_float(row.get("turnover_rate")),
            "main_net": None,
            "float_cap": _fast_float(row.get("float_market_capital")),
        }


def _xq_result(out: dict[str, dict], failed_page: int | None) -> dict[str, dict]:
    if failed_page is not None and out:
        logger.warning(
            "横截面雪球取数中断（第 %s 页失败，已取 %d 只 / 全集 %d） ⇒ 本轮整轮丢弃、不产出信号",
            failed_page,
            len(out),
            CS_XQ_RANK_WINDOW,
        )
        return {}
    return out


def _fetch_from_xueqiu() -> dict[str, dict]:
    """从雪球 screener 取创业板 `percent5m` 降序前 N 页。

    **失败契约**：网络/HTTP/非 JSON 失败一律返回 `{}`（不抛）；若已取到部分页才失败，
    同样返回 `{}` —— 截断的全集不能当全集用（分位分母被砍 ⇒ 凭空 p95+；`persist`
    当日单调累计不回退 ⇒ 假信号全天污染优选池）。空页 = 末页，**正常结束**。

    返回结构与东财路径**完全同形**（`{6位码或xq符号: 报价dict}`），供下游
    `_valid_snapshot` / `_speed_pct` 等原样消费 —— 这是换源不改口径的关键。

    雪球行字段 → 本层字段映射：
      `percent5m`  → `percent5m`（**原生涨速**，无需环形缓冲差分）
      `percent`    → `percent`（当日涨幅）
      `current`    → `price`    `amount` → `amount`
      `volume`     → `volume`   `volume_ratio` → `vol_ratio`
      `turnover_rate` → `turnover`
      `main_net_inflows` → **不映射**（2026-11-20：实测非东财 f62 口径，见模块 docstring；
        主力资金统一在 `observe()` 里从 `market_extra_cache` 的 f62 补）
      `float_market_capital` → `float_cap`
    另带 `name`，与东财 f14 同用途。
    """
    session = _xq_get_session()
    out: dict[str, dict] = _ValidatedSnapshot()
    max_pages = max(1, CS_XQ_PAGES)
    window = CS_XQ_RANK_WINDOW
    rows1 = _xq_fetch_page(session, 1)
    if rows1 is None:
        return {}
    if not rows1:
        return out
    _absorb_xq_rows(out, rows1)
    if len(out) >= window or max_pages <= 1:
        return out
    failed_page: int | None = None
    concurrency = max(1, int(CS_XQ_CONCURRENCY))
    use_concurrent = (
        concurrency > 1
        and len(rows1) >= CS_XQ_PAGE_SIZE
        and isinstance(session, requests.Session)
    )
    if not use_concurrent:
        for page in range(2, max_pages + 1):
            rows = _xq_fetch_page(session, page)
            if rows is None:
                failed_page = page
                break
            if not rows:
                break
            _absorb_xq_rows(out, rows)
            if len(out) >= window:
                break
        return _xq_result(out, failed_page)
    workers = _xq_worker_sessions(session, concurrency)
    pages = list(range(2, max_pages + 1))
    pos = 0
    while pos < len(pages):
        batch = pages[pos : pos + concurrency]
        batch_workers = workers[: len(batch)]
        if len(batch) == 1:
            results = [_xq_fetch_page(batch_workers[0], batch[0])]
        else:
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = [pool.submit(_xq_fetch_page, worker, page) for worker, page in zip(batch_workers, batch, strict=True)]
                results = [f.result() for f in futures]
        stop = False
        for page, rows in zip(batch, results, strict=True):
            if rows is None:
                failed_page = page
                stop = True
                break
            if not rows:
                stop = True
                break
            _absorb_xq_rows(out, rows)
            if len(out) >= window:
                stop = True
                break
        if stop:
            break
        pos += len(batch)
    return _xq_result(out, failed_page)

    return out


def fetch_crosssection_snapshot(*, force: bool = False) -> dict[str, dict]:
    """**本层取数唯一入口**：按 `CS_SOURCE` 选择源，返回同形快照。

    - `xueqiu`（默认）：雪球 screener 服务端排序，`CS_XQ_PAGES` 页/轮（默认 15 页
      = 创业板全集），原生 percent5m；**任一页失败即整轮丢弃**（残缺分母不可用）。
    - `eastmoney`：东财 ulist 全量 + 本地环形缓冲差分（旧路径，保留可回退）。
    """
    if CS_SOURCE == "eastmoney":
        return fetch_fund_flow_rank(force=force)
    return _fetch_from_xueqiu()


def fetch_fund_flow_rank(*, force: bool = False) -> dict[str, dict]:
    """取数接缝（模块级引用，测试可直接 monkeypatch 本函数或 market_extra 同名函数）。

    动态委派而非 import 期快照绑定：生产只走 `market_extra` 现有 URL/字段/批次/代理
    绕过，`force=True` 跳过 300s 进程 TTL 且结果仍写回 `_ff_cache` ⇒ 本轮稍后
    `collect_market_extra()` 命中同一份快照，零额外网络请求。
    """
    return market_extra.fetch_fund_flow_rank(force=force)


def _normalize_symbol(raw: Any) -> str:
    """6 位码 / xq 符号 → `SZ300001`（复用 `ak_to_xq`，与 market_extra 同映射）。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    return ak_to_xq(s)


def _fast_float(v: Any, default: float | None = None) -> float | None:
    """`to_float` 的热路径快形：JSON 数值直接走 float/int 分支，其余回退单源实现。"""
    t = type(v)
    if t is float:
        return v if math.isfinite(v) else default
    if t is int:
        return float(v)
    return to_float(v, default)


def _valid_snapshot(payload: dict[str, dict]) -> dict[str, dict[str, Any]]:
    """东财全集 payload → 有效行 `{symbol: 报价}`。

    量纲字段（price/volume/amount）挡 `<=0`：0 值 = 停牌 / 未发行 / 无成交，
    既不该参与横截面分位，也不该当标准差的分母。
    ST/*ST/退市整理期票同样在入口剔除（`utils.is_st` 单源，与主线/飙升区同口径）：
    不进环形缓冲、不占分位分母、不落库、不展示。两条取数路径都汇入这里。
    """
    out: dict[str, dict[str, Any]] = {}
    tf = _fast_float
    is_st_fn = is_st
    normalize = _normalize_symbol
    for code, row in payload.items():
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        if is_st_fn(name):
            continue
        price = tf(row.get("price"))
        volume = tf(row.get("volume"))
        amount = tf(row.get("amount"))
        if price is None or volume is None or amount is None:
            continue
        if price <= 0 or volume <= 0 or amount <= 0:
            continue
        pct = tf(row.get("percent"))
        out[normalize(code)] = {
            "price": price,
            "percent": pct if pct is not None else 0.0,
            "volume": volume,
            "amount": amount,
            "vol_ratio": tf(row.get("vol_ratio")),
            "name": name,
            # 雪球原生 5 分钟涨速（东财路径恒为 None）。保留原始值供 _native_speed。
            "percent5m": tf(row.get("percent5m")),
            # 当日主力净额（元）：东财路径 rows 本就带 f62；雪球路径不带，
            # 由 observe() 从 market_extra_cache 合并。只进画像/展示，不进评分。
            "main_net": tf(row.get("main_net")),
        }
    return out


def _merge_main_net_f62(conn: sqlite3.Connection, symbols: dict[str, dict[str, Any]], date: str) -> int:
    """把 `market_extra_cache` 的东财 f62 合并进快照 `main_net`，返回填入条数。

    为什么不以快照自带字段为准（2026-11-20 实测）：雪球 screener 的
    `main_net_inflows` 与 f62 在同日 57 只信号票里 42% 符号相反、量级系统性偏大，
    也不是雪球自身 `capital/history.json` 的当日净额 ⇒ 不是「主力净额」口径，
    已从 `_fetch_from_xueqiu` 的映射中剔除。东财回退路径的 `main_net` 本就是 f62。

    合并规则：**快照已有非 None 值就保留**（东财路径已有本轮新鲜 f62），只把 None
    填上 DB 当日 f62（雪球路径）；DB 无值则留 None ⇒ 画像「资金—」、展示资金闸
    fail-open。只读库、零新增请求，与 B 段共用 `get_market_extra_snapshot`。
    """
    flow = get_market_extra_snapshot(conn, "fund_flow", as_of=date, copy=False)
    filled = 0
    for sym, row in symbols.items():
        if row.get("main_net") is not None:
            continue
        payload = flow.get(sym)
        if not payload:
            continue
        net = to_float(payload.get("main_net"), None)
        if net is not None:
            row["main_net"] = net
            filled += 1
    return filled


def _main_net_delta_for(
    rounds: list[dict[str, Any]], symbols: list[str], back: int = CS_FLOW_DELTA_ROUNDS
) -> dict[str, tuple[float, int] | None]:
    """只对给定 `symbols` 计算近 N 轮新增主力净额（供落库合格集使用）。"""
    out: dict[str, tuple[float, int] | None] = {}
    if back <= 0 or not rounds:
        return out
    current = rounds[-1]["symbols"]
    for sym in symbols:
        row = current.get(sym) or {}
        cur = to_float(row.get("main_net"), None)
        out[sym] = None
        if cur is None:
            continue
        for i in range(back, 0, -1):
            if len(rounds) <= i:
                continue
            base_row = rounds[-(i + 1)]["symbols"].get(sym) or {}
            base = to_float(base_row.get("main_net"), None)
            if base is not None:
                out[sym] = (cur - base, i)
                break
    return out


def _main_net_delta(
    rounds: list[dict[str, Any]], back: int = CS_FLOW_DELTA_ROUNDS
) -> dict[str, tuple[float, int] | None]:
    """近 N 轮新增主力净额（当日累计 f62 的快照差分）→ `{symbol: (增量, 实际轮距)}`。

    为什么是差分：`main_net` 是当日**累计**净额，单看它分不清「早盘一笔大单撑着」
    和「最近还在持续流入」。用本层 ring 已有快照相减即得区间新增，零新增请求。

    基准选择：**优先 back 轮前**；该票在那轮没 f62（如每交易日首轮缓存尚未落库）
    则向前回退到最近有值的轮次，返回真实轮距供画像如实标注 —— 不谎称「近5轮」。
    当前轮缺 f62 ⇒ None（fail-open，画像不追加该段）。跨日 ring 已 clear，不跨日。
    `back <= 0` 时整段关闭（配置回滚，等价改动前行为）。
    """
    if back <= 0 or not rounds:
        return {}
    return _main_net_delta_for(rounds, list(rounds[-1]["symbols"]), back=back)


def _speed_pct(cur: float, then: float, elapsed: float, rounds_n: int) -> float | None:
    """`rounds_n` 轮窗口的等效涨跌幅（%）。

    「现价相对 N 轮前变化百分比」按**实际经过秒数**折算到 N 分钟标准窗口：
    `pct × (N × 名义单轮秒数 / elapsed)`。60s/轮时系数 = 1（就是累计涨跌幅）；
    90s/轮时系数 = 60/90，避免把 90 秒的涨幅当成 1 分钟涨速。
    `elapsed<=0`（时钟回拨/同秒快照）或价格非正 ⇒ 不可用。
    """
    if elapsed <= 0 or cur <= 0 or then <= 0 or rounds_n <= 0:
        return None
    nominal = rounds_n * CS_NOMINAL_ROUND_SEC
    return (cur / then - 1.0) * 100.0 * (nominal / elapsed)


def _speed(symbols: dict[str, dict], prior: dict[str, dict], elapsed: float, rounds_n: int) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for sym, row in symbols.items():
        prev = prior.get(sym)
        out[sym] = _speed_pct(row["price"], prev["price"], elapsed, rounds_n) if prev else None
    return out


def _limit_up_price(row: dict) -> float | None:
    """由 `price` 与 `percent` **反推**该票涨停价（**纯层内**，不借外部数据）。

    推导：`percent = (price / prev_close - 1) * 100`
    ⇒ `prev_close = price / (1 + percent/100)`
    ⇒ `涨停价 = prev_close * (1 + CS_LIMIT_UP_PCT/100)`

    精度实测（2026-11-16，已封板票）：领湃科技反推涨停价 27.83 = 其现价 27.83，
    北鼎股份 8.60 = 8.60 ⇒ 误差 < 0.01 元。故无需额外取 `prev_close` 字段
    （雪球 screener 也不直接给昨收）。

    `percent <= -100`（异常值）或价格非正 ⇒ None（不参与判定，fail-open 放行）。
    """
    price = row.get("price")
    pct = row.get("percent")
    if not isinstance(price, (int, float)) or not isinstance(pct, (int, float)):
        return None
    if not math.isfinite(price) or not math.isfinite(pct) or price <= 0:
        return None
    denom = 1.0 + pct / 100.0
    if denom <= 1e-6:
        return None
    return price / denom * (1.0 + CS_LIMIT_UP_PCT / 100.0)


def _is_limit_up_sealed(row: dict) -> bool:
    """是否**已封涨停**（现价 ≥ 涨停价 × CS_LIMIT_UP_NEAR）。

    为什么剔除：封板后价格不再变动（`percent5m=0`），但量比极高仍能把复合分顶到
    p95 以上 ⇒ 持续占据观察位。**买不进的东西不该占观察位**。
    """
    limit = _limit_up_price(row)
    if limit is None:
        return False
    return row["price"] >= limit * CS_LIMIT_UP_NEAR


def _native_speed(symbols: dict[str, dict]) -> dict[str, float | None]:
    """**雪球原生 5 分钟涨速**（`percent5m`），无则 None。

    东财路径没有这个字段（f11/f22 实测恒为 0），只能靠环形缓冲差分估算，
    并且必须等满 `CS_WARMUP_ROUNDS=6` 轮才出第一个 `speed_5`。
    雪球直接给 ⇒ **本层不再需要预热**（这是换源最大的实收益，不只是省请求）。

    ⚠ 语义对齐：`percent5m` 是「5 分钟涨速」，对应本地 5 轮窗口（60s/轮）。
    本地把它填进 `speed_5`；`speed_1`/`speed_3` 仍由差分算（雪球只给 5 分钟档）。
    ```
    """
    out: dict[str, float | None] = {}
    for sym, row in symbols.items():
        v = row.get("percent5m")
        out[sym] = v if isinstance(v, (int, float)) and math.isfinite(v) else None
    return out


def _amount_surge_one(sym: str, snapshots: list[dict[str, dict]]) -> float | None:
    """单个 symbol 的成交额增量比（公式与 `_amount_surge` 逐字一致）。"""
    if len(snapshots) < 5:
        return None
    amounts: list[float] = []
    for snap in snapshots[-5:]:
        r = snap.get(sym)
        if not r or r["amount"] <= 0:
            return None
        amounts.append(r["amount"])
    d1 = amounts[4] - amounts[3]
    avg_past = ((amounts[3] - amounts[2]) + (amounts[2] - amounts[1]) + (amounts[1] - amounts[0])) / 3.0
    return d1 / avg_past if avg_past > 0 else None


def _amount_surge(symbols: dict[str, dict], rounds: list[dict[str, dict]]) -> dict[str, float | None]:
    """本轮成交额增量 ÷ 过去 3 轮平均增量（`rounds` = 最近 5 轮，末位为本轮）。

    `amount` 是**当日累计**，故增量必须用相邻两轮差。分母 ≤0（横盘/早盘首分钟）
    或历史不足 → None（z-score 里当 0，不虚构一个「暴增」）。
    """
    if len(rounds) < 5:
        return dict.fromkeys(symbols)
    return {sym: _amount_surge_one(sym, rounds) for sym in symbols}


def _zscore(values: dict[str, float | None]) -> dict[str, float]:
    """按**当轮全部有效行**做 z-score；缺项的值当 0 一并进均值/标准差总体。

    `std≈0`（全市场读数相同）或样本 <2 ⇒ 全 0，避免除零把噪声放大成信号。
    """
    cleaned = {k: (v if v is not None and math.isfinite(v) else 0.0) for k, v in values.items()}
    population = list(cleaned.values())
    if len(population) < 2:
        return dict.fromkeys(values, 0.0)
    mean = sum(population) / len(population)
    std = math.sqrt(sum((v - mean) ** 2 for v in population) / len(population))
    if std <= 1e-12:
        return dict.fromkeys(values, 0.0)
    return {k: (v - mean) / std for k, v in cleaned.items()}


def _percentile_ranks(scores: dict[str, float]) -> dict[str, float]:
    """横截面分位 = 严格低于本票的有效行占比；并列取**保守侧**（同一分位）。

    n=1 时退化为 1.0（只有一只票，它既是第一也是最后；预热后实际不会发生）。
    """
    ordered = sorted(scores.items(), key=lambda kv: kv[1])
    n = len(ordered)
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and ordered[j + 1][1] == ordered[i][1]:
            j += 1
        pct = (i / (n - 1)) if n > 1 else 1.0
        for k in range(i, j + 1):
            out[ordered[k][0]] = pct
        i = j + 1
    return out


def _attach_round_arrays(entry: dict[str, Any]) -> None:
    """把一轮快照的数值列预提取为 numpy 数组（同轮 ring 后续多窗口复用）。"""
    if _np is None or "_syms" in entry:
        return
    symbols = entry["symbols"]
    # 按 symbol 排序：相邻轮全集基本不变 ⇒ 排序后逐元素对齐可直接复用同一索引，
    # 免掉每轮 8 次逐票 dict 查找（xq 页序按 percent5m 排，每轮都在变）。
    syms = sorted(symbols)
    rows = [symbols[sym] for sym in syms]
    n = len(syms)
    np = _np
    entry["_syms"] = syms
    entry["_pos"] = {sym: i for i, sym in enumerate(syms)}
    entry["_price"] = np.fromiter((r["price"] for r in rows), dtype=float, count=n)
    entry["_amount"] = np.fromiter((r["amount"] for r in rows), dtype=float, count=n)
    entry["_vr"] = np.fromiter(
        (r["vol_ratio"] if r.get("vol_ratio") is not None else np.nan for r in rows),
        dtype=float,
        count=n,
    )
    entry["_native"] = np.fromiter(
        (r["percent5m"] if r.get("percent5m") is not None else np.nan for r in rows),
        dtype=float,
        count=n,
    )


def _align_indices(entry: dict[str, Any], syms: list[str], n: int) -> Any:
    np = _np
    pos = entry["_pos"]
    return np.fromiter((pos.get(sym, -1) for sym in syms), dtype=np.intp, count=n)


def _fast_round_pcts(
    rounds: list[dict[str, Any]],
    now_ts: float,
    depth: int,
) -> dict[str, float] | None:
    """numpy 向量化版 `speeds → surges → zscore → scores → percentile`。

    与下方慢路径（逐符号 dict 实现）共享同一套公式与权重；输出只用于排序/筛选，
    落库信号字段仍按合格集逐票用原公式重算（保证写入值逐字节不变）。
    `numpy` 不可用时返回 None，调用方走原 dict 路径。
    """
    if _np is None or not rounds:
        return None
    for entry in rounds:
        _attach_round_arrays(entry)
    np = _np
    cur_entry = rounds[-1]
    syms = cur_entry["_syms"]
    n = len(syms)
    if n == 0:
        return {}
    prices = cur_entry["_price"]

    def _speed_array(entry: dict[str, Any], elapsed: float, rounds_n: int) -> Any:
        arr = np.full(n, np.nan)
        if elapsed <= 0 or rounds_n <= 0:
            return arr
        if entry["_syms"] == syms:
            then = entry["_price"]
            valid = (then > 0) & (prices > 0)
        else:
            idx = _align_indices(entry, syms, n)
            good = idx >= 0
            then = np.ones(n)
            if good.any():
                then[good] = entry["_price"][idx[good]]
            valid = good & (then > 0) & (prices > 0)
        if valid.any():
            factor = (rounds_n * CS_NOMINAL_ROUND_SEC) / elapsed
            arr[valid] = (prices[valid] / then[valid] - 1.0) * 100.0 * factor
        return arr

    def _diff_array(back: int, rounds_n: int) -> Any:
        if depth < back + 1:
            return np.full(n, np.nan)
        prior_round = rounds[-(back + 1)]
        return _speed_array(prior_round, now_ts - prior_round["ts"], rounds_n)

    s1 = _diff_array(1, 1)
    s3 = _diff_array(3, 3)
    s5 = _diff_array(5, 5)
    native = cur_entry["_native"]
    s5 = np.where(np.isfinite(native), native, s5)

    surge = np.full(n, np.nan)
    if len(rounds) >= 5:
        amounts = np.empty((5, n), dtype=float)
        ok = np.ones(n, dtype=bool)
        for k, entry in enumerate(rounds[-5:]):
            if entry["_syms"] == syms:
                vals = entry["_amount"]
            else:
                idx = _align_indices(entry, syms, n)
                good = idx >= 0
                vals = np.zeros(n)
                if good.any():
                    vals[good] = entry["_amount"][idx[good]]
                ok &= good
            ok &= vals > 0
            amounts[k] = vals
        if ok.any():
            d1 = amounts[4] - amounts[3]
            avg_past = ((amounts[3] - amounts[2]) + (amounts[2] - amounts[1]) + (amounts[1] - amounts[0])) / 3.0
            surge = np.where(ok & (avg_past > 0), d1 / avg_past, np.nan)

    vr = cur_entry["_vr"]

    def _z(arr: Any) -> Any:
        a = np.where(np.isfinite(arr), arr, 0.0)
        if n < 2:
            return np.zeros(n)
        mean = float(a.mean())
        std = math.sqrt(float(((a - mean) ** 2).sum()) / n)
        if std <= 1e-12:
            return np.zeros(n)
        return (a - mean) / std

    z1 = _z(s1)
    z3 = _z(s3)
    za = _z(surge)
    zv = _z(vr)
    scores = CS_SPEED_1_WEIGHT * z1 + CS_SPEED_3_WEIGHT * z3 + CS_AMOUNT_SURGE_WEIGHT * za + CS_VOL_RATIO_WEIGHT * zv
    order = np.argsort(scores, kind="stable")
    ordered = scores[order]
    if n > 1:
        first = np.empty(n, dtype=bool)
        first[0] = True
        first[1:] = ordered[1:] != ordered[:-1]
        starts = np.flatnonzero(first)
        counts = np.diff(np.append(starts, n))
        group_pcts = starts.astype(float) / (n - 1)
        ranked = np.repeat(group_pcts, counts)
    else:
        ranked = np.ones(1)
    pcts_arr = np.empty(n)
    pcts_arr[order] = ranked
    return {sym: float(pcts_arr[i]) for i, sym in enumerate(syms)}


def _speed_for_symbol(
    rounds: list[dict[str, Any]],
    sym: str,
    row: dict[str, Any],
    now_ts: float,
    depth: int,
    back: int,
    rounds_n: int,
) -> float | None:
    if depth < back + 1:
        return None
    prior_round = rounds[-(back + 1)]
    prev = prior_round["symbols"].get(sym)
    if not prev:
        return None
    return _speed_pct(row["price"], prev["price"], now_ts - prior_round["ts"], rounds_n)


def _is_stale(prev: dict[str, dict], cur: dict[str, dict]) -> bool:
    """≥CS_STALE_RATIO 的有效行 (price, volume) 与上轮完全相同 ⇒ 上游快照未更新。"""
    if not cur or not prev:
        return False
    same = 0
    for sym, row in cur.items():
        p = prev.get(sym)
        if p and row["price"] == p["price"] and row["volume"] == p["volume"]:
            same += 1
    return same / len(cur) >= CS_STALE_RATIO


def _cross_source_divergence(
    board: dict[str, dict], symbols: dict[str, dict]
) -> tuple[float | None, float | None, int]:
    """榜内票的雪球现价/涨幅 vs 东财 price/percent 的绝对偏差。

    返回 `(中位偏差, 最大偏差, 样本数)`；单位统一为 %（现价取相对偏差、涨幅取
    绝对百分点差）。榜空 / 无重叠票 / 无可用字段 ⇒ `(None, None, 0)`，明确表示
    「本项未校验」，不是「偏差为 0」。中位偏差用于 `CS_DIVERGENCE_TOL` 告警，
    最大偏差进 `health()`（设计要求的「最大跨源价差」）。
    """
    devs: list[float] = []
    for sym, item in board.items():
        row = symbols.get(sym)
        if not row:
            continue
        bp = to_float(item.get("current"), None)
        if bp is not None and bp > 0 and row["price"] > 0:
            devs.append(abs(bp - row["price"]) / row["price"] * 100.0)
        bpct = to_float(item.get("percent"), None)
        if bpct is not None:
            devs.append(abs(bpct - row["percent"]))
    if not devs:
        return None, None, 0
    return median(devs), max(devs), len(devs)


def _board_map(board_items: list[dict] | None) -> dict[str, dict]:
    """雪球榜原始项 → `{SZxxxxxx: item}`；兼容 6 位码与带前缀符号。"""
    out: dict[str, dict] = {}
    for it in board_items or ():
        if not isinstance(it, dict):
            continue
        # 雪球榜原始项用 symbol；兼容只给 code / 6 位纯码的调用方。
        sym = _normalize_symbol(it.get("symbol") or it.get("code"))
        if sym:
            out[sym] = it
    return out


def _stale_warn(now_ts: float, count: int) -> None:
    """陈旧告警限频（上游卡住时会每轮陈旧，不能每 60s 刷一条）。"""
    if now_ts - float(_state.get("last_stale_warn_ts") or 0.0) < CS_STALE_WARN_INTERVAL_SEC:
        return
    _state["last_stale_warn_ts"] = now_ts
    logger.warning("横截面快照陈旧：与上一轮几乎完全相同（累计 %d 轮），本轮不产出信号", count)


def _set_health(**kw: Any) -> dict:
    with _lock:
        h = dict(_state["health"])
        h.update(kw)
        _state["health"] = h
        return dict(h)


def observe(conn: sqlite3.Connection, board_items: list[dict] | None = None) -> dict:
    """每轮调用一次：取快照 → 入环形缓冲 → 算横截面异动 → 落库 p95+ 榜外信号。

    返回健康摘要 dict（同时更新 `health()`）。非交易时段 / 关闭 / 节流窗口内 → no-op。
    失败（网络/DB）由调用方按 fail-open 兜住；本函数不吞编程错误。
    """
    if not CS_ENABLED:
        return _set_health(enabled=False, state="disabled")

    now = _now()
    today = now.date().isoformat()
    if not is_trading_time(now):
        return _set_health(enabled=True, state="non_trading", date=today)

    now_ts = _clock()
    with _lock:
        same_day = _state["date"] == today
        last_ts = float(_state["last_ts"] or 0.0)
        depth = len(_ring)
    if same_day and depth and now_ts - last_ts < CS_TTL_SEC:
        return _set_health(enabled=True, state="throttled", date=today)

    # 跨日重置：昨天的快照不能参与今天的差分（隔夜缺口会把跳空误读成 1 分钟涨速）。
    # `persist` 从 DB 恢复（2026-11-19）：盘中午重启时当日轮次已在 `crosssection_signal`，
    # 不恢复 ⇒ 「持续」组要重新攒满 CS_PERSIST_MIN 轮才出现（用户实测：每次重启持续组就空）。
    with _lock:
        if _state["date"] != today:
            _ring.clear()
            _state["date"] = today
            _state["stale_rounds"] = 0
            _state["last_signals"] = []
            _state["signals_time"] = ""
            _state["persist"] = _hydrate_persist(conn, today)
            _state["reentries"], _state["seen_persist"], _state["prev_persist"] = _hydrate_reentry_state(conn, today)
            # 跨日活跃度（2026-12-08）：窗口 = today 之前最近 CS_ACT_WINDOW_DAYS 个
            # 「本层有信号的交易日」；满窗才算判据可判，不满 ⇒ fail-open 放行
            # （不静默把「历史不足」读成「0 天活跃」，也不静默清空优选池）。
            act_dates, act_window, act_ready = _hydrate_act_history(conn, today, CS_ACT_WINDOW_DAYS)
            _state["act_dates"] = act_dates
            _state["act_window"] = act_window
            _state["act_ready"] = act_ready
            # 粘性窗口（2026-12-08）：当日累计轮次从 0 起算（跨日清零）。
            # 「票→最近一次在 p95+ 的行」不需要恢复：它只在**当日**有用，
            # 而当日轮次本来就逐轮累积在内存里（跨日首轮为空 ⇒ 无粘性票，符合预期）。
            _state["sticky"] = {}
            _state["round_no"] = 0
            if not act_ready:
                logger.info(
                    "横截面跨日活跃窗口不足 %d 个交易日（本轮不启用该判据）：已有 %d 天",
                    CS_ACT_WINDOW_DAYS,
                    len(act_window),
                )
            # 优选池**无需恢复**：它每轮由当轮 signals 现算（判据只用 persist/percent/
            # 跨日活跃天数，前两者已由 `_hydrate_persist` 从库回填、后者由上面算出）
            # ⇒ 重启不丢口径，也不再持内存状态。

    board = _board_map(board_items)
    if board:
        # 把榜内票并入本轮取数域（不新增请求路径，只是 secids 清单）：①榜内主板票
        # 本就在 market_extra 的既有取数语义内（collect_market_extra 同款注册）；
        # ②若等 collect_market_extra 稍后注册，`fetch_fund_flow_rank(force=True)` 刚写
        # 的缓存会因「注册码 ⊄ 上次拉取域」失效 ⇒ 同轮多打一次全集请求。先注册即消除。
        market_extra.register_fund_flow_codes(board.keys())

    payload = fetch_crosssection_snapshot(force=True)
    symbols = payload if isinstance(payload, _ValidatedSnapshot) else _valid_snapshot(payload)
    # 主力资金单源（2026-11-20）：雪球 screener 的 main_net_inflows 非 f62 口径，
    # 从主循环每轮已在写的 market_extra_cache 补当日 f62（零新增请求，缺失 fail-open）。
    _merge_main_net_f62(conn, symbols, today)
    # 资金闸失效可见：f62 快照整轮缺失（榜空轮 collect_market_extra 不跑）时，
    # 资金闸/优选资金门槛全部 fail-open 放行。此前静默，用户会把「没数据」读成
    # 「没被剔」。只判「全缺」——部分缺失仍按原 fail-open 逐票处理，不改口径。
    fund_gate_stale = bool(symbols) and all(r.get("main_net") is None for r in symbols.values())
    if fund_gate_stale:
        logger.warning("横截面当日 f62 快照缺失，本轮资金闸未生效（fail-open）")

    stamp = now.strftime("%H:%M:%S")
    refreshed = now.strftime("%Y-%m-%d %H:%M:%S")
    divergence, max_divergence, div_samples = _cross_source_divergence(board, symbols)
    divergence_ok = divergence is None or divergence <= CS_DIVERGENCE_TOL
    if not divergence_ok:
        logger.warning(
            "横截面跨源价差偏大：中位偏差 %.2f%% > 容忍 %.2f%%（榜内样本 %d 只）",
            divergence,
            CS_DIVERGENCE_TOL,
            div_samples,
        )

    # 有效行 0 只 = 上游取数失败或全市场停牌：不入缓冲（没有可比较的截面），
    # 也不产出信号；健康摘要留痕，避免把「没取到」读成「没有异动」。
    if not symbols:
        return _set_health(
            enabled=True,
            state="no_data",
            date=today,
            time=stamp,
            valid_rows=0,
            buffer_depth=len(_ring),
            last_refresh=refreshed,
            signals=0,
            divergence=divergence,
            max_divergence=max_divergence,
            divergence_samples=div_samples,
            divergence_ok=divergence_ok,
            fund_gate_stale=fund_gate_stale,
        )

    with _lock:
        prev_snapshot = _ring[-1]["symbols"] if _ring else {}
        stale = _is_stale(prev_snapshot, symbols)
        if stale:
            _state["stale_rounds"] = int(_state["stale_rounds"]) + 1
        stale_rounds = int(_state["stale_rounds"])
        # 陈旧轮同样入缓冲：设计是「每轮存一份快照」，只是不产出信号。
        entry = {"ts": now_ts, "symbols": symbols}
        _attach_round_arrays(entry)
        _ring.append(entry)
        _state["last_ts"] = now_ts
        rounds = list(_ring)
        depth = len(_ring)
    if stale:
        _stale_warn(now_ts, stale_rounds)

    signals: list[dict[str, Any]] = []
    sealed_skipped = 0
    now_seq = int(now.strftime("%H%M%S"))
    round_seq = now_seq
    cur_native: dict[str, float | None] | None = None
    if _np is not None and rounds:
        has_native = (
            bool(_np.isfinite(rounds[-1]["_native"]).any())
            if "_native" in rounds[-1]
            else bool(any(v is not None for v in _native_speed(rounds[-1]["symbols"]).values()))
        )
    else:
        cur_native = _native_speed(rounds[-1]["symbols"]) if rounds else {}
        has_native = any(v is not None for v in cur_native.values())
    # 雪球源给原生 percent5m ⇒ **不需要预热**（东财路径仍需 CS_WARMUP_ROUNDS 轮攒差分）。
    warm = has_native or depth >= CS_WARMUP_ROUNDS
    if warm and not stale:
        cur_round = rounds[-1]["symbols"]
        fast_pcts = _fast_round_pcts(rounds, now_ts, depth)
        speeds1: dict[str, float | None] | None = None
        speeds3: dict[str, float | None] | None = None
        speeds5: dict[str, float | None] | None = None
        surges: dict[str, float | None] | None = None
        snapshots5: list[dict[str, dict]] = [r["symbols"] for r in rounds[-5:]]
        if fast_pcts is not None:
            pcts = fast_pcts
        else:
            # elapsed 一律取**相邻快照实际墙钟差**（不假定 60s）；N 轮窗口 = 当前与
            # N 轮前快照的差值，等价于逐轮经过秒数累加。
            # 深度不足时（雪球首轮）短窗口取 None，_zscore 里当 0 参与。
            def _diff_win(back: int, n: int) -> dict[str, float | None]:
                if depth < back + 1:
                    return dict.fromkeys(cur_round)
                prior = rounds[-(back + 1)]["symbols"]
                return _speed(cur_round, prior, now_ts - rounds[-(back + 1)]["ts"], n)

            if cur_native is None:
                cur_native = _native_speed(rounds[-1]["symbols"])
            speeds1 = _diff_win(1, 1)
            speeds3 = _diff_win(3, 3)
            speeds5 = _diff_win(5, 5)
            # 原生值优先（雪球 percent5m = 5 分钟涨速 ⇒ 填 speed_5 同档）
            for sym, v in cur_native.items():
                if v is not None:
                    speeds5[sym] = v
            surges = _amount_surge(cur_round, snapshots5)
            z1 = _zscore(speeds1)
            z3 = _zscore(speeds3)
            za = _zscore(surges)
            zv = _zscore({sym: row["vol_ratio"] for sym, row in cur_round.items()})
            scores = {
                sym: CS_SPEED_1_WEIGHT * z1[sym]
                + CS_SPEED_3_WEIGHT * z3[sym]
                + CS_AMOUNT_SURGE_WEIGHT * za[sym]
                + CS_VOL_RATIO_WEIGHT * zv[sym]
                for sym in cur_round
            }
            pcts = _percentile_ranks(scores)
        sealed_skipped = 0
        # 先累计本轮各票的持续性（在过滤前计数：只要本轮进了 p95+ 就算一次出现）。
        with _lock:
            persist_counts = _state["persist"]
            # 跨日活跃天数（2026-12-08）：窗口内该票出现过的**日期数**。
            # 窗口不满（跨日历史不足）⇒ None = 判据不适用（调用方 fail-open 放行）。
            act_map: dict[str, set[str]] | None = _state["act_dates"] if _state["act_ready"] else None
        for sym in cur_round:
            if pcts[sym] >= CS_P95:
                persist_counts[sym] = persist_counts.get(sym, 0) + 1
        # 本轮**落库合格集**（p95+ 榜外 + 过成交额门 + 未封板）—— 相对强度的分母。
        # ⚠ 分母口径必须与落库行完全一致（同一集合），否则实盘算的「相对强度」
        # 与离线按 `crosssection_signal` 复算的不一致 ⇒ 两套口径。
        # 先定集合再算中位 ⇒ 两趟：集合由过滤条件决定，不依赖中位（无循环依赖）。
        eligible: list[tuple[str, dict[str, Any]]] = []
        for sym, row in cur_round.items():
            if pcts[sym] < CS_P95:
                continue  # 只留当轮横截面 p95+
            if sym in board:
                continue  # 榜内票只作跨源校验样本，不算「榜外异动」
            if row["amount"] < CS_MIN_AMOUNT:
                continue  # 与 B 段同源的成交额门（p95 之后再加，不进分位分母）
            if _is_limit_up_sealed(row):
                # 已封涨停：买不进的票不该占观察位（封板后 percent5m=0 但量比极高，
                # 复合分仍能顶到 p95 以上 ⇒ 纯噪音）。剔除以计数留痕，不静默。
                sealed_skipped += 1
                continue
            eligible.append((sym, row))
        # 当轮 p95+ 榜外票的涨幅中位 = 相对强度的基准（普涨日绝对涨幅无意义）。
        # 缺值（无有效 percent）⇒ None，画像「相对强度」整段省略、闸 fail-open。
        _pcts = [r["percent"] for _, r in eligible if r.get("percent") is not None]
        mkt_median = median(_pcts) if _pcts else None
        mkt_breadth = (sum(1 for p in _pcts if p > 0) / len(_pcts)) if _pcts else None
        # 资金持续性只对落库合格集计算（不进排序/判定，省掉全市场差分）。
        deltas = _main_net_delta_for(rounds, [sym for sym, _ in eligible])
        for sym, row in eligible:
            d_pair = deltas.get(sym)
            if fast_pcts is not None:
                sv1 = _speed_for_symbol(rounds, sym, row, now_ts, depth, 1, 1)
                sv3 = _speed_for_symbol(rounds, sym, row, now_ts, depth, 3, 3)
                native_v = row.get("percent5m")
                sv5 = native_v if native_v is not None else _speed_for_symbol(rounds, sym, row, now_ts, depth, 5, 5)
                surge_v = _amount_surge_one(sym, snapshots5)
            else:
                sv1 = speeds1.get(sym) if speeds1 is not None else None
                sv3 = speeds3.get(sym) if speeds3 is not None else None
                sv5 = speeds5.get(sym) if speeds5 is not None else None
                surge_v = surges.get(sym) if surges is not None else None
            signals.append(
                {
                    "symbol": sym,
                    "name": row["name"] or sym,
                    "price": row["price"],
                    # 画像「占额」的分母；只进展示，不落库/不进评分。
                    "amount": row["amount"],
                    "percent": row["percent"],
                    "speed_1": sv1,
                    "speed_3": sv3,
                    "speed_5": sv5,
                    "amount_surge": surge_v,
                    "vol_ratio": row["vol_ratio"],
                    "pct_rank": pcts[sym],
                    "on_board": False,
                    "main_net": row.get("main_net"),
                    # 近 N 轮新增主力净额 + 实际轮距（基准回退时非固定 5）；只进画像。
                    "main_delta": d_pair[0] if d_pair else None,
                    "main_delta_rounds": d_pair[1] if d_pair else None,
                    # 层内一致性判据（2026-11-16）：全部由本层自算字段得出，
                    # 不引入任何外部区域数据。供终端 `≡` 段直接展示。
                    "consistency": _consistency(sv1, sv3, sv5),
                    "volume_price": _volume_price(surge_v, sv1),
                    "persist": persist_counts.get(sym, 1),
                    # 跨日活跃天数（近 CS_ACT_WINDOW_DAYS 个交易日在 p95+ 出现的天数）。
                    # None = 判据不适用（跨日历史不足窗口）⇒ 调用方 fail-open 放行。
                    "act_days_10": (len(act_map.get(sym, ())) if act_map is not None else None),
                    # 当轮 p95+ 榜外票涨幅中位（相对强度基准）+ 上涨家数占比。
                    # 只进展示/闸，不落库（离线可由落库行按 (date,round_seq) 分组复算）。
                    "mkt_median": mkt_median,
                    "mkt_breadth": mkt_breadth,
                    # 本轮时刻（HHMMSS）：供面板/AI 素材定位当轮（优选池每轮现算，无冻结入场时刻）。
                    "round_seq": round_seq,
                }
            )

        # 「重进持续组」：离开展示持续组后再次进入才 +1，首次进入不计。
        # 只写信号字段供画像使用 —— 不进 signal_sort_key、不落库、不改信号集合。
        def _shown(group_counts: dict[str, int]) -> set[str]:
            """本轮「在位」的持续组票（供重进计数）。

            ⚠ 刻意**不带噪音闸**（不用 `display_ok`）：噪音闸 2026-12-03 才加，而重进
            的语义是「持续组在位」而非「占展示位」—— 与 `_hydrate_reentry_state`
            的恢复口径逐字一致。改成 `display_ok` 会让重进计数与重启后恢复的口径分叉。
            """
            return {
                s["symbol"]
                for s in signals
                if _display_group({"persist": group_counts.get(s["symbol"], 0)}) == _GROUP_PERSIST
                and _display_flow_ok(s)
                and _display_pct_ok(s)
            }

        shown_persist = _shown(persist_counts)
        with _lock:
            reentries = _state["reentries"]
            _advance_reentry_counts(reentries, _state["seen_persist"], _state["prev_persist"], shown_persist)
            # 粘性窗口（2026-12-08，方案 A）：本轮进 p95+ 的票记下「最近一次在榜」的
            # 信号行 + 当时的轮次序号 ⇒ 掉榜后仍可在 CS_PICK_STICKY_ROUNDS 轮内
            # 作为「今日优选」候选（语义：p95 掉榜只说明这 5 分钟涨速慢了）。
            round_no = int(_state["round_no"]) + 1
            _state["round_no"] = round_no
            sticky = _state["sticky"]
            for s in signals:
                sticky[s["symbol"]] = {"row": s, "round_no": round_no}
        for s in signals:
            s["reentries"] = reentries.get(s["symbol"], 0)

        signals.sort(key=signal_sort_key)

    if signals:
        _persist(conn, today, round_seq, signals, now)

    # ⚠ **必须在锁外**调用 `_build_pick_candidates`（它自己取 `_lock`；`threading.Lock`
    # 不可重入 ⇒ 锁内调用会死锁）。
    pick_candidates = _build_pick_candidates(signals)
    with _lock:
        _state["last_signals"] = signals
        _state["signals_time"] = stamp
        _state["pick_candidates"] = pick_candidates
    return _set_health(
        enabled=True,
        state="stale" if stale else "ok",
        date=today,
        time=stamp,
        valid_rows=len(symbols),
        stale_rounds=stale_rounds,
        stale_round=stale,
        buffer_depth=depth,
        warmup=warm,
        signals=len(signals),
        round_seq=round_seq,
        p95=CS_P95,
        divergence=divergence,
        max_divergence=max_divergence,
        divergence_samples=div_samples,
        divergence_ok=divergence_ok,
        last_refresh=refreshed,
        native_speed=has_native,
        sealed_skipped=sealed_skipped,
        fund_gate_stale=fund_gate_stale,
    )


def _build_pick_candidates(signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """「今日优选」候选集（2026-12-08 方案 A：粘性窗口）。

    候选 = **当轮 p95+ 信号** ∪ **最近 `CS_PICK_STICKY_ROUNDS` 轮内曾进 p95+ 的票**
    （后者用它**最后一次在榜时**的信号行）。准入判据仍由
    `crosssection_view.is_pick_candidate` 单源判定（这里不重写阈值）。

    ⚠ **为什么要粘性**：p95 是**每轮重算的横截面相对排名**，没有粘性 —— 票这 5 分钟
    涨速回落就掉出前 5%，从名单消失。但「掉榜」只说明**当下涨速慢了**，不代表它不能买。
    实测 2026-12-08：君亭酒店(+3.5%/在榜67轮/主力+1967万)、贝泰妮(+7.2%/44轮/+3010万)
    全都合格，却因掉出 p95+ 而消失 ⇒ 「今日优选（0 只）」。

    ⚠ 粘性票的**行是它最后一次在榜时的快照**（不是当前价格）⇒ 画像里的涨幅/资金是
    那时的值；标 `pick_stale_rounds` 段显示「已掉榜 N 轮」，不冒充当前值。

    ⚠ 候选集**只增不减**（当日累计）⇒ 展示位的重复度会上升（同一批好票连续多轮出现）。
    这是「同一批票反复出现」的正常表现，不是新结论源。
    """
    with _lock:
        sticky = dict(_state.get("sticky") or {})
        round_no = int(_state.get("round_no") or 0)

    out: dict[str, dict[str, Any]] = {}
    for s in signals:
        row = dict(s)
        row["pick_stale_rounds"] = 0
        out[str(s.get("symbol") or "")] = row

    if CS_PICK_STICKY_ROUNDS > 0:
        cur_symbols = set(out)
        for sym, item in sticky.items():
            if sym in cur_symbols:
                continue
            stale = round_no - int(item.get("round_no") or 0)
            if stale <= 0 or stale > CS_PICK_STICKY_ROUNDS:
                continue
            row = dict(item.get("row") or {})
            if not row:
                continue
            row["pick_stale_rounds"] = stale
            out[sym] = row
    return list(out.values())


def health() -> dict:
    """最近一轮健康摘要（进程内；无观测记录时返回初始态）。"""
    with _lock:
        return dict(_state["health"])


def snapshot_payload() -> dict[str, Any]:
    """本层 → **面板载荷**（纯数据，无 ANSI、无文本块）。关闭/非交易时段 → `{"enabled": False}`。

    与 `format_terminal_block()`（终端文本）是**同一份进程内状态的两种投影**：
    分组/截断/排序全部复用 `_display_group` + `signal_sort_key`，不另写一套。
    唯一的分叉是「怎么排版」（终端拼字符串、面板下发列 + 行），这正是 D1 的允许范围。

    ⚠ 中间组（2~`CS_PERSIST_MIN-1` 轮）**不展示**，与终端一致；它不是「没异动」，
    而是「尚未证明持续性」—— 终端会打印一句说明。
    ⚠ `hidden_mid` 是「未进展示组」的**补数**（含中间组 + 被闸剔 + 被组帽截），
    **不是**中间组计数；按闸可加总的是 `hidden_flow/pct/noise`（互斥归因，单源
    `crosssection_view.count_hidden_by_gate`）。
    """
    h = health()
    if not h.get("enabled", True) or h.get("state") in ("disabled", "non_trading"):
        return {"enabled": False}
    with _lock:
        signals = list(_state["last_signals"])
        pick_candidates = list(_state.get("pick_candidates") or [])
    pick_rows = select_pick(pick_candidates) if CS_PICK_ENABLED else []
    persist_rows = [
        s
        for s in signals
        if _display_group(s) == _GROUP_PERSIST and display_ok(s)
    ][:CS_TOP_PERSIST]
    new_rows = [
        s
        for s in signals
        if _display_group(s) == _GROUP_NEW and display_ok(s)
    ][:CS_TOP_NEW]
    shown = {id(s) for s in persist_rows + new_rows}
    # `hidden_mid`（线缆名沿用）：**未进展示组的补数**，不是「中间组计数」——
    # 它含①轮次不足的中间组 ②被闸剔掉的 ③被组帽（CS_TOP_*）截掉的。
    # 前端文案按「补数」写（`App.tsx`），下面三个 hidden_* 才是可按闸加总的部分。
    hidden_rest = sum(1 for s in signals if id(s) not in shown)
    grouped = [s for s in signals if _display_group(s) in (_GROUP_PERSIST, _GROUP_NEW)]
    gate_hidden = count_hidden_by_gate(grouped)
    hidden_flow, hidden_pct, hidden_noise = (
        gate_hidden["flow"],
        gate_hidden["pct"],
        gate_hidden["noise"],
    )
    # 当轮环境（相对强度的基准）：p95+ 榜外票的涨幅中位 + 上涨家数占比。
    # 普涨日（宽度高）本层相对信号失效 ⇒ 面板/终端据此提示「今天该不该信这块」。
    _mm = [s.get("mkt_median") for s in signals if s.get("mkt_median") is not None]
    _br = [s.get("mkt_breadth") for s in signals if s.get("mkt_breadth") is not None]
    return {
        "enabled": True,
        "state": h.get("state"),
        "time": h.get("time") or _now().strftime("%H:%M:%S"),
        "valid_rows": int(h.get("valid_rows") or 0),
        "buffer_depth": int(h.get("buffer_depth") or 0),
        "buffer_rounds": CS_BUFFER_ROUNDS,
        "p95": CS_P95,
        "signals": int(h.get("signals") or 0),
        "divergence": h.get("divergence"),
        "divergence_ok": h.get("divergence_ok"),
        "sealed_skipped": int(h.get("sealed_skipped") or 0),
        "warmup": bool(h.get("warmup")),
        "stale_rounds": int(h.get("stale_rounds") or 0),
        "persist_min": CS_PERSIST_MIN,
        "top_persist": CS_TOP_PERSIST,
        "top_new": CS_TOP_NEW,
        "display_flow_min": CS_DISPLAY_MIN_MAIN_NET,
        "hidden_mid": hidden_rest,
        "hidden_flow": hidden_flow,
        "hidden_pct": hidden_pct,
        "hidden_noise": hidden_noise,
        "display_pct_max": CS_DISPLAY_MAX_PERCENT,
        # 当轮环境（相对强度基准）：普涨日相对信号失效，面板据此提示。
        "mkt_median": _mm[0] if _mm else None,
        "mkt_breadth": _br[0] if _br else None,
        # 与终端 `≡` 块同一函数生成，网页版直接渲染（不在 TS 里重拼阈值/语义）。
        "fund_gate_stale": bool(h.get("fund_gate_stale")),
        "display_flow_note": _flow_gate_note(hidden_flow, stale=bool(h.get("fund_gate_stale"))),
        "display_pct_note": _pct_gate_note(hidden_pct),
        "display_noise_note": _noise_gate_note(hidden_noise),
        # 今日优选池：口径说明 + 成员数（前端不重拼口径，只渲染这两项）。
        "pick_enabled": CS_PICK_ENABLED,
        "pick_count": len(pick_rows),
        "pick_note": pick_note() if CS_PICK_ENABLED else "",
        "groups": {
            "persist": [_signal_row(s) for s in persist_rows],
            "new": [_signal_row(s) for s in new_rows],
            # 今日优选池：每轮从当轮 signals 现算（行内是**当轮**值，不是冻结快照）。
            # 只进终端/面板；飞书侧显式跳过（见 feishu._crosssection_symbols）。
            "pick": [pick_display_row(s) for s in pick_rows],
        },
    }


def format_terminal_block() -> str:
    """终端 `≡` 块（多行纯文本，可 `print()`）。关闭/非交易时段 → 空串。

    标题**必须**以 `≡` 开头：`◆` 是区标题、`—` 是段标题，`ai_digest/panel.py`
    依赖它们切块；用错符号会把本块解析成面板数据行或拆散既有三段。
    """
    h = health()
    if not h.get("enabled", True) or h.get("state") in ("disabled", "non_trading"):
        return ""
    state = h.get("state")
    stamp = h.get("time") or _now().strftime("%H:%M:%S")
    depth = int(h.get("buffer_depth") or 0)
    lines: list[str] = []
    if state == "throttled":
        lines.append("  本轮快照节流（沿用上一轮结果，未重新取数）")
    elif state == "no_data":
        lines.append("  无有效快照（东财取数失败或全市场停牌）")
    elif state == "stale":
        lines.append(f"  陈旧轮：上游快照与上轮相同，本轮不产出（累计 {h.get('stale_rounds', 0)} 轮）")
    elif not h.get("warmup"):
        if h.get("native_speed"):
            pass  # 有原生涨速时不需要预热（不该走到这里，防御性留白）
        else:
            left = max(CS_WARMUP_ROUNDS - depth, 0)
            lines.append(f"  预热中 {depth}/{CS_WARMUP_ROUNDS}（60s 一轮，约 {left} 分钟后产出）")

    with _lock:
        signals = list(_state["last_signals"])
        signals_time = str(_state.get("signals_time") or "")
        pick_candidates = list(_state.get("pick_candidates") or [])
    if state == "no_data" and signals:
        # 取数失败的一轮不清空上一轮结果（否则每 60s 闪一次空白），但**必须交代来源**
        # —— 否则首行写着「有效 0 只 / 信号 0」却列着一串行，读者无从分辨这是哪一轮的。
        lines.append(f"  （下面 {len(signals)} 只是 {signals_time or '—'} 的上一轮结果，本轮未刷新）")
    # 已按 `signal_sort_key` 排序（分组码在最前）⇒ 按组切片即保持组内顺序。
    persist_all = [s for s in signals if _display_group(s) == _GROUP_PERSIST]
    new_all = [s for s in signals if _display_group(s) == _GROUP_NEW]

    # 展示层五道闸（封板在更早的 eligible 阶段）：只挡明确不达标的票；信号仍全部落库、
    # 排序键不变。判据单源 `crosssection_view.display_ok`（与面板同一个函数）——
    # 此前两出口各写一遍合取，加闸时必有一端漏掉。
    persist_rows = [s for s in persist_all if display_ok(s)][:CS_TOP_PERSIST]
    new_rows = [s for s in new_all if display_ok(s)][:CS_TOP_NEW]
    # 剔除数按**第一道挡下的闸**归因（互斥、可加总）——与面板 `hidden_*` 同源。
    hidden = count_hidden_by_gate(persist_all + new_all)
    hidden_flow, hidden_pct, hidden_noise = hidden["flow"], hidden["pct"], hidden["noise"]
    top = (persist_rows + new_rows)[:CS_TOP_N]

    def _row(i: int, s: Mapping[str, Any]) -> str:
        # 行 = 代码 名称 现价 涨幅 | 画像串（数字列已撤出终端，仍落库供回看）。
        # 画像由 `profile_text` 单源拼 —— 前端/素材不重拼。
        # 优选池每轮从当轮 signals 现算，行内是**当轮**值，不是冻结快照。
        return f"  {i}. {s['symbol']} {s['name']} {s['price']:.2f} {s['percent']:+.2f}% | {profile_text(s)}"

    # 组标题/档位行是**普通续行**：不以 `◆`/`—` 起头（那会污染 `ai_digest/panel.py` 切块），
    # 也不匹配 `panel._CROSSSECTION_ROW_RE`（无 `序号.` 前缀）⇒ 解析器跳过组标题，
    # 但 `_CROSSSECTION_SECTION_RE` / `_CROSSSECTION_NEW_RE` 会读它们。
    idx = 0
    if persist_rows:
        lines.append(f"  持续 {len(persist_rows)} 只（当日 ≥{CS_PERSIST_MIN} 轮，先看这组）")
        # 持续组内按 pct 档位归堆（2026-11-26 实测定稿）：persist 做准入、
        # pct 档做组内质量分层。档位单源 `crosssection_view._pct_band`，
        # 与面板/AI 素材同函数；档内顺序仍由 signal_sort_key 给出。
        by_band: dict[str, list[Mapping[str, Any]]] = {}
        for s in persist_rows:
            by_band.setdefault(_pct_band(s), []).append(s)
        for band in PCT_BAND_ORDER:
            rows = by_band.get(band)
            if not rows:
                continue
            lines.append(f"  · {band}分位（{len(rows)} 只）")
            for s in rows:
                idx += 1
                lines.append(_row(idx, s))
    elif top:
        if persist_all:
            lines.append(f"  （本轮 {len(persist_all)} 只 ≥{CS_PERSIST_MIN} 轮持续票均主力净流入不足，不占展示位）")
        else:
            lines.append(f"  （本轮无 ≥{CS_PERSIST_MIN} 轮持续票）")
    if new_rows:
        # 新进组压成**一行摘要**（单轮噪声高发，不逐行展开；仍按 signal_sort_key 序）。
        # 条目格式（`SZxxxxxx 名 价 涨幅%`）与 `ai_digest/panel.py::_CROSSSECTION_ENTRY_RE`
        # 逐字绑定：改格式必须同改解析器，否则 AI 素材静默少票。
        # 组标题必须保持 `新进（…）：` 形态：`ai_digest/panel.py::_CROSSSECTION_NEW_RE`
        # 逐字匹配括号前缀，改成「新进 N 只」就静默断掉 AI 素材（行全丢）。
        entries = " / ".join(f"{s['symbol']} {s['name']} {s['price']:.2f} {s['percent']:+.2f}%" for s in new_rows)
        lines.append(f"  新进（本轮首现 · {len(new_rows)} 只）：{entries}")

    # 今日优选（2026-12-04 重定义）：**每轮**从当轮在榜信号现算「此刻最值得买」的 Top3。
    # 放在逐轮组之后 —— 它是**回答用户提问**的那一组
    # （逐轮组给「此刻在动什么」，优选池给「此刻可以买哪只」）。
    # 段头保持 `· 名（N 只）` 形式（`ai_digest/panel.py::_CROSSSECTION_SECTION_RE` 靠它打字段）。
    pick_rows = select_pick(pick_candidates) if CS_PICK_ENABLED else []
    if CS_PICK_ENABLED:
        if pick_rows:
            lines.append(f"  · 今日优选（{len(pick_rows)} 只）")
            for i, p in enumerate(pick_rows, 1):
                lines.append(_row(i, p))
        else:
            lines.append(f"  · 今日优选（0 只 · 本轮无「在榜≥{CS_PICK_MIN_SEEN}轮 ∧ 涨幅<{CS_PICK_MAX_PCT:g}%」的票）")

    if h.get("warmup") and state not in ("stale", "no_data") and not top and not signals:
        lines.append("  （本轮无 p95+ 榜外异动）")
    elif not top:
        # 有信号但都不进两组：要么全在 2~5 轮中间带，要么被资金闸挡掉 ⇒ 如实说明，不能当成「没异动」。
        if persist_all or new_all:
            lines.append(
                f"  （本轮 {len(signals)} 只 p95+ 信号均未进两组：轮次不足或主力净流入不足，不占展示位；仍落库）"
            )
        else:
            lines.append(
                f"  （本轮 {len(signals)} 只 p95+ 信号均不足 {CS_PERSIST_MIN} 轮，尚未证明持续性，本轮不展示）"
            )

    # 首行最后拼：闸剔除数要等两组切完才算得出（剔除必留痕，不允许静默少票）。
    # p95 是常量、画像/排序格式说明是固定文案 —— 每 60s 重印一次纯噪音，
    # 已移入 docs/CROSSSECTION-TERMINAL-BLOCK.md（面板另走 snapshot_payload 的 note 字段）。
    div = h.get("divergence")
    div_txt = "跨源价差 未校验" if div is None else f"跨源价差 {div:.2f}%"
    if h.get("divergence_ok") is False:
        div_txt += f" ⚠超容忍{CS_DIVERGENCE_TOL:.1f}%"
    if h.get("fund_gate_stale"):
        div_txt += " ⚠资金闸未生效"
    cuts: list[str] = []
    sealed = int(h.get("sealed_skipped") or 0)
    if sealed:
        cuts.append(f"封板{sealed}")
    if hidden_flow:
        cuts.append(f"资金闸{hidden_flow}")
    if hidden_pct:
        cuts.append(f"涨幅闸{hidden_pct}")
    if hidden_noise:
        cuts.append(f"噪音闸{hidden_noise}")
    header = (
        f"≡ 横截面异动 · {stamp} | 有效 {h.get('valid_rows', 0)} 只 | "
        f"缓冲 {depth}/{CS_BUFFER_ROUNDS} | 信号 {h.get('signals', 0)} | {div_txt}"
        + (f" | 剔 {'/'.join(cuts)}" if cuts else "")
    )
    lines.insert(0, header)
    return "\n".join(lines)


# ── CLI（离线只读）──


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创业板全集横截面异动信号（离线只读）")
    parser.add_argument("--date", default=None, help="日期 YYYY-MM-DD（默认今天，北京时间）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--health", action="store_true", help="只打印健康摘要（库内轮次 + 进程内状态）")
    args = parser.parse_args(argv)
    date = args.date or _now().date().isoformat()

    # 离线只读：走项目统一连接工厂（WAL/busy_timeout 三件套），但**只发 SELECT**、
    # 不调 init_db/apply migration、不联网、不改库。表尚未由 m027 建好时给出可读提示。
    from scanner.db.schema import get_conn

    conn = get_conn()
    try:
        if args.health:
            _print_db_health(conn, date, health())
            return 0
        try:
            rows = _load_rows(conn, date)
        except sqlite3.Error as e:
            print(f"crosssection_signal 不可读（{type(e).__name__}: {e}）—— 先跑一轮扫描器应用 m027")
            return 0
        if args.json:
            print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print(f"{date} 无横截面信号")
            return 0
        latest = rows[0]["round_seq"]
        latest_rows = [r for r in rows if r["round_seq"] == latest]
        print(f"{date} 最新一轮 {latest}（共 {len(latest_rows)} 条 p95+ 榜外信号）")
        for r in latest_rows:
            print(
                f"  {r['symbol']} {r['name'] or ''} {r['price']:.2f} {r['percent']:+.2f}% | "
                f"1m {_fmt_num(r['speed_1'], 2, '%')} 3m {_fmt_num(r['speed_3'], 2, '%')} "
                f"5m {_fmt_num(r['speed_5'], 2, '%')} | 额涌 {_fmt_num(r['amount_surge'], 2, '×')} "
                f"量比 {_fmt_num(r['vol_ratio'], 2)} 分位 {r['pct_rank']:.3f}"
            )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
