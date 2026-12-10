"""基本面风险过滤层（2026-08-23 主源切换 THS 官方估值快照，pywencai 降兜底）。

定位：**排除式过滤器**（filter），不做评分加分。本项目历史反复证明加分类因子
最终都反指被归零（资金流加分、validation_bonus、辨识度加分），而排除类
（资不抵债/退市风险）是纯规避语义，与现有硬过滤（主力出货/趋势破位）同架构。

数据源：
- 主源：同花顺官方 API 估值快照（ths_api.fetch_valuations）——**pb_mrq < 0
  ⟺ 每股净资产为负（资不抵债）**，文档明确负值原样返回；pb_mrq=null
  （未披露/停牌）不算命中，与问财"只返回命中集合"同语义，不误杀。
  查询范围 = 创业板代码表（ths_api.fetch_gem_codes，单请求圈定；扫描器
  只做创业板）。THS 软限流 ≈3.8 req/s 下 ~1400 只 GEM 分 14 批约需 15-40s，
  故做**跨轮增量拉取**：每轮只拉未完成批次（FUND_RISK_FETCH_TIMEOUT 预算内），
  命中集单调增长，全部完成后按日级 TTL 定稿。
- 兜底：同花顺问财 pywencai（lazy import，未安装/失败自动跳过）——保留原
  "每股净资产小于0"反向条件查询实现，THS 未配置 Key / 接口失败时启用。

缓存：
- 进程内缓存：成功结果 FUND_RISK_TTL_SEC 内复用；增量未完成/失败按
  FUND_RISK_FAIL_TTL_SEC 短退避（一扫描周期后重试续传）
- DB 落库：仅写路径，供 stock_report 展示层读取当日财务风险状态

健壮性：所有异常 fail-open 返回 {}，主扫描不受影响。
"""

import contextlib
import logging
import re
import threading
import time

from scanner.config import (
    ENABLE_FUND_RISK,
    FUND_RISK_FAIL_TTL_SEC,
    FUND_RISK_FETCH_TIMEOUT,
    FUND_RISK_QUERY,
    FUND_RISK_REASON,
    FUND_RISK_TTL_SEC,
    now_beijing,
)
from scanner.database import get_market_extra_cache, save_market_extra_cache
from scanner.net import bounded_call
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_DATA_TYPE = "fund_risk"
_VALUATION_BATCH_SIZE = 100  # THS 估值快照服务端单批上限

# 2026-08-29 修正：原注解为 tuple[dict, float]（2 元组），但 _cache_put 实际写入
# 3 元组 (data, ts, ttl)、_cache_get 读 entry[2]。注解与实现不符的后果是
# _cache_get 只能靠 `len(entry) > 2` 运行时防御，类型检查完全失效。
_CacheEntry = tuple[dict, float, float | None]  # (data, 写入时刻, TTL秒；None=走默认TTL)
_fund_risk_cache: dict[str, _CacheEntry] = {}
_fund_risk_lock = threading.Lock()

# THS 跨轮增量进度：{date_key: {"codes": [...], "done": int, "hits": {sym: reason}}}
_ths_progress: dict[str, dict] = {}
_ths_progress_lock = threading.Lock()

# ── 冷启动预热（性能，2026-12-09）──────────────────────────────────────────
# 首轮问财/THS 拉取实测 17.8s（THS 估值增量预算 25s + 失败降级问财再等），
# 同步阻塞在 scan_with_raw 里 ⇒ 首屏慢 ~50s（见 logs/round_profile.jsonl）。
# 本模块状态和缓存全是线程安全的（_fund_risk_lock / _ths_progress_lock），
# 且 fetch_fund_risk_map 不碰 conn ⇒ 可在 daemon 线程预热，结果写进同一缓存。
# 宽限期内 collect_fund_risk 若缓存未就绪就直接 fail-open（本模块既有语义：
# 财务风险只做排除式过滤、失败不误杀），不阻塞主循环等预热。
# 未调 start_fund_risk_warmup 时 _warmup_until=0 ⇒ 行为与改前逐字节一致（测试零影响）。
_warmup_until = 0.0  # 预热宽限期截止时刻（time.time）；期内缓存空则跳过同步拉取


