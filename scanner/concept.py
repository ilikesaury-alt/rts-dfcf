"""概念板块数据源（东财 F10）+ 驱动概念聚合。

个股所属概念来自东方财富 F10 CoreConception 接口（纯 HTTP GET，无需 cookie）。
「驱动概念」= 从今日飙升池聚合：个股所属概念中，今日飙升成员最多 / 成员涨幅
最强的板块，用于综合排序「板块」列展示"当前推动票上涨的概念或板块"。

概念归属低频变动，DB 缓存（concept_cache 表）按 CONCEPT_CACHE_TTL_DAYS 天复用；
进程内再叠加短 TTL 缓存，避免同一轮扫描重复读 DB。
本模块只影响展示，不参与任何打分逻辑。

2026-09-22 追加 `display_board_map` / `attach_display_boards`：飙升区 A/B 两段
「板块」列的取值单源，与 v1 池选的 `view.model._entry_sector` 同一条回退链、
同一批数据源（同票同名），见两函数 docstring。
"""

import contextlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from scanner import api
from scanner.config import (
    CONCEPT_API_TIMEOUT,
    CONCEPT_CACHE_TTL_DAYS,
    CONCEPT_FETCH_PHASE_DEADLINE,
    CONCEPT_MAX_FETCH_THREADS,
    CONCEPT_NOISE_BOARD_SUFFIXES,
    CONCEPT_NOISE_BOARDS,
    CONCEPT_PROCESS_TTL_SEC,
)
from scanner.database import get_concepts_cache, get_today_recommendations, save_concepts_cache
from scanner.net import EASTMONEY_HEADERS
from scanner.sector import classify_sector
from scanner.utils import EXTERNAL_FAILURES
from scanner.utils import cache_put as _cache_put

logger = logging.getLogger(__name__)


# 进程内缓存：symbol → (concepts, fetched_ts)，跨 scan 复用、避免同轮重复查 DB
_concept_ttl_cache: dict[str, tuple[list[str], float]] = {}
_concept_lock = threading.Lock()


def _is_noise_board(name: str) -> bool:
    """判断是否为噪音板块（地域/风格/指数成分/涨停梯队等，不反映推动逻辑）。"""
    if not name:
        return False
    if name in CONCEPT_NOISE_BOARDS:
        return True
    # 指数成分/风格类板块常以数字结尾（深成500/中证800/央视50），真实概念板块不会
    if name[-1].isdigit():
        return True
    return any(name.endswith(suffix) for suffix in CONCEPT_NOISE_BOARD_SUFFIXES)


