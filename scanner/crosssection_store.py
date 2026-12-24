"""横截面落库层：持久化 / 次日标签 / 离线读（从 crosssection.py 拆出，2026-11-25）。

不持有进程内状态：所有需要「当前时刻」的地方用 `now_beijing()` 单源；
`_print_db_health` 的进程内健康快照由调用方显式传入，避免反向依赖主模块。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from scanner.config import CS_KEEP_DAYS, now_beijing
from scanner.trading_session import is_trading_day, nth_trading_day_after
from scanner.utils import EXTERNAL_FAILURES, to_float

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return now_beijing()


def stored_persist(row: Mapping[str, Any], counted: int) -> int:
    """当轮在榜轮数（m032 单源）：优先落库进程内计数，NULL 老行回退 `counted`。

    消费方 = AI 投影（`cs_source`）+ 离线回放（`cs_pick_replay`）+ 特征研究
    （`cs_feature_research`）—— 三处同口径，不各自复制判断漂移。
    """
    v = row.get("persist")
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else counted

def _persist(conn: sqlite3.Connection, date: str, round_seq: int, signals: list[dict], now: datetime) -> None:
    """写本轮 p95+ 榜外信号并按天淘汰旧轮次（用主循环已有 conn，不新开连接/线程）。

    保留策略（2026-11-19 从「50 轮」改）：按**天**保留最近 `CS_KEEP_DAYS` 天的
    **整日全部轮次** —— persist 可离线从行数派生，次日标签可回填（m028）。
    `main_net` 同批落库（m028）：画像「主力资金」段的离线回放依据
    （占额的分母 `amount` 未落库 ⇒ 占比只做实时展示，不回放）。
    `act_days_10` 同批落库（m030）：跨日活跃维度的**当日取值**快照 ——
    离线回放按 (date,symbol) 复算跨日活跃时用它对账（跨日事实随窗口滚动变化，
    落库的是「信号当时看到的窗口值」，不是可以事后重算的确定量）。
    `persist` 同批落库（m032）：终端进程内**过滤前**计数（进 p95+ 就 +1），
    比「落库行数」多含被成交额门/封板过滤的轮次 —— 终端展示投影据此逐行读，
    不再离线重算漏票；回放口径仍按行数派生，不读此列。
    """
    updated = now.isoformat()
    conn.executemany(
        "INSERT OR REPLACE INTO crosssection_signal("
        "date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, main_net, act_days_10, persist, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                date,
                round_seq,
                s["symbol"],
                s["name"],
                s["price"],
                s["percent"],
                s["speed_1"],
                s["speed_3"],
                s["speed_5"],
                s["amount_surge"],
                s["vol_ratio"],
                s["pct_rank"],
                s.get("main_net"),
                s.get("act_days_10"),
                s.get("persist"),
                updated,
            )
            for s in signals
        ],
    )
    # 只留最近 CS_KEEP_DAYS 个**交易日**：按 date 整日淘汰（轮次行全留），
    # 跨日历史不再被截断。date 是 ISO 字符串，字典序 = 时间序。
    # 先取最新 K 个日期中最旧的那个作 cutoff，再用 `date < cutoff` 走主键前缀范围删除；
    # 旧写法 `date NOT IN (SELECT DISTINCT date ... LIMIT ?)` 每轮都要扫全表两次。
    # 日期枚举用递归 CTE 逐次走索引反向定位，避免 DISTINCT 把全表 27.9 万行扫一遍。
    keep_days = int(CS_KEEP_DAYS)
    if keep_days > 0:
        row = conn.execute(
            "WITH RECURSIVE dates(d, n) AS ("
            " SELECT MAX(date), 1 FROM crosssection_signal"
            " UNION ALL"
            " SELECT (SELECT MAX(date) FROM crosssection_signal WHERE date < dates.d), n + 1"
            " FROM dates WHERE dates.d IS NOT NULL AND n < ?"
            ") SELECT d FROM dates WHERE n = ? AND d IS NOT NULL",
            (keep_days, keep_days),
        ).fetchone()
        if row is not None:
            conn.execute("DELETE FROM crosssection_signal WHERE date < ?", (row[0],))
    conn.commit()

def backfill_next_day(conn: sqlite3.Connection, adapter: Any, signal_date: str | None = None) -> int:
    """回填 `crosssection_signal.next_day_pct`（信号日收盘 → 次一交易日收盘，%），返回回填行数。

    动机（2026-11-19 用户决策「存档+次日标签」）：旧策略只留 50 轮且无标签，
    这层永远无法验证。标签是**行情事实**，不是结论 —— 分析只进离线脚本，
    终端/飞书不读它（不给结论纪律不变）。

    口径与 B 段同款（`offboard_watch.backfill_next_day`）：收盘 → 收盘，
    K 线数据复用**榜外 K 线池** `offboard_kline_cache`（横截面票本就是榜外创业板票，
    不另建第三张 K 线表；`daily_kline` 是榜单衍生池，语义不容污染）。

    三个必须的防呆（与 B 段/onboard 同源，防呆①②复用 `_next_bar_is_next_session`）：
      ① 信号日必须早于今天（WHERE `date < ?`）；
      ② `nxt` 必须是 `d` 之后**紧邻的下一个交易日**（不得夹已登记交易日，
         否则停牌/跳空会把「几天后」误当「次日」）；
      ③ 🔴 `nxt < today` —— K 线池末根可能是当日盘中 bar，放行 `nxt == today`
         会把「次日收盘」冻结成「次日 09:45 盘中价」且永不修正（B 段实测偏差
         46% 的行 >2pp）。代价：标签**延后一个交易日**（T+2 交易日起补），同 B 段。

    同一 (date, symbol) 当天可能有多轮行，标签只算一次、UPDATE 该组全部行。
    交易时段每轮调用（与 B 段同节奏）；NULL 集通常只剩近 1~2 个交易日，
    K 线池命中后零网络请求。
    """
    if conn is None:
        return 0
    today_date = _now().date()
    today = today_date.isoformat()
    # 最早可能出标签的信号日 < 今天的前一个交易日：该日及之后的信号，次一交易日
    # 必然 >= 今天（盘中 bar 不可冻结，防呆③）。把这条纯日历判定下推到 SQL，
    # 否则每个交易日都要把昨日 900+ 对 NULL 行取回来再逐条丢掉。
    cutoff_date = today_date - timedelta(days=1)
    guard = 0
    while not is_trading_day(cutoff_date) and guard < 365:
        cutoff_date -= timedelta(days=1)
        guard += 1
    cutoff = cutoff_date.isoformat()
    sql = "SELECT DISTINCT date, symbol FROM crosssection_signal WHERE next_day_pct IS NULL AND date < ?"
    params: tuple = (cutoff,)
    if signal_date:
        if signal_date >= cutoff:
            return 0
        sql += " AND date = ?"
        params = (signal_date,)
    try:
        rows = conn.execute(sql, params).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面次日标签回填查询失败: %s: %s", type(e).__name__, e)
        return 0
    if not rows:
        return 0

    # 惰性 import：`offboard_watch` 是重量级模块，且避免任何潜在环（它不依赖本层）。
    # `_next_bar_is_next_session` 复用 B 段单源（onboard_anomaly 同款），不复制第二份。
    from scanner.offboard_watch import _next_bar_is_next_session, load_offboard_klines

    # 🔴 补取预算预筛（2026-11-30 性能修复）：**在发起任何网络请求之前**，先把
    # 「即使取回 K 线也必然被防呆③跳过」的 (date, symbol) 剔掉。
    #
    # 判据：`d` 之后第 1 个交易日 >= today ⇒ 次日 bar 只可能是今日盘中 bar ⇒ 必跳。
    # 这是**纯内存日期运算**（`nth_trading_day_after` 无 IO），结论与防呆③ 完全等价
    # —— 只是把判定提前到取数之前，不改变任何标签口径。
    #
    # 为什么必须前置（实测）：`load_offboard_klines` 会对入参里所有「当日未缓存」的票
    # **全量并发补取**。而每个交易日**首轮**，昨日信号的「次日」恰好 == 今天
    # （防呆③ 把它们全拦下），却仍然对 1000+ 只票发真实网络请求 ——
    # 2026-11-30 09:36 单轮补取并写入 `offboard_kline_cache` **1223 只**，
    # 11-27 09:33 同样 1138 只，正是「每天第一次启动要等几分钟才出首屏」的来源。
    # 预筛后这些 tick 一行都不发请求（缓存本就 miss，取了也是白取）。
    #
    # ⚠ 只提前「必然出不了标签」的判定，**不做任何宽松化**：能出标签的行照旧走下方
    #   完整的防呆①②③，语义与改前逐字节一致。
    eligible: dict[str, list[str]] = {}
    for d, sym in rows:
        d, sym = str(d), str(sym)
        try:
            nxt_min = nth_trading_day_after(date.fromisoformat(d), 1)
        except ValueError:
            continue  # 脏日期：验不了就不产出（与 _next_bar_is_next_session 同款保守）
        if nxt_min is None or nxt_min.isoformat() >= today:
            continue  # 最早可能的「次日」尚未定稿 ⇒ 本轮无论如何都出不了标签
        eligible.setdefault(sym, []).append(d)
    if not eligible:
        return 0

    by_symbol = eligible

    filled = 0
    now = _now().isoformat(timespec="seconds")
    bars_map = load_offboard_klines(conn, adapter, list(by_symbol))
    for sym, dates in by_symbol.items():
        bars = bars_map.get(sym) or []
        by_date = {k["date"]: k for k in bars if isinstance(k.get("date"), str)}
        for d in dates:
            later = sorted(x for x in by_date if x > d)
            if not later:
                continue
            nxt = later[0]
            # 防呆③：nxt 就是今天 ⇒ 那根是当日盘中 bar，绝不当「次日收盘」（冻结不可逆）。
            if nxt >= today:
                continue
            # 防呆②：nxt 必须紧邻 d（中间不得夹已登记交易日），跨国庆/春节放行。
            if not _next_bar_is_next_session(d, nxt):
                continue
            # 信号日/次日 bar 任一缺失（停牌/脏数据）⇒ 跳过（验不了就不产出，不编标签）。
            b0 = by_date.get(d)
            b1 = by_date.get(nxt)
            p0 = (to_float(b0.get("close"), 0.0) or 0.0) if b0 else 0.0
            p1 = (to_float(b1.get("close"), 0.0) or 0.0) if b1 else 0.0
            if p0 <= 0 or p1 <= 0:
                continue
            try:
                conn.execute(
                    "UPDATE crosssection_signal SET next_day_pct=?, updated_at=? WHERE date=? AND symbol=?",
                    (round((p1 - p0) / p0 * 100.0, 4), now, d, sym),
                )
            except EXTERNAL_FAILURES as e:
                logger.warning("横截面次日标签写入失败 %s %s: %s", d, sym, e)
                continue
            filled += 1
    if filled:
        try:
            conn.commit()
        except EXTERNAL_FAILURES as e:
            logger.warning("横截面次日标签提交失败: %s", e)
    return filled

def _hydrate_act_history(
    conn: sqlite3.Connection, today: str, window_days: int
) -> tuple[dict[str, set[str]], list[str], bool]:
    """恢复「近 N 个交易日在本层 p95+ 出现的天数」所需的跨日事实（重启/跨日首轮）。

    口径（阈值单源 `config_crosssection.CS_ACT_WINDOW_DAYS`）：
      · 窗口 = **today 之前**最近 N 个「**本层有信号的交易日**」（日期取自落库表，
        不是全市场交易日历 —— 本层没跑过的日子不算数，与离线复算同源）；
      · 计数 = 该票在窗口内出现过的**不同日期数**（不含当日：当日出现是今天的事，
        不是「近日」）；
      · **满窗才算判据可判**（返回第三项 True）。不满窗 ⇒ 判据不适用，调用方
        fail-open 放行（不静默清空优选池），并在口径说明里写明「跨日历史不足」。

    fail-open：表缺失/查询失败 ⇒ `({}, [], False)`（退化成「不启用该判据」，
    绝不阻断 observe，也绝不把「取不到」当成「0 天活跃」）。
    """
    try:
        dates = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT date FROM crosssection_signal WHERE date < ? ORDER BY date DESC LIMIT ?",
                (today, window_days),
            ).fetchall()
        ]
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面跨日活跃窗口查询失败（本轮不启用该判据）: %s: %s", type(e).__name__, e)
        return {}, [], False
    if len(dates) < window_days:
        # 跨日历史不足 ⇒ 判据不适用（不是「0 天活跃」）
        return {}, dates, False
    placeholders = ",".join("?" * len(dates))
    try:
        rows = conn.execute(
            f"SELECT DISTINCT date, symbol FROM crosssection_signal WHERE date IN ({placeholders})",  # noqa: S608 - 占位符拼装
            dates,
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面跨日活跃明细查询失败（本轮不启用该判据）: %s: %s", type(e).__name__, e)
        return {}, [], False
    by_symbol: dict[str, set[str]] = defaultdict(set)
    for d, sym in rows:
        by_symbol[str(sym)].add(str(d))
    return dict(by_symbol), dates, True


def _hydrate_persist(conn: sqlite3.Connection, date: str) -> dict[str, int]:
    """从当日的 `crosssection_signal` 行**恢复 persist 计数**（重启/跨日首轮）。

    m032 起优先取落库的**进程内过滤前计数**（`MAX(persist)`，当日累计单调递增）：
    它比「落库行数」多含被成交额门/封板过滤的轮次 —— 若仍按行数恢复，偏小的
    基数会成下一轮写侧的起点并继续落库 ⇒ 新数据也被永久带偏（不只是显示少几轮）。
    NULL 老行回退 `COUNT(DISTINCT round_seq)`（存量库兼容）；列不存在（m032 未应用）
    同样回退纯行数 SQL。不恢复的后果（用户实测 2026-11-19）：每次重启持续组就空。

    fail-open：表未建/查询失败 ⇒ `{}`（退化成旧行为，绝不阻断 observe）；
    每次进程/每日只跑一次（只在 `_state["date"] != today` 分支），开销可忽略。
    """
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(crosssection_signal)").fetchall()}
        expr = (
            "COALESCE(MAX(persist), COUNT(DISTINCT round_seq))"
            if "persist" in cols
            else "COUNT(DISTINCT round_seq)"
        )
        rows = conn.execute(
            f"SELECT symbol, {expr} FROM crosssection_signal WHERE date=? GROUP BY symbol",  # noqa: S608 - 固定表达式
            (date,),
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("横截面 persist 恢复失败（退化为从零计数）: %s: %s", type(e).__name__, e)
        return {}
    return {str(sym): int(n) for sym, n in rows}


def _load_rows(conn: sqlite3.Connection, date: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT date, round_seq, symbol, name, price, percent, speed_1, speed_3, speed_5, "
        "amount_surge, vol_ratio, pct_rank, act_days_10, updated_at "
        "FROM crosssection_signal WHERE date=? ORDER BY round_seq DESC, pct_rank DESC",
        (date,),
    ).fetchall()

def _print_db_health(conn: sqlite3.Connection, date: str, health_snapshot: dict) -> None:
    try:
        row = conn.execute(
            "SELECT COUNT(DISTINCT round_seq), COUNT(*), MIN(round_seq), MAX(round_seq) "
            "FROM crosssection_signal WHERE date=?",
            (date,),
        ).fetchone()
    except sqlite3.Error as e:
        print(f"crosssection_signal 不可读（{type(e).__name__}: {e}）—— 先跑一轮扫描器应用 m027")
        print(f"进程内健康摘要：{json.dumps(health_snapshot, ensure_ascii=False)}")
        return
    rounds, rows, first, last = (row[0], row[1], row[2], row[3]) if row else (0, 0, None, None)
    print(f"日期 {date} | 轮次 {rounds} | 信号行 {rows} | round_seq {first or '—'} → {last or '—'}")
    # ⚠ 这是**本 CLI 进程**的状态快照：CLI 是新进程、不跑 observe ⇒ 它恒为初始值
    #   （`state` 永远是初始态），不代表正在跑的扫描器。不写明会被读成「扫描器哑了」。
    print(
        "本 CLI 进程状态（新进程恒为初始值，≠ 运行中扫描器的实时状态；"
        "实时状态看终端 ≡ 块首行）："
        f"{json.dumps(health_snapshot, ensure_ascii=False)}"
    )