def start_fund_risk_warmup() -> None:
    """起后台 daemon 线程预热当日财务风险缓存。主循环启动时调一次。

    幂等：重复调用只设宽限期、不重复起线程。预热线程内部走完整的
    fetch_fund_risk_map（THS 增量 + 问财兜底），结果落 _fund_risk_cache，
    后续扫描轮自然命中。异常在 fetch_fund_risk_map 内部已全部吞掉。
    """
    global _warmup_until
    if not ENABLE_FUND_RISK:
        return
    _warmup_until = time.time() + FUND_RISK_FETCH_TIMEOUT + FUND_RISK_FAIL_TTL_SEC

    def _warm() -> None:
        try:
            fetch_fund_risk_map()
        except Exception as e:  # noqa: BLE001  后台预热线程兜底，绝不外抛
            logger.warning("财务风险预热线程异常（不影响主循环）: %s: %s", type(e).__name__, e)

    t = threading.Thread(target=_warm, name="fund-risk-warmup", daemon=True)
    t.start()

_logged_missing = False  # pywencai 未安装告警只打一次，避免每轮刷屏

# THS 主源静默失败点的告警节流：{reason: 上次告警时刻}。
# 节流间隔取 FUND_RISK_FAIL_TTL_SEC —— 与失败退避缓存同源，天然「每轮最多一条」，
# 外部故障持续期间不会刷屏，故障恢复后下一次失败又能立刻重新出现。
_ths_warn_at: dict[str, float] = {}


def _warn_ths(reason: str, detail: str) -> None:
    """THS 主源「无结果且未完成」的告警出口（带节流）。

    2026-09-22 补：`_fetch_fund_risk_ths` 原有两处 `return {}, False` **完全无痕**，
    于是「主源挂了」只能从下游那条「问财查询失败」倒推。而这两个外部故障是**同时
    发生**的（实测：THS `fetch_gem_codes` 软限流 + iwencai `get-robot-data` 端点 403），
    日志里却只剩一条误导性的 `AttributeError` —— 真因有两层，一层在 THS 侧被静默，
    一层在 pywencai 的 `while_do` 裸 `except:` 里。本函数把 THS 那层补上，符合
    AGENTS「必须留下痕迹，且能区分外部抖动与我们的 bug」的纪律。

    reason 是节流键，detail 是给运维看的真因；两者都要具体到能直接定位。
    """
    now = time.time()
    if now - _ths_warn_at.get(reason, 0.0) < FUND_RISK_FAIL_TTL_SEC:
        return
    _ths_warn_at[reason] = now
    logger.warning(
        "财务风险 THS 主源本轮无结果（%s）→ 降级问财兜底；若问财亦失败则硬过滤本轮失效，资不抵债票将照常进推荐",
        detail,
    )


def _today_key() -> str:
    return now_beijing().date().strftime("%Y%m%d")


def reset_fund_risk_cache():
    """清空进程内缓存、增量进度与告警节流（测试用）。"""
    global _logged_missing
    with _fund_risk_lock:
        _fund_risk_cache.clear()
        _logged_missing = False
    with _ths_progress_lock:
        _ths_progress.clear()
    _ths_warn_at.clear()  # 节流状态同清，否则测试里第二次用例收不到日志


def _warn_missing_pywencai():
    """pywencai 未安装时打印一次告警：ENABLE_FUND_RISK=1 下财务风险硬过滤静默 no-op。"""
    global _logged_missing
    if not _logged_missing:
        _logged_missing = True
        print(
            "[财务风险] 警告：pywencai 未安装 → FUND_RISK 硬过滤静默失效，"
            "资不抵债票将照常进推荐。请 `pip install pywencai` 启用（optional 重依赖）。"
        )


def _cache_put(data: dict, now: float | None = None, ttl: float | None = None) -> None:
    with _fund_risk_lock:
        _fund_risk_cache[_today_key()] = (data, now if now is not None else time.time(), ttl)


def _cache_get() -> dict | None:
    with _fund_risk_lock:
        entry = _fund_risk_cache.get(_today_key())
        if entry:
            # 失败/空结果走短退避 TTL（一扫描周期）；成功结果走日级 TTL
            eff_ttl = entry[2] if entry[2] is not None else FUND_RISK_TTL_SEC
            if time.time() - entry[1] < eff_ttl:
                return entry[0]
    return None