def fetch_stock_boards(symbol: str) -> list[str]:
    """拉取个股概念归属（东财 F10）。失败或全部为噪音时返回 []。"""
    with contextlib.suppress(*EXTERNAL_FAILURES):  # 外部依赖降级，非代码错误
        api._throttle()
    url = f"https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code={symbol}"
    try:
        resp = requests.get(url, headers=EASTMONEY_HEADERS, timeout=CONCEPT_API_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except EXTERNAL_FAILURES as e:
        logger.warning("概念拉取失败 %s: %s", symbol, e)
        return []
    boards: list[str] = []
    # 东财反爬可能返回 JSON 数组/字符串而非 dict（2026-09-29 审查修复）：
    # 非 dict 时 data.get 抛 AttributeError——不在 EXTERNAL_FAILURES 内，
    # 会穿透 _fetch_many 的捕获直达主循环。
    if not isinstance(data, dict):
        logger.warning("概念拉取失败 %s: 响应非 JSON 对象", symbol)
        return []
    seen: set[str] = set()
    for item in data.get("ssbk", []) or []:
        name = item.get("BOARD_NAME", "")
        if not name or name in seen:
            continue
        seen.add(name)
        if _is_noise_board(name):
            continue
        boards.append(name)
    return boards


def _fetch_many(symbols: list[str], deadline: float | None = None) -> dict[str, list[str]]:
    """并行拉取多只股票的概念归属（线程池 + 节流 + 阶段限时）。

    2026-08-20：此前 as_completed 无限等待全部完成——首次/DB 过期日最坏
    ceil(N/8)×CONCEPT_API_TIMEOUT ≈ 40s 阻塞主扫描线程（与 KLINE_FETCH_DEADLINE
    的"单轮有界"承诺不一致）。现加 CONCEPT_FETCH_PHASE_DEADLINE 上限，超时剩余票
    不回填（本轮无概念 → 回退 classify_sector/"其他"，下轮 TTL/DB 再补）。
    """
    result: dict[str, list[str]] = {}
    if not symbols:
        return result
    dl = deadline if deadline is not None else time.time() + CONCEPT_FETCH_PHASE_DEADLINE
    pool = ThreadPoolExecutor(max_workers=CONCEPT_MAX_FETCH_THREADS)
    futs = {pool.submit(fetch_stock_boards, s): s for s in symbols}
    try:
        for fut in as_completed(futs, timeout=max(0.0, dl - time.time())):
            sym = futs[fut]
            try:
                boards = fut.result()
                if boards:
                    result[sym] = boards
            except EXTERNAL_FAILURES as e:
                logger.warning("概念拉取异常 %s: %s", sym, e)
    except TimeoutError:
        remaining = sum(1 for f in futs if not f.done())
        logger.warning("概念拉取阶段超时（>%.0fs），剩余 %d 只未拉取", CONCEPT_FETCH_PHASE_DEADLINE, remaining)
    finally:
        # 关键：shutdown(wait=False) + cancel_futures——不用 `with` 语句（其退出时
        # wait=True 会等挂起线程全部完成，deadline 形同虚设）。取消剩余任务让 daemon
        # 线程自行结束，立即返回不阻塞主扫描线程。
        pool.shutdown(wait=False, cancel_futures=True)
    return result


def _collect_concepts(conn, symbols: list[str]) -> dict[str, list[str]]:
    """收集符号的概念归属：进程缓存 → DB 缓存 → 并行拉取缺失并落库。

    返回 {symbol: [概念名]}。只包含成功拿到且过滤噪音后的结果。
    """
    now = time.time()
    result: dict[str, list[str]] = {}
    missing: list[str] = []
    for sym in set(symbols):
        with _concept_lock:
            hit = _concept_ttl_cache.get(sym)
            if hit and now - hit[1] < CONCEPT_PROCESS_TTL_SEC:
                # 返回拷贝：直接吐内部 list 引用的话，调用方原地 mutate 会污染缓存，
                # 后续 TTL 窗口内的所有读取都拿到被改坏的数据（审查卫生项）。
                result[sym] = list(hit[0])
                continue
        missing.append(sym)

    if not missing:
        return result

    db = get_concepts_cache(conn, missing, CONCEPT_CACHE_TTL_DAYS)
    still_missing: list[str] = []
    for sym in missing:
        if sym in db and db[sym]:
            result[sym] = list(db[sym])  # 复制避免污染 DB 缓存
            with _concept_lock:
                _cache_put(_concept_ttl_cache, sym, (db[sym], now))
        else:
            still_missing.append(sym)

    if still_missing:
        fetched = _fetch_many(still_missing)
        save_concepts_cache(conn, fetched)
        for sym, boards in fetched.items():
            result[sym] = boards
            with _concept_lock:
                _cache_put(_concept_ttl_cache, sym, (boards, now))
    return result


def _driving_for(sym: str, concepts_map: dict[str, list[str]], board_members: dict[str, list[float]]) -> str:
    """选个股的「推动概念」：今日飙升成员最多且成员涨幅最强的概念。

    评分 = 成员数 × (1 + 平均涨幅/10)，同时奖励"参与度"与"上涨强度"。
    若所属概念今日均无飙升成员（票不在池 / 板块无共振），回退到 F10 首要板块，
    避免退化成"其他"（首要板块 = 东财 F10 顺序首个非噪音板块，通常是行业归属）。
    """
    boards = concepts_map.get(sym)
    if not boards:
        return ""
    best = ""
    best_score = -1.0
    for b in boards:
        members = board_members.get(b)
        if not members:
            continue
        avg = sum(members) / len(members)
        score = len(members) * (1 + avg / 10.0)
        if score > best_score:
            best = b
            best_score = score
    return best or boards[0]


def compute_driving_concepts(conn, symbols: list[str], surge_pool: list) -> dict[str, str]:
    """计算每只 symbol 的「当前推动概念」。

    surge_pool: 今日飙升池（含 .symbol / .percent），用于聚合每个概念今日的推动强度。
    返回 {symbol: 概念名}；无可用概念时回退 classify_sector(名称)，仍为空则 "其他"。
    """
    pool_by_sym = {s.symbol: s for s in surge_pool}
    # 驱动计数需要全飙升池的概念归属，不只候选
    # （str() 收敛：surge_pool 无类型标注使 keys() 推导为 Any，直接并集会让
    #  _collect_concepts 的 list[str] 形参报 arg-type，2026-09-05 类型收敛）
    all_syms: set[str] = {str(x) for x in set(symbols) | set(pool_by_sym.keys())}
    concepts_map = _collect_concepts(conn, list(all_syms))

    # board → 今日飙升成员涨幅列表
    board_members: dict[str, list[float]] = {}
    for sym, s in pool_by_sym.items():
        for board in concepts_map.get(sym, []):
            board_members.setdefault(board, []).append(s.percent or 0.0)

    result: dict[str, str] = {}
    for sym in symbols:
        s = pool_by_sym.get(sym)
        driving = _driving_for(sym, concepts_map, board_members)
        if not driving and s is not None:
            driving = classify_sector(s.name)
        result[sym] = driving or "其他"
    return result


# ── 展示行「板块」列的取值单源（2026-09-22，飙升区 A/B 两段共用）────────────


def display_board_map(
    conn,
    symbols: list[str],
    names: dict[str, str],
    *,
    fetch: bool = True,
) -> dict[str, str]:
    """展示行用的板块名：与 `view.model._entry_sector` **同构**的回退链。

    为什么不直接调 `_entry_sector`：它吃 `RecommendationRow | dict`，靠
    `entry["concept"]` / `entry["_candidate"]` 取值；飙升区两段的行是
    `hot_watch.HotCandidate` / `offboard_watch.OffboardCandidate`，没有那些键。
    这里取的是**同一条链的同一批数据源**，不是把规则再抄一遍：

      ① 当日 `recommendations.concept`
         v1 池选「板块」列的第①级就是它，且两处都经 `get_today_recommendations`
         读同一批行 ⇒ 同一只票若同时出现在 v1 池选与飙升 A 段，两处**必然显示同一个
         名字**。这是本函数存在的主要理由（A/B 段与 v1 同屏并列，同票两种板块名会
         被读成两个不同的判断）。①落空时 v1 那侧的行也不在（它就是靠 recommendations
         出行的），故不存在「可比却不同名」的情形。
      ② `concept_cache` → 东财 F10 **首要板块** `boards[0]`
         不跑 `_driving_for` 的共振聚合 —— B 段票按定义「榜外」，不可能是任何概念的
         推动成员，聚合对它恒退化到 `boards[0]`；A 段在 v1 池选里的票已由①覆盖。
         `fetch=False` 时只读缓存不发 F10（A 段走这条：榜内票已被主线拉进缓存，
         见 `config_hot_watch.OFFBOARD_BOARD_FETCH` 的说明）。
      ③ `classify_sector(名称)` —— `_entry_sector` 末级同款，无关键词命中返回「其他」。

    纯展示，不参与任何打分/排序（本模块既有契约）。fail-open：任一级失败只降级到
    下一级，绝不抛出 —— 板块列拿不到值只该显示 `—`，不该拖垮本区产出。
    """
    if not symbols:
        return {}
    wanted = set(symbols)
    out: dict[str, str] = {}

    # ① 当日已落库的推动概念。降级按 debug 记：这一级本就可能整体落空（表里没有
    # 今日行 / 该票未落库），②③ 是设计内的正常去处，不是异常。
    if conn is not None:
        try:
            for row in get_today_recommendations(conn):
                sym = str(row.get("symbol") or "")
                if sym not in wanted:
                    continue
                concept = str(row.get("concept") or "").strip()
                if concept:
                    out[sym] = concept
        except EXTERNAL_FAILURES as e:
            logger.debug("展示板块①级(recommendations.concept)读取失败，转②: %s", e)

    rest = [s for s in symbols if s not in out]
    if not rest:
        return out

    # ② 概念归属缓存（fetch=False 时只读 DB/进程缓存，不发 F10）
    if conn is not None:
        try:
            concepts_map = _collect_concepts(conn, rest) if fetch else _cached_concepts(conn, rest)
        except EXTERNAL_FAILURES as e:
            logger.warning("展示板块②级(concept)取数失败，转③: %s", e)
            concepts_map = {}
        for sym in rest:
            boards = concepts_map.get(sym)
            if boards:
                out[sym] = str(boards[0])

    # ③ 名称关键词兜底（classify_sector 无命中即返回「其他」，不会留空）
    for sym in rest:
        out.setdefault(sym, classify_sector(names.get(sym) or ""))
    return out


def _cached_concepts(conn, symbols: list[str]) -> dict[str, list[str]]:
    """只读 concept_cache + 进程内缓存，**不发任何网络请求**（`fetch=False` 的②级）。"""
    now = time.time()
    result: dict[str, list[str]] = {}
    missing: list[str] = []
    for sym in set(symbols):
        with _concept_lock:
            hit = _concept_ttl_cache.get(sym)
            if hit and now - hit[1] < CONCEPT_PROCESS_TTL_SEC:
                result[sym] = list(hit[0])
                continue
        missing.append(sym)
    if not missing:
        return result
    db_hit = get_concepts_cache(conn, missing, CONCEPT_CACHE_TTL_DAYS)
    for sym, boards in db_hit.items():
        if boards:
            result[sym] = list(boards)
            with _concept_lock:
                _cache_put(_concept_ttl_cache, sym, (boards, now))
    return result


def attach_display_boards(conn, items, *, fetch: bool = True) -> None:
    """就地为展示行填 `sector`（飙升区 A/B 两段共用入口，渲染层只读不算）。

    只喂**最终展示行**（调用方切完 `top_n` 再调）⇒ ②级补拉的量被压到 ≤ 展示行数，
    稳态下概念缓存已命中则零请求。
    失败只留空（渲染为 `—`），绝不影响本区产出 —— 与两段的 fail-open 边界一致。
    """
    targets = [it for it in items if getattr(it, "symbol", "")]
    if not targets:
        return
    board_map = display_board_map(
        conn,
        [it.symbol for it in targets],
        {it.symbol: str(it.name or "") for it in targets},
        fetch=fetch,
    )
    for it in targets:
        it.sector = board_map.get(it.symbol, "")