def _extract_xq_symbols(df) -> set[str]:
    """从问财返回的 DataFrame 提取雪球 symbol 集合（SZ300001 格式）。

    问财代码列通常是"股票代码"（300027.SZ）或"code"/"__code"，列名随查询
    条件变化。兼容多种列名 + 数字后缀格式，提取 6 位代码并映射交易所前缀。
    """
    symbols: set[str] = set()
    if df is None:
        return symbols
    try:
        if hasattr(df, "columns"):
            code_col = None
            for cand in ("股票代码", "代码", "code", "__code"):
                if cand in df.columns:
                    code_col = cand
                    break
            if code_col is not None:
                for v in df[code_col].tolist():
                    sym = _code_to_xq(v)
                    if sym:
                        symbols.add(sym)
        elif isinstance(df, dict):
            # pywencai 某些查询返回 dict[str, DataFrame]，取第一个非空表
            for v in df.values():
                if hasattr(v, "columns"):
                    symbols |= _extract_xq_symbols(v)
                    break
    except EXTERNAL_FAILURES:
        pass  # 外部依赖降级，非代码错误
    return symbols


def _code_to_xq(v) -> str | None:
    """6 位代码（可带 .SZ/.SH 后缀或交易所前缀）→ 雪球 symbol。非法返回 None。"""
    if v is None:
        return None
    s = str(v).strip()
    m = re.search(r"(\d{6})", s)
    if not m:
        return None
    code = m.group(1)
    if code.startswith(("4", "8", "92")) or s.startswith("BJ") or s.upper().endswith("BJ"):
        return "BJ" + code
    if code.startswith(("6", "9")):
        return "SH" + code
    return "SZ" + code


def _fetch_fund_risk_ths() -> tuple[dict, bool]:
    """THS 估值快照增量拉取资不抵债票（pb_mrq<0），返回 (hits, complete)。

    - 首轮拉创业板代码表圈定范围，按 100 只/批切批；
    - 每次调用在 FUND_RISK_FETCH_TIMEOUT 预算内只拉未完成批次，命中跨轮累积
      （THS 软限流下全量 ~15-40s，一轮 60s 扫描循环内做不完）；
    - complete=True：全部批次完成 → hits 定稿（调用方按日级 TTL 缓存并清进度）；
    - complete=False：预算用尽/接口失败 → 返回当前已累积 hits（调用方按短退避
      缓存，下轮续传）；THS 未配置 Key / 代码表失败 → ({}, False)。

    2026-08-24 审查修复：锁内只做进度快照读写，网络请求全部移到锁外——原实现
    整段拉取循环持 _ths_progress_lock 最长 25s（fetch_gem_codes + ~14 批估值
    请求），任何并发进入者被整段阻塞。现快照→锁外拉取→重加锁提交（CAS 式推进：
    done 取 max、hits 合并；并发调用方重复拉同批结果幂等无害）。单线程主循环下
    行为与原实现完全一致。
    """
    from scanner import ths_api

    if not ths_api.get_api_key():
        _warn_ths("no_api_key", "HITHINK_FINANCE_API_KEY 未配置")
        return {}, False
    key = _today_key()
    # ── 快照阶段（锁内）：读当前进度 ──
    codes: list | None = None
    done = 0  # 预初始化消除 possibly-unbound：下方两个分支任一都会在用前重新赋值
    with _ths_progress_lock:
        st = _ths_progress.get(key)
        if st is not None:
            codes = list(st["codes"])
            done = st["done"]
    if codes is None:
        got_codes = ths_api.fetch_gem_codes()
        if not got_codes:
            # 实测根因（2026-09-22）：连续调用时本步被 THS 软限流，返回空表。
            # 此前完全静默 ⇒ 日志里只看得到下游问财的 AttributeError。
            _warn_ths("gem_codes_failed", "fetch_gem_codes() 返回空（接口失败/软限流）")
            return {}, False
        with _ths_progress_lock:
            st = _ths_progress.get(key)
            if st is None:
                # 顺手清理旧日期残留 key（当日未完成即永久留存，每个含 ~1400
                # code 列表，防长跑内存累积；2026-08-24 审查卫生项）
                for k in [k for k in _ths_progress if k != key]:
                    _ths_progress.pop(k, None)
                st = {"codes": got_codes, "done": 0, "hits": {}}
                _ths_progress[key] = st
            codes = list(st["codes"])
            done = st["done"]
    # ── 拉取阶段（锁外）：只处理本地快照之后的未完成批次 ──
    deadline = time.time() + FUND_RISK_FETCH_TIMEOUT
    batches = [codes[i : i + _VALUATION_BATCH_SIZE] for i in range(0, len(codes), _VALUATION_BATCH_SIZE)]
    new_hits: dict[str, str] = {}
    while done < len(batches) and time.time() < deadline:
        vals = ths_api.fetch_valuations(batches[done])
        if vals is None:
            break  # 本批失败：不推进 done，下轮从该批重试
        for code, pb in vals.items():
            # 防御：pb 为 None/脏值跳过（真实 fetch_valuations 已过滤，双保险）
            if pb is not None and pb < 0:
                sym = _code_to_xq(code)
                if sym:
                    new_hits[sym] = FUND_RISK_REASON
        done += 1
    # ── 提交阶段（锁内）：合并命中、推进 done ──
    with _ths_progress_lock:
        st = _ths_progress.setdefault(key, {"codes": codes, "done": 0, "hits": {}})
        st["hits"].update(new_hits)
        st["done"] = max(st["done"], done)
        merged_hits = dict(st["hits"])
        complete = st["done"] >= len(batches)
        if complete:
            _ths_progress.pop(key, None)  # 定稿后清进度（防长跑内存累积）
    if complete:
        logger.info("财务风险 THS 增量拉取完成：%d 只 GEM / %d 只资不抵债", len(codes), len(merged_hits))
        return merged_hits, True
    return merged_hits, False


def fetch_fund_risk_map() -> dict[str, str]:
    """获取当日资不抵债股集合，返回 {xq_symbol: reason}。失败返回 {}。

    主源 THS 官方估值快照（增量），兜底 pywencai 问财（未安装/失败自动跳过）。
    进程缓存优先：成功结果 FUND_RISK_TTL_SEC（默认一天）内只查一次；
    失败/增量未完成/空结果短退避缓存 FUND_RISK_FAIL_TTL_SEC（一扫描周期）
    后重试——避免故障期每轮扫描都白等。
    """
    cached = _cache_get()
    if cached is not None:
        return cached
    # ── 主源：THS 官方估值快照（增量跨轮）──
    try:
        result, complete = _fetch_fund_risk_ths()
        if result or complete:
            # 部分完成也先返回已命中子集（硬过滤多覆盖好过漏），按短退避缓存
            # 以便下轮续传；完全完成则按结果是否为空选 TTL。
            ttl = FUND_RISK_TTL_SEC if complete else FUND_RISK_FAIL_TTL_SEC
            if not result and not complete:
                ttl = FUND_RISK_FAIL_TTL_SEC
            _cache_put(result, ttl=ttl)
            return result
    except Exception as e:  # noqa: BLE001  第三方库边界（THS SDK），异常类型不可枚举
        # 保留宽捕获的理由（与 _finalize_today_klines 同族）：ths_api 是第三方 SDK，
        # 可能抛任意类型异常，不能因为未纳入 EXTERNAL_FAILURES 就中断主源→兜底降级。
        # 2026-08-30 补：把异常类型打进日志——AGENTS.md 反对的是「静默吞掉且无法区分
        # 外部抖动 vs 我们的 bug」，宽捕获本身在本边界是合理的，无痕才是问题。
        logger.warning("财务风险 THS 主源异常，降级 pywencai: %s: %s", type(e).__name__, e)
    # ── 兜底：pywencai 问财（原实现）──
    # 2026-08-29：原变量也叫 result（与上方 THS 分支的 result 同名），mypy 报
    # no-redef 且带注解的二次绑定掩盖了上方分支的类型。改名以隔离两条路径。
    wc_result: dict[str, str] = {}
    try:
        import pywencai  # noqa: PLC0415
    except ImportError:
        # 2026-08-30：原为 `except Exception`。可选依赖缺失是 ImportError，
        # 除此之外的一切（语法/属性错误等）都是真 bug，不该被静默成「未安装」。
        _warn_missing_pywencai()
        return wc_result
    try:
        df = bounded_call(lambda: pywencai.get(query=FUND_RISK_QUERY, loop=True), FUND_RISK_FETCH_TIMEOUT)
        for sym in _extract_xq_symbols(df):
            wc_result[sym] = FUND_RISK_REASON
    except Exception as e:  # noqa: BLE001  第三方库边界（pywencai/pandas），异常类型不可枚举
        # fail-open + 短退避：查询异常/超时缓存空结果 FUND_RISK_FAIL_TTL_SEC，下轮扫描重试
        # 同上方 THS 分支：宽捕获是第三方边界的正确选择，但必须留下痕迹——
        # 2026-08-30 补 type(e).__name__，让「外部抖动」与「我们的 bug」可区分。
        logger.warning("问财查询失败，短退避后重试: %s: %s", type(e).__name__, e)
        _cache_put({}, ttl=FUND_RISK_FAIL_TTL_SEC)
        return {}
    # 成功但空结果（异常，正常应恒有资不抵债股）：同样短退避，避免每轮重复查询
    _cache_put(wc_result, ttl=FUND_RISK_TTL_SEC if wc_result else FUND_RISK_FAIL_TTL_SEC)
    return wc_result


def collect_fund_risk(conn, symbols: list[str]) -> dict[str, str]:
    """收集候选符号的财务风险标记，返回 {xq_symbol: reason}。

    流程：进程缓存 → THS 估值快照增量拉取（主源）→ pywencai 问财（兜底）
    （**读取路径无 DB 回退**，见模块 docstring）。
    命中符号将被打"财务风险"硬过滤标签（orchestrator 组装候选时应用）。
    受 ENABLE_FUND_RISK（RTS_ENABLE_FUND_RISK 环境变量）总开关控制：关闭时直接返回空。
    两源皆不可用 → 返回空 dict（fail-open）。
    """
    if not ENABLE_FUND_RISK:
        return {}
    if not symbols:
        return {}
    # 冷启动预热宽限期：后台线程正在拉，缓存还没好 ⇒ 本轮 fail-open 跳过，
    # 不阻塞主循环等 17.8s。预热完成后缓存命中，下轮照常过滤（见 start_fund_risk_warmup）。
    if time.time() < _warmup_until and _cache_get() is None:
        return {}
    uniq = list(dict.fromkeys(symbols))
    fetched = fetch_fund_risk_map()
    if not fetched:
        return {}
    # 仅保留当前候选命中子集（问财返回全市场，只需本批符号的）
    result = {sym: fetched[sym] for sym in uniq if sym in fetched}
    # DB 落库：重启/掉榜后展示层（stock_report）仍可读当日财务风险状态
    if result and conn is not None:
        with contextlib.suppress(*EXTERNAL_FAILURES):  # 外部依赖降级，非代码错误
            save_market_extra_cache(
                conn,
                {sym: {"reason": reason} for sym, reason in result.items()},
                _DATA_TYPE,
            )
    return result


def get_fund_risk_from_db(conn, symbol: str) -> str | None:
    """从 DB 读当日某符号的财务风险 reason（stock_report 展示用）。无则 None。

    conn 不可用（None）时同样返回 None——展示路径不得因数据源故障中断。
    2026-09-13 显式判空：此前该契约由 get_market_extra_cache 的宽捕获隐式兜住
    （None 连接抛 AttributeError 被吞），查询层收窄为 sqlite3.Error 后该隐式依赖
    暴露。契约声明在定义它的地方，而不是依赖下层的宽捕获。
    （已关闭/损坏的连接仍由 sqlite3.Error 路径兜住，无需在此处理。）
    """
    if conn is None:
        return None
    try:
        db = get_market_extra_cache(conn, [symbol], _DATA_TYPE)
        payload = db.get(symbol)
        if payload:
            return str(payload.get("reason") or "")
    except EXTERNAL_FAILURES:
        pass  # 外部依赖降级，非代码错误
    return None
