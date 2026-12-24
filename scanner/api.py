import logging
import sys
import threading
import time
from datetime import datetime
from datetime import time as _dt_time
from typing import Any

import requests

from scanner.config import (
    BEIJING_TZ,
    HEADERS,
    INDEX_CACHE_TTL_SEC,
    INTRADAY_CACHE_FAIL_TTL_SEC,
    INTRADAY_CACHE_TTL_SEC,
    MINUTE_DATA_CACHE_TTL_SEC,
    REQUEST_CONNECT_TIMEOUT,
    REQUEST_TIMEOUT,
    SENTIMENT_AVG_TOP10_BOILING,
    SENTIMENT_AVG_TOP10_COOL,
    SENTIMENT_AVG_TOP10_WARM,
    SENTIMENT_BOILING,
    SENTIMENT_COOL,
    SENTIMENT_FROZEN,
    SENTIMENT_PCT_GT5_BOILING,
    SENTIMENT_PCT_GT5_COOL,
    SENTIMENT_PCT_GT5_WARM,
    SENTIMENT_WARM,
    TACTICS_MINUTE_VOL_RECENT_BARS,
    TACTICS_STEADY_RISE_MINS,
    XQ_HANDSHAKE_COOLDOWN_BASE,
    XQ_HANDSHAKE_COOLDOWN_MAX,
    resolve_xq_cookie,
)
from scanner.models import KlineBar, make_kline_bar
from scanner.utils import EXTERNAL_FAILURES
from scanner.utils import cache_put as _cache_put
from scanner.utils import to_float as _num

logger = logging.getLogger(__name__)


# ── 雪球 cookie 失效自愈（2026-08-12）──
# 长驻扫描进程的 session 在启动时经 make_session() 建立一次，运行中永不刷新。
# cookie 失效后所有 API 请求返回 401/403 或被重定向到 passport 登录页，K 线补拉
# 静默失败（上层拿 None 回退旧缓存），四策略基于数日前旧数据评分 → 列表饿死，
# 直到手动重启进程才恢复（实测 8-12 榜上 24 只仅 7 只拉到当日 bar，新 session 4.4s 拉全）。
# 在统一请求层检测失效信号并原地重建 cookie 重试一次，所有调用方
# （kline/分时/榜单/市值/指数）自动受益，无需各自处理。
_session_refresh_lock = threading.Lock()

# 单轮行情批量补全缓存：由主循环在轮首 begin/轮末 end 清空；仅在一轮内复用跨模块
# 重叠 symbols 的批量报价，避免 A/B/C/主板/主力异动各自重复请求同一批股票。
_QUOTE_ROUND_LOCK = threading.Lock()
_QUOTE_ROUND_CACHE: dict[str, dict] = {}
_QUOTE_ROUND_ACTIVE = False


def begin_quote_round() -> None:
    global _QUOTE_ROUND_ACTIVE
    with _QUOTE_ROUND_LOCK:
        _QUOTE_ROUND_CACHE.clear()
        _QUOTE_ROUND_ACTIVE = True


def end_quote_round() -> None:
    global _QUOTE_ROUND_ACTIVE
    with _QUOTE_ROUND_LOCK:
        _QUOTE_ROUND_CACHE.clear()
        _QUOTE_ROUND_ACTIVE = False


def _is_session_expired(resp: requests.Response) -> bool:
    """session 失效信号：401/403、400(token 过期)、被重定向到 passport 登录、
    200 却返回 HTML 登录页。

    2026-08-19 实测补 400/400016：cookie 失效/被清空后，雪球所有 v5 接口
    （batch/quote、kline、biaosheng、minute）统一返回
    HTTP 400 + {"error_code":"400016","error_description":"遇到错误，请刷新页面或者重新登录帐号后再试"}，
    而不是 401/403。此前只识别 401/403 → 自愈不触发 → 全批 400 重试失败 →
    市值批量查询返回空（"市值数据获取失败，小而美规则暂不生效"），K 线/榜单
    同链路静默失败。
    """
    if resp.status_code in (401, 403):
        return True
    # 567 = 雪球 WAF 的「请求异常已被安全策略拦截」挑战页（2026-10-21 实测：桌面
    # Chrome UA 握手即得 567，页面无 token）。归入失效信号，让自愈重建换 UA 档位。
    if resp.status_code == 567:
        return True
    if resp.status_code == 400:
        # token 过期信号（400016）—— 只对真正的失效签名触发重建，普通 400
        # 业务错误（参数错等）不误伤。
        try:
            body = resp.json()
        except (ValueError, AttributeError):
            return False
        return bool(isinstance(body, dict) and str(body.get("error_code")) == "400016")
    resp_url = getattr(resp, "url", "") or ""
    if "passport" in resp_url:
        return True
    ct = (resp.headers.get("Content-Type") or "") if hasattr(resp, "headers") else ""
    # 正常雪球 API 返回 JSON；HTML = 被重定向到登录页
    return resp.status_code == 200 and "text/html" in ct.lower()


# ── 雪球握手 UA 兜底（2026-10-21）──
# 故障：`GET https://xueqiu.com/hq` 用 config.HEADERS 里那条桌面 Chrome UA 请求时，
# 雪球 WAF 返回 **HTTP 567** 的「请求异常已被安全策略拦截」页面 —— 不写 xq_a_token，
# 只留一个 acw_tc。没 token 之后所有 /v5/ 接口一律 400 + error_code=400016，
# 于是「重建 cookie 后重试」这条自愈路径自身也永远拿不到 token：每轮都 400016，
# 飙升榜恒空、终端只剩「[!] 飙升榜数据为空，等待刷新...」。
# 实测（同机同 IP，逐条间隔 8~20s）：
#   桌面 Chrome UA                                   → 567，无 token
#   'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' 短 UA → 200，有 token
#   'Xueqiu/13.20 (iPhone; iOS 17.0; Scale/3.00)'    → 200，有 token
#   iPhone MicroMessenger UA                         → 200，有 token
# 且带 token 后**同一 Chrome UA** 调 new_list/kline/batch/minute/quotec 全部 200 ——
# 即 API 侧只认 token、不校验 UA，坏的仅是握手这一步。故按序试下面几档 UA，
# 任一档拿到 xq_a_token 即成功；全失败才放弃（并明确告警是反爬挑战而非 cookie 过期）。
_XUEQIU_HANDSHAKE_PROFILES: tuple[dict[str, str], ...] = (
    {"User-Agent": "Xueqiu/13.20 (iPhone; iOS 17.0; Scale/3.00)", "Accept": "application/json"},
    {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) MicroMessenger/8.0.44"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    },
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "application/json"},
)

XUEQIU_HANDSHAKE_URL = "https://xueqiu.com/hq"

# ── 雪球握手：EdgeOne 人机验证（2026-12-14）──
# 故障：`GET /hq` 从 567 拦截页升级为 **HTTP 200 + 腾讯 EdgeOne 勾选式人机验证页**
# （页面含 TencentEOCaptchaWidget / EO-Bot-Captcha-Token，只种 acw_tc）。症状与 567 同款：
# 拿不到 xq_a_token → 所有 /v5/ 接口 400 + 400016（new_list/kline 全灭）。
# 实测（同机同 IP，逐档试）：三档 UA + 完整浏览器请求头 + 浏览器公开 cookie → 全是验证页；
# `curl_cffi(impersonate="chrome")` 同一个 URL                             → 200 且带 token。
# ⇒ 判据是 **TLS 指纹**（JA3/JA4），不是 UA/请求头/cookie；且 token 拿到后交回普通
#   `requests` 会话调 /v5/ 一切正常（API 只认 token）——故只在握手这一步用 curl_cffi。
# curl_cffi 是可选依赖：缺失时退回下方 UA 档位轮试（WAF 不拦时照常可用）。
_CURL_HANDSHAKE_IMPERSONATIONS: tuple[str, ...] = ("chrome", "chrome124", "safari17_0")

# 外部 cookie 验活探针（size=1，最省）：粘来的 cookie 常已过期，不验活会把整轮扫描白喂 400016。
# 命名避开 token 字样：bandit S105 会把「名字像密钥」的 URL 常量误报成硬编码口令。
_XQ_PROBE_URL = (
    "https://stock.xueqiu.com/v5/stock/hot_stock/new_list.json?page=1&size=1&order=desc&order_by=rank_change&type=10"
)
# 人机验证页特征串（命中即证明「WAF 在握手这一步拦人」，而不是 cookie 过期）。
_EO_CHALLENGE_MARKERS = ("EO-Bot-Captcha-Token", "TencentEOCaptchaWidget")

# 握手退避状态：全败后冷却（指数退避，见 XQ_HANDSHAKE_COOLDOWN_*）。
_handshake_fail_streak = 0
_handshake_blocked_until = 0.0


def _has_auth_cookie(session: requests.Session) -> bool:
    """会话里是否已有雪球鉴权 cookie（xq_a_token）。

    这是握手的**唯一判据**：HTTP 200 不代表成功 —— 567 页面也可能被某些网关
    包成 200 HTML，而只留 acw_tc 的会话调任何 /v5/ 接口都是 400016。
    """
    try:
        return bool(session.cookies.get("xq_a_token"))
    except (AttributeError, TypeError, KeyError):
        return False


def _is_bot_challenge(resp: Any) -> bool:
    """握手的响应是否是人机验证页（EdgeOne，HTTP 200 + 特征串）。

    与 567 同一结论（WAF 拦在握手）、不同表现形态：2026-12-14 起 EdgeOne 把验证页
    包成**正常 200**，只看状态码会把「被拦」读成「雪球不发 cookie」。
    """
    if getattr(resp, "status_code", 0) != 200:
        return False
    text = getattr(resp, "text", "") or ""
    return any(marker in text for marker in _EO_CHALLENGE_MARKERS)


def _curl_requests_module() -> Any | None:
    """curl_cffi 的 requests 子模块（可选依赖，未安装返回 None）。

    单独抽一层为了可测：测试直接 monkeypatch 本函数，不靠网络也不靠假包。
    """
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        return None
    return curl_requests


def _handshake_via_curl_cffi() -> dict[str, str] | None:
    """用 curl_cffi 的浏览器 TLS 指纹握手，成功返回 cookie 字典（失败返回 None）。

    curl_cffi 未安装直接返回 None（上层退回 requests UA 轮试）；异常归入
    EXTERNAL_FAILURES —— curl_cffi 的 RequestsError 继承 OSError。
    """
    curl_requests = _curl_requests_module()
    if curl_requests is None:
        logger.debug("  curl_cffi 未安装，握手退回 requests UA 轮试")
        return None
    for impersonation in _CURL_HANDSHAKE_IMPERSONATIONS:
        try:
            cs = curl_requests.Session(impersonate=impersonation)
            resp = cs.get(XUEQIU_HANDSHAKE_URL, timeout=REQUEST_TIMEOUT)
        except EXTERNAL_FAILURES as e:
            logger.warning("  雪球握手(curl_cffi/%s)请求失败: %s", impersonation, e)
            continue
        cookies = dict(dict(cs.cookies))
        if cookies.get("xq_a_token"):
            logger.info("  雪球握手成功(curl_cffi/%s)", impersonation)
            return cookies
        logger.warning(
            "  雪球握手(curl_cffi/%s)未取得 token(HTTP %s%s)，换下一档指纹",
            impersonation,
            resp.status_code,
            "，人机验证页" if _is_bot_challenge(resp) else "",
        )
    return None


def _apply_cookie_string(session: requests.Session, raw: str) -> bool:
    """把 `a=1; b=2` 形式的 cookie 串灌进会话，返回其中是否含 xq_a_token。"""
    parsed: dict[str, str] = {}
    for part in (raw or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            parsed[k] = v.strip()
    if not parsed:
        return False
    session.cookies.update(parsed)
    return bool(parsed.get("xq_a_token"))


def _token_usable(session: requests.Session) -> bool:
    """外部 cookie 验活：打一次 /v5/ 轻探针（size=1）。

    只判 200 + `data` 非空；异常/非 200 一律视作不可用，交给握手通道重取。
    """
    try:
        resp = session.get(
            _XQ_PROBE_URL,
            timeout=(REQUEST_CONNECT_TIMEOUT, REQUEST_TIMEOUT),
        )
    except EXTERNAL_FAILURES as e:
        logger.warning("  外部 cookie 验活请求失败: %s", e)
        return False
    if resp.status_code != 200:
        return False
    try:
        body = resp.json()
    except (ValueError, AttributeError):
        return False
    return isinstance(body, dict) and body.get("data") is not None


def _reset_handshake_backoff() -> None:
    """握手成功后清冷却状态（失败计数归零）。"""
    global _handshake_fail_streak, _handshake_blocked_until
    _handshake_fail_streak = 0
    _handshake_blocked_until = 0.0


def _handshake(session: requests.Session, force: bool = False) -> bool:
    """取一个可用 xq_a_token，成功即把 cookie 灌进调用方持有的 session。

    三条通道按序，任一成功即返回 True：
      1. 外部 cookie（`RTS_XQ_COOKIE`）—— 人工逃生口，先做一次 /v5/ 验活；
      2. curl_cffi 浏览器 TLS 指纹握手 —— EdgeOne 验证页下唯一的自动通道；
      3. requests 各档 UA 轮试 —— curl_cffi 缺失/指纹也被拦时的最后手段。
    冷却期内（上轮全败后的指数退避）直接返回 False，不再发任何握手请求。
    调用方持有 session 引用不变；失败不抛错（由调用方决定告警/降级）。
    """
    remaining = _handshake_blocked_until - time.time()
    if not force and remaining > 0:
        logger.debug("  雪球握手冷却中(剩 %.0fs)，本轮跳过握手", remaining)
        return False

    session.cookies.clear()

    raw_cookie = resolve_xq_cookie()
    if raw_cookie:
        if _apply_cookie_string(session, raw_cookie) and _token_usable(session):
            _reset_handshake_backoff()
            logger.info("  雪球握手成功(外部 cookie RTS_XQ_COOKIE)")
            return True
        logger.warning("  外部 cookie RTS_XQ_COOKIE 不可用（缺 token 或已过期），改走自动握手")
        session.cookies.clear()

    cookies = _handshake_via_curl_cffi()
    if cookies:
        session.cookies.update(cookies)
        if _has_auth_cookie(session):
            _reset_handshake_backoff()
            return True

    for profile in _XUEQIU_HANDSHAKE_PROFILES:
        try:
            resp = session.get(XUEQIU_HANDSHAKE_URL, timeout=REQUEST_TIMEOUT, headers=profile)
        except EXTERNAL_FAILURES as e:
            logger.warning("  雪球握手请求失败(%s): %s", profile["User-Agent"][:32], e)
            continue
        if _has_auth_cookie(session):
            _reset_handshake_backoff()
            return True
        logger.warning(
            "  雪球握手未取得 token(HTTP %s%s, UA=%s)，换下一档 UA 重试",
            resp.status_code,
            "，人机验证页" if _is_bot_challenge(resp) else "",
            profile["User-Agent"][:32],
        )
    return False


def _refresh_session(session: requests.Session, force: bool = False) -> bool:
    """原地重建雪球 cookie（清空旧 cookie 后按三条通道取 token）。

    调用方持有的 session 引用不变（thread-local / adapter 单例均无感）。
    并发重建用锁串行，避免 intraday_fetch.parallel_fetch 多线程同时清 cookie 竞态。

    返回是否拿到鉴权 token（False = 被 WAF 拦在握手这一步，后续接口必然 400016）。
    全通道失败会记下指数退避冷却，期间 `_handshake` 直接失败，不再撞 WAF。
    """
    global _handshake_fail_streak, _handshake_blocked_until
    with _session_refresh_lock:
        ok = _handshake(session, force=force)
        if not ok:
            _handshake_fail_streak += 1
            wait = min(
                XQ_HANDSHAKE_COOLDOWN_MAX,
                XQ_HANDSHAKE_COOLDOWN_BASE * (2 ** (_handshake_fail_streak - 1)),
            )
            _handshake_blocked_until = time.time() + wait
            logger.error(
                "  雪球握手全部通道均未取得 token：第 %d 次失败，疑似人机验证/反爬挑战"
                "（腾讯 EdgeOne 或 HTTP 567，非 cookie 过期）—— 期间所有 /v5/ 接口都会 400016；"
                "%.0fs 内不再重试握手（指数退避），可在 .env 写 RTS_XQ_COOKIE 立即恢复",
                _handshake_fail_streak,
                wait,
            )
    return ok


def _request_with_retry(
    session: requests.Session,
    url: str,
    max_retries: int = 3,
    base_delay: float = 1.0,
    timeout: int | tuple | None = None,
) -> requests.Response:
    last_exc: requests.RequestException | None = None
    rebuilt = False
    # 2026-08-20 修复：session 重建后必须再给一次真正用上新 cookie 的尝试。
    # 原 range(max_retries)：若最后一次尝试（attempt=max_retries-1）才检测到 400016 失效，
    # refresh 成功后 continue 出循环 → raise 的是前几次的陈旧 Timeout（且 refresh 白做）。
    # 现多留 1 个配额给「已重建」场景；未重建则第 max_retries 次直接 break 保持原语义。
    for attempt in range(max_retries + 1):
        if attempt == max_retries and not rebuilt:
            break
        try:
            _throttle()
            # (connect, read) 双段超时：connect 短超时避免连不上挂死拖垮整轮扫描
            resp = session.get(url, timeout=timeout or (REQUEST_CONNECT_TIMEOUT, REQUEST_TIMEOUT))

            # session 失效自愈：cookie 失效（401/403/登录页）时重建后重试一次
            if not rebuilt and _is_session_expired(resp):
                rebuilt = True
                logger.warning("  雪球 session 疑似失效(HTTP %s)，重建 cookie 后重试 %s", resp.status_code, url[:60])
                try:
                    _refresh_session(session)
                except EXTERNAL_FAILURES as e:
                    logger.warning("  雪球 session 重建失败，按原逻辑继续: %s", e)
                time.sleep(1)
                continue

            if resp.status_code == 429:
                try:
                    retry_after = int(resp.headers.get("Retry-After", "5"))
                except (ValueError, TypeError):
                    retry_after = 5
                wait = min(retry_after, 30)
                if attempt < max_retries - 1:
                    logger.warning("  限流(429) %s, 等待%d秒后重试", url[:60], wait)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()

            if resp.status_code >= 500 and attempt < max_retries - 1:
                delay = base_delay * (2**attempt)
                logger.warning("  服务端错误(%d) %s, %.0f秒后重试", resp.status_code, url[:60], delay)
                time.sleep(delay)
                continue

            resp.raise_for_status()
            return resp

        except requests.Timeout as e:
            last_exc = e
            if attempt < max_retries - 1:
                delay = base_delay * (2**attempt)
                logger.warning("  超时 %s, %.0f秒后重试", url[:60], delay)
                time.sleep(delay)
        except requests.RequestException as e:
            last_exc = e
            if attempt < max_retries - 1:
                delay = base_delay * (2**attempt)
                logger.warning("  请求失败 %s, %.0f秒后重试: %s", url[:60], delay, e)
                time.sleep(delay)
    raise last_exc  # type: ignore


_last_api_call: float = 0
_throttle_lock = threading.Lock()


def _throttle(min_interval: float = 0.15):
    global _last_api_call
    # 锁内计算等待时间、预占槽位并睡眠——严格串行化，保证实际间隔 ≥ min_interval。
    # 旧实现 sleep 在锁外导致多线程并发时实际速率放大（6 工作线程可达 ~40 req/s）。
    with _throttle_lock:
        now = time.time()
        wait = max(0, min_interval - (now - _last_api_call))
        if wait > 0:
            time.sleep(wait)
        # 睡眠后更新，确保下一线程看到真实请求时间而非预估时间
        _last_api_call = time.time()


_cache_lock = threading.Lock()
_index_cache_lock = threading.Lock()
_intraday_cache_lock = threading.Lock()
_minute_data_cache_lock = threading.Lock()

_market_index_cache: tuple[float | None, str | None, float] = (None, None, 0)


def _bar_date_of(item: list) -> str | None:
    """kline item 首列时间戳 → 'YYYY-MM-DD'（北京时区）；脏值/缺列返回 None。

    2026-08-24 第二轮审查：原裸 fromtimestamp 依赖主机 TZ=CST——非 CST 主机上
    bar 日期偏移一天，market_index_log 血缘审计与旧 bar 告警系统性错位
    （与 ths_api 时区统一同族收口）。
    """
    try:
        ts = item[0]
        if isinstance(ts, (int, float)) and ts > 0:
            return datetime.fromtimestamp(ts / 1000, tz=BEIJING_TZ).strftime("%Y-%m-%d")
    except EXTERNAL_FAILURES:  # noqa: BLE001
        pass  # 外部依赖降级，非代码错误
    return None


def _warn_stale_index_bar(bar_date: str | None) -> None:
    """交易时段内读到非当日 bar → 告警（大盘标签可能按昨日涨幅失真）。

    2026-08-19 曾因 kline 接口 begin/count 语义错位，把当日 -6.26% 崩盘读成
    昨日 -0.93%（展示"大盘中性"）。count 修复后正常必取当日 bar，这里兜住
    "接口本身滞后"的残留场景——fail-loud 不静默。
    """
    if bar_date is None:
        return
    try:
        from scanner.trading_session import is_trading_day  # 惰性导入避免低层依赖上移

        now = datetime.now(BEIJING_TZ)
        if now.strftime("%H:%M") < "09:30":
            return  # 开盘前今日 bar 尚未生成，读到昨日属正常
        today = now.date().isoformat()
        if bar_date < today and is_trading_day(now.date()):
            print(f"  [!] 大盘指数读到旧 bar (date={bar_date}, 今日={today})——大盘标签可能失真", file=sys.stderr)
    except EXTERNAL_FAILURES:  # noqa: BLE001  交易日历异常不阻塞指数取数
        pass  # 外部依赖降级，非代码错误


def get_market_index_meta() -> tuple[float | None, str | None]:
    """返回最近一次大盘指数取数的 (涨幅, bar 日期)，供落库审计。

    bar 日期是「读到的是哪一天的数据」的权威证据——2026-08-19 曾把当日 -6.26%
    读成昨日 -0.93%，单看涨幅无法分辨（两者都是合法 float），bar 日期直接暴露隔日错位。
    """
    with _index_cache_lock:
        return _market_index_cache[0], _market_index_cache[1]


def fetch_market_index(session: requests.Session) -> float | None:
    global _market_index_cache
    now = time.time()
    with _index_cache_lock:
        if _market_index_cache[0] is not None and now - _market_index_cache[2] < INDEX_CACHE_TTL_SEC:
            return _market_index_cache[0]
    try:
        ts_ms = int(time.time() * 1000)
        # count 必须 ≥ 窗口内可能出现的最大 bar 数（3 天窗口最多 3 根交易日 bar）。
        # 雪球 kline 接口按 begin 返回**窗口内前 count 根**（非最近 count 根）：
        # begin=now-3d & count=2 只会拿到最旧两根 → items[-1] 错取昨日涨幅，
        # 当日崩盘/大涨全部失真（2026-08-19 实测创业板指 -6.26% 被读成昨日 -0.93%）。
        url = (
            f"https://stock.xueqiu.com/v5/stock/chart/kline.json"
            f"?symbol=SZ399006&begin={ts_ms - 86400 * 1000 * 3}&period=day&count=5&_={ts_ms}"
        )
        resp = _request_with_retry(session, url)
        # `(x or {})` 而非 `.get("data", {})`（2026-09-29 审查修复）：响应为
        # {"data": null} 时后者返回 None，链上 .get 抛 AttributeError——
        # 不在 EXTERNAL_FAILURES 内，穿透降级路径直达主循环兜底。
        items = (resp.json().get("data") or {}).get("item", [])
        if items and len(items[-1]) > 7:
            pct_raw = items[-1][7]
            bar_date = _bar_date_of(items[-1])
            if pct_raw is not None:
                # 类型防御（与 _num 同族）：大盘涨幅列偶发为字符串/NaN/inf 时统一强转，
                # 否则下游 enhancer._record_dimensions 的 `market_idx_pct > MARKET_STRONG_THRESHOLD`
                # 对字符串抛 TypeError，整轮扫描异常丢失。强转后 0.0 语义=中性，无加分。
                pct = _num(pct_raw)
                _warn_stale_index_bar(bar_date)
                with _index_cache_lock:
                    _market_index_cache = (pct, bar_date, now)
                return pct
    except EXTERNAL_FAILURES as e:
        print(f"  [!] 获取大盘指数失败: {e}", file=sys.stderr)
    return None


def compute_surge_sentiment(raw_items: list[dict]) -> dict:
    top10 = raw_items[:10]

    top10_pcts = [_num(item.get("percent")) for item in top10]
    avg_top10 = sum(top10_pcts) / len(top10_pcts) if top10_pcts else 0

    all_pcts = [_num(item.get("percent")) for item in raw_items]
    pct_gt_5 = sum(1 for p in all_pcts if p > 5)
    pct_lt_0 = sum(1 for p in all_pcts if p < 0)
    total = len(all_pcts) or 1

    rank_changes = [abs(_num(item.get("rank_change"))) for item in raw_items]
    avg_rank_churn = sum(rank_changes) / len(rank_changes) if rank_changes else 0

    pct_gt_5_ratio = pct_gt_5 / total

    if avg_top10 > SENTIMENT_AVG_TOP10_BOILING or pct_gt_5_ratio > SENTIMENT_PCT_GT5_BOILING:
        phase = "boiling"
        bonus = SENTIMENT_BOILING
    elif avg_top10 > SENTIMENT_AVG_TOP10_WARM or pct_gt_5_ratio > SENTIMENT_PCT_GT5_WARM:
        phase = "warm"
        bonus = SENTIMENT_WARM
    elif avg_top10 < SENTIMENT_AVG_TOP10_COOL and pct_gt_5_ratio < SENTIMENT_PCT_GT5_COOL and pct_lt_0 > total * 0.5:
        phase = "frozen"
        bonus = SENTIMENT_FROZEN
    elif avg_top10 < SENTIMENT_AVG_TOP10_COOL and pct_gt_5_ratio < SENTIMENT_PCT_GT5_COOL:
        phase = "cool"
        bonus = SENTIMENT_COOL
    else:
        phase = "neutral"
        bonus = 0

    return {
        "phase": phase,
        "bonus": bonus,
        "avg_top10_pct": round(avg_top10, 2),
        "pct_gt_5_ratio": round(pct_gt_5_ratio, 3),
        "pct_lt_0_count": pct_lt_0,
        "avg_rank_churn": round(avg_rank_churn, 0),
    }


def make_session() -> requests.Session:
    """建雪球会话并握手取 token。

    握手失败**不抛错**：留一个无 token 的会话返回，让首次 API 调用的
    `_is_session_expired`（400016/567）触发一次 `_refresh_session` 自愈 ——
    抛错会让 `_build_adapter` 在 THS 未配置时直接 RuntimeError 起不来，
    而「起来后自愈成功」比「起不来」好。
    """
    s = requests.Session()
    s.trust_env = False
    s.headers.update(HEADERS)
    ok = _refresh_session(s)
    if not ok:
        logger.error(
            "  雪球会话握手未取得 token（疑似人机验证/反爬挑战），后续调用已进入退避冷却 %s",
            XUEQIU_HANDSHAKE_URL,
        )
    return s


def fetch_kline(session: requests.Session, symbol: str, days: int = 15) -> list[KlineBar] | None:
    now = time.time()

    now_ms = int(now * 1000)
    begin_ms = now_ms - days * 86400 * 1000
    url = (
        f"https://stock.xueqiu.com/v5/stock/chart/kline.json"
        f"?symbol={symbol}&begin={begin_ms}&period=day&count={days}&type=qfq&_={now_ms}"
    )
    try:
        resp = _request_with_retry(session, url)
        # 解析段同入 try（2026-09-29 审查修复）：非法 JSON（反爬 HTML/截断响应）
        # 抛 ValueError、顶层非 dict 抛 AttributeError——此前解析在 try 外，
        # DATA_SOURCE="xueqiu" 单源模式下异常直传主循环丢整轮。
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None
        raw_items = data.get("item", [])
        if not raw_items:
            return None
    except EXTERNAL_FAILURES as e:
        logger.warning("K线获取失败 %s: %s", symbol, e)
        return None
    result = []
    for item in raw_items:
        # 短数组防护：API 偶发返回缺列 item 时跳过该根（与 _normalize_minute_item 同族），
        # 避免 IndexError 整批丢失。正常 kline 列序:
        # [timestamp, volume, open, high, low, close, chg, percent, turnoverrate, ...]
        if not isinstance(item, (list, tuple)) or len(item) < 8:
            continue
        ts = item[0]
        # 时间戳强转防御（与 _num 同族，数据入口单点）：API 偶发返回 None/字符串/
        # 非数字时 fromtimestamp(ts/1000) 抛 TypeError 会拖垮整只票的 K 线解析；
        # ts<=0（epoch 前）无法映射为有效交易日，同样跳过该根，避免产出 1970 脏日期。
        try:
            ts_f = float(ts)
            if ts_f <= 0:
                continue
            bar_date = datetime.fromtimestamp(ts_f / 1000, tz=BEIJING_TZ).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        # 统一走 make_kline_bar 契约：date 从北京时间戳解析、OHLCV/percent 数值强转、
        # close<=0 剔除。此前脏值按 0 处理由 analyze_* 兜底，现收敛到入口单点。
        bar = make_kline_bar(
            {
                # 雪球时间戳按北京时间生成，必须用北京时区解析，否则非 UTC+8 部署日期错位
                "date": bar_date,
                "open": item[2],
                "high": item[3],
                "low": item[4],
                "close": item[5],
                "volume": item[1],
                "percent": item[7],
            }
        )
        if bar is not None:
            bar["timestamp"] = ts_f
            result.append(bar)
    return result


# Circuit breaker state for biaosheng（值类型混合 int/float/list/bool，统一 Any 表达，
# 消除后续字典值算术的 object 推导错误，2026-09-05 类型收敛）
_biaosheng_cb: dict[str, Any] = {
    "failures": 0,
    "last_ok": 0.0,
    "cached": [],
    "cooldown_until": 0.0,
    "stale_warned": False,
}


def _warn_stale_cached(name: str, seconds: float) -> None:
    """获取失败返回陈旧榜单 → 终端醒目告警（一次/冷却期），否则下游无感知。"""
    print(f"  [!] {name} 获取失败，使用 {int(seconds)} 秒前缓存榜单（信号可能失真）", flush=True, file=sys.stderr)


def _biaosheng_circuit_breaker(raw_items: list[dict], success: bool = True) -> list[dict]:
    now = time.time()
    with _cache_lock:
        if success:
            _biaosheng_cb["failures"] = 0
            _biaosheng_cb["cooldown_until"] = 0
            _biaosheng_cb["last_ok"] = now
            _biaosheng_cb["stale_warned"] = False
            if raw_items:
                _biaosheng_cb["cached"] = raw_items
            return raw_items

        _biaosheng_cb["failures"] += 1
        fails = _biaosheng_cb["failures"]

        # 熔断条件：连续失败 >=3 次即进入熔断（无论缓存是否为空）。
        # 旧逻辑要求缓存非空才熔断，启动后前 3 次失败（缓存空）时永不熔断，
        # 持续请求已挂掉的 API 没有退避。
        if fails >= 3:
            cooldown = min(60 * (2 ** (fails - 3)), 600)
            _biaosheng_cb["cooldown_until"] = now + cooldown
            if _biaosheng_cb["cached"]:
                logger.warning("  [断路器] 飙升榜连续%d次失败, 进入%.0f秒熔断, 使用缓存数据", fails, cooldown)
                if not _biaosheng_cb["stale_warned"]:
                    _biaosheng_cb["stale_warned"] = True
                    _warn_stale_cached("飙升榜", now - _biaosheng_cb["last_ok"])
                return _biaosheng_cb["cached"]
            logger.warning("  [断路器] 飙升榜连续%d次失败, 进入%.0f秒熔断（无缓存可用）", fails, cooldown)
            return []

        if _biaosheng_cb["cached"]:
            logger.info("  飙升榜获取失败, 返回缓存数据(%.0fs前)", now - _biaosheng_cb["last_ok"])
            if not _biaosheng_cb["stale_warned"]:
                _biaosheng_cb["stale_warned"] = True
                _warn_stale_cached("飙升榜", now - _biaosheng_cb["last_ok"])
            return _biaosheng_cb["cached"]

        return []


#: 飙升榜一次扫描的**最大翻页数**（见 `fetch_biaosheng` docstring）。
#: 上限取 15 ≈ ceil(100/8)+1：单页被上游压到 8 条时的翻页轮数 + 一页余量。
_BIAOSHENG_MAX_PAGES = 15


def fetch_biaosheng(session: requests.Session, size: int = 100) -> list[dict]:
    """飙升榜前 `size` 条（跨页拼装，按 symbol 去重、保持上游顺序）。

    🔴 **必须翻页**（2026-11-13 实测）：上游把单页上限压到 8 条 —— 传 `size=100`
    也只回 `data.items_size=8`（换 `order_by` / 加 `count`,`limit` 等参数 / 换新会话
    都一样）。旧实现只取第 1 页 ⇒ 「飙升榜」退化成「飙升榜前 8 名」⇒ 当日创业板
    候选 1~2 只、多数翻绿 ⇒ v1 候选池整天 **0 只**（面板「创业板共 0 只」），
    且候选池为空会连带 `collect_market_extra` 不落资金流快照 ⇒ B/C 段一起哑掉。

    停止条件三条（缺一个就会死循环或少取）：
    ① 取满 `size`；② 某页条数 < 首页容量（= 末页）；③ 某页**零新增 symbol**
    （上游若不认 `page` 参数会反复回同一批，此时必须停）。
    正常日（单页就能给满 100）**第 2 页起不请求** —— 上游恢复旧行为时本函数零额外成本。
    """
    now = time.time()
    with _cache_lock:
        if now < _biaosheng_cb["cooldown_until"]:
            logger.info("  [断路器] 熔断中(剩余%.0fs), 使用缓存数据", _biaosheng_cb["cooldown_until"] - now)
            return _biaosheng_cb.get("cached") or []

    items: list[dict] = []
    seen: set[str] = set()
    page_cap = 0  # 首页实际容量（上游可能 < size）
    for page in range(1, _BIAOSHENG_MAX_PAGES + 1):
        ts = int(time.time() * 1000)
        url = (
            f"https://stock.xueqiu.com/v5/stock/hot_stock/new_list.json"
            f"?page={page}&size={size}&order=desc&order_by=rank_change&type=10&_={ts}"
        )
        try:
            resp = _request_with_retry(session, url)
            j = resp.json()
        except EXTERNAL_FAILURES as e:
            logger.error("飙升榜获取失败(第%d页): %s", page, e)
            # 前几页已到手 ⇒ 用部分数据（尾页抖动不该让整榜归零）；第 1 页就失败 ⇒
            # 按软错误走熔断退避（原语义不变）。
            if items:
                return _biaosheng_circuit_breaker(items, success=True)
            return _biaosheng_circuit_breaker([], success=False)
        data = j.get("data") if isinstance(j, dict) else None
        page_items = (data or {}).get("items", []) if isinstance(data, dict) else []
        # 软错误（HTTP 200 但 data 缺失/为空）：视为失败走熔断退避，
        # 避免每次扫描重置熔断计数、持续轰击已挂掉的接口。
        if not page_items:
            if items:
                break  # 翻到末页之后（page > 总页数）
            logger.warning("飙升榜返回空 data（软错误），按失败处理")
            return _biaosheng_circuit_breaker([], success=False)
        added = 0
        for it in page_items:
            sym = it.get("symbol") if isinstance(it, dict) else None
            if sym:
                if sym in seen:
                    continue
                seen.add(sym)
            items.append(it)
            added += 1
        if page_cap == 0:
            page_cap = len(page_items)
        if added == 0 or len(page_items) < page_cap or len(items) >= size:
            break
    return _biaosheng_circuit_breaker(items, success=True)


def _quote_high_pct(q: dict) -> float | None:
    """当日最高涨幅（%）：由 quote 的 high 与昨收(last_close/prev_close)计算。

    供推荐后反转移出（mark_reversed_recommendations）以「从当日最高价回落」衡量动量衰减。
    high/base 任一缺失或 ≤0 时返回 None（无法度量 → 调用侧 fail-open）。
    """
    high = _num(q.get("high"))
    base = _num(q.get("prev_close")) or _num(q.get("last_close"))
    if high > 0 and base > 0:
        return (high / base - 1) * 100
    return None


def fetch_market_caps_batch(session: requests.Session, symbols: list[str]) -> dict[str, dict]:
    if not symbols:
        return {}

    result: dict[str, dict] = {}

    for i in range(0, len(symbols), 50):
        batch = symbols[i : i + 50]
        sym_str = ",".join(batch)
        url = f"https://stock.xueqiu.com/v5/stock/batch/quote.json?symbol={sym_str}"
        try:
            resp = _request_with_retry(session, url)
            data = resp.json().get("data", {})
            # batch/quote.json 返回结构为 {symbol: {"quote": {...}, ...}}，
            # 也可能为 {"items": [...]} 形态，两种都兼容。
            if isinstance(data, dict) and "items" not in data:
                for sym, entry in data.items():
                    q = entry.get("quote") if isinstance(entry, dict) else entry
                    if not isinstance(q, dict) or not q.get("symbol"):
                        q = entry if isinstance(entry, dict) else {}
                    qsym = q.get("symbol", sym)
                    if qsym:
                        result[qsym] = {
                            "market_cap": _num(q.get("market_capital")),
                            "circ_market_cap": _num(q.get("float_market_capital")),
                            "turnover_rate": _num(q.get("turnover_rate")),
                            "current": _num(q.get("current")),
                            "percent": _num(q.get("percent")),
                            "high_pct": _quote_high_pct(q),
                        }
            else:
                items = data.get("items", []) if isinstance(data, dict) else []
                for item in items:
                    q = item.get("quote") if isinstance(item, dict) else {}
                    if not q or not q.get("symbol"):
                        q = item if isinstance(item, dict) else {}
                    sym = q.get("symbol", "")
                    if sym:
                        result[sym] = {
                            "market_cap": _num(q.get("market_capital")),
                            "circ_market_cap": _num(q.get("float_market_capital")),
                            "turnover_rate": _num(q.get("turnover_rate")),
                            "current": _num(q.get("current")),
                            "percent": _num(q.get("percent")),
                            "high_pct": _quote_high_pct(q),
                        }
        except EXTERNAL_FAILURES as e:
            print(f"  [!] 市值批量查询失败(批次{i // 50 + 1}): {e}", file=sys.stderr)
            continue

    if not result:
        # 注意：此处只代表「雪球单源失败」。上层 FallbackAdapter 会先尝试 akshare 兜底，
        # 且 scan_with_raw 还有 DB 陈旧缓存兜底。故降级为 logger，不在此打印 [!] 告警——
        # 否则会先于兜底链路误报"市值获取失败"，造成双源抖动时虚假恐慌（2026-08-20）。
        logger.warning("雪球市值批量查询返回空（上层将尝试 akshare / DB 陈旧缓存兜底）")

    return result


# ── hot_watch 行情补全（2026-09-11 自 rts-xueqiu 合入）──
# 飙升榜（hot_stock/new_list.json）只给 code/name/percent/current/rank_change 等热度字段，
# **不含 volume / 成交额 / 市值 / 换手 / 量比 / 涨停价**，必须二次补全才能做硬性排除与量能打分。
# 两个接口的字段差异（2026-09-11 实测，据此分工，勿互换）：
#   batch/quote.json（批量，2 请求/100 票）：
#     有 symbol/code/name/exchange/status/current/percent/volume/amount/
#        turnover_rate/market_capital/float_market_capital/last_close/high/low
#     无 volume_ratio、limit_up、limit_down（实测恒为 None）
#   quote.json?extend=detail（单票，1 请求/票）：额外有 volume_ratio / limit_up / limit_down
# 故策略：批量补全全量候选做排除与打分（便宜），仅对最终前 N 名单票补 detail 拿量比。

_HOT_QUOTE_FIELDS = (
    "symbol",
    "code",
    "name",
    "exchange",
    "status",
    "current",
    "percent",
    "chg",
    "open",
    "volume",
    "amount",
    "turnover_rate",
    "market_capital",
    "float_market_capital",
    "last_close",
    "high",
    "low",
)


def _hot_pick_quote(payload: dict) -> dict:
    """从 batch/quote 或 quote 响应里取出 quote 字典（兼容两种响应形态）。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    if "quote" in data and isinstance(data["quote"], dict):
        return data["quote"]
    if "items" in data:
        items = data.get("items") or []
        if items and isinstance(items[0], dict):
            inner = items[0]
            q = inner.get("quote")
            return q if isinstance(q, dict) else inner
    return {}


def fetch_hot_quotes_batch(session: requests.Session, symbols: list[str], batch_size: int = 50) -> dict[str, dict]:
    """批量补全候选行情（hot_watch 用）：返回 {symbol: {字段...}}。

    与 fetch_market_caps_batch 同接口但取更全的字段集（含 volume/amount/last_close），
    2 个请求即可覆盖 100 只候选——替代原 rts-xueqiu 逐票 quote.json（60+ 请求/轮，
    实测 21s+，会显著拖长主线 60s 刷新节拍）。

    ⚡ 批次并发（性能）：原先串行 for 循环拉 N 批（实测 offboard 100 票 = 2 批
    串行 ~3.4s，占单轮墙钟 ~45%）。改为 ThreadPoolExecutor 并发拉全部批次——
    输入输出完全不变（结果仍合并成一个 dict，键为 symbol、顺序无关），仅把
    网络等待重叠。请求速率仍由全局 `_throttle`（0.15s 锁内占槽）严格限流，
    session 重建由 `_session_refresh_lock` 保护——并发安全（项目 parallel_fetch
    早已用 6 线程并发调同一 adapter，同款先例）。

    fail-open：单批失败跳过该批（不影响其余批次），全失败返回空 dict 由调用方降级。
    """
    if not symbols:
        return {}
    uniq = list(dict.fromkeys(symbols))
    with _QUOTE_ROUND_LOCK:
        active = _QUOTE_ROUND_ACTIVE
        cached = {sym: _QUOTE_ROUND_CACHE[sym] for sym in uniq if sym in _QUOTE_ROUND_CACHE} if active else {}
    missing = [sym for sym in uniq if sym not in cached]
    if not missing:
        return cached
    batches = [missing[i : i + batch_size] for i in range(0, len(missing), batch_size)]

    def _fetch_batch(batch: list[str]) -> dict[str, dict]:
        url = f"https://stock.xueqiu.com/v5/stock/batch/quote.json?symbol={','.join(batch)}"
        try:
            resp = _request_with_retry(session, url)
            payload = resp.json()
        except EXTERNAL_FAILURES as e:
            logger.warning("hot_watch 批量行情补全失败(批次 %s): %s", ",".join(batch[:3]), e)
            return {}

        data = payload.get("data") if isinstance(payload, dict) else None
        items = (data or {}).get("items") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict):
            # {symbol: {"quote": {...}}} 形态：规整为 items 统一处理
            items = [{"quote": v.get("quote", v)} for v in data.values() if isinstance(v, dict)]
        out: dict[str, dict] = {}
        for item in items or []:
            if not isinstance(item, dict):
                continue
            # 两种响应形态归一：{"quote": {...}} 或直接就是 quote 本体
            raw_q = item.get("quote")
            q: dict = raw_q if isinstance(raw_q, dict) else item
            sym = str(q.get("symbol") or "")
            if not sym:
                continue
            out[sym] = {k: q.get(k) for k in _HOT_QUOTE_FIELDS}
        return out

    result: dict[str, dict] = {}
    # 并发度 = 批次数（上限 8，避免极端入参开过多线程）；限流仍由 _throttle 把关。
    if len(batches) <= 1:
        partials = [_fetch_batch(batches[0])] if batches else []
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(8, len(batches))) as pool:
            partials = list(pool.map(_fetch_batch, batches))
    for part in partials:
        result.update(part)

    if active:
        with _QUOTE_ROUND_LOCK:
            _QUOTE_ROUND_CACHE.update(result)
        merged = {sym: dict(q) for sym, q in cached.items()}
        merged.update({sym: dict(q) for sym, q in result.items()})
        return merged
    if not result:
        logger.warning("hot_watch 批量行情补全返回空（全部批次失败）")
    return result


def fetch_hot_quote_detail(session: requests.Session, symbol: str) -> dict:
    """单票 detail 行情补全：仅补 batch 接口拿不到的 volume_ratio / limit_up / limit_down。

    成本为 1 请求/票，故只对最终展示的前 N 名调用（HOT_DETAIL_TOP）。
    fail-open：失败返回空 dict（调用方按字段缺失处理，不做硬排除）。
    """
    url = f"https://stock.xueqiu.com/v5/stock/quote.json?symbol={symbol}&extend=detail"
    try:
        resp = _request_with_retry(session, url)
        q = _hot_pick_quote(resp.json())
    except EXTERNAL_FAILURES as e:
        logger.warning("hot_watch detail 补全失败 %s: %s", symbol, e)
        return {}
    if not q:
        return {}
    return {
        "volume_ratio": q.get("volume_ratio"),
        "limit_up": q.get("limit_up"),
        "limit_down": q.get("limit_down"),
    }


_INTRADAY_CACHE: dict[str, tuple[float | None, float]] = {}
_MINUTE_DATA_CACHE: dict[str, tuple[list[dict] | None, float]] = {}


def _normalize_minute_item(raw) -> dict:
    """Xueqiu chart/minute.json 返回的是数组，与 kline 共用同一套 column 格式，
    需规整为 dict。

    列序（与 scanner/api.py fetch_kline 一致）:
        [timestamp(ms), volume, open, high, low, close, chg, percent,
         turnoverrate, amount, ...]
    - current(当前价) = close = raw[5]
    - avg_price(均价) = amount / volume = raw[9] / raw[1]（分钟接口无独立均价列）
    - capital(大单资金) 不在分钟 bar 中，故恒为 0（分钟接口无该字段）。
    """
    if isinstance(raw, dict):
        return raw
    try:
        ts = raw[0]
        # 数值强转：分时接口与 kline 同源（雪球 chart/minute.json），同样偶发返回
        # 字符串/None/NaN。保持字符串会让下游 analyze_opening_strength / estimate_live_volume
        # 的算术（-、/、+）抛 TypeError 丢分时信号（与 fetch_kline 的 _num 同族修复，
        # 此前仅在调用方 intraday_fetch.parallel_fetch 兜底为 None，整相静默降级）。
        volume = _num(raw[1])
        current = _num(raw[5])
        amount = _num(raw[9]) if len(raw) > 9 else 0.0
        avg_price = (amount / volume) if (amount and volume) else current
        # 2026-08-17 审查修复：列序 [ts, volume, open, high, low, close, chg, percent, ...]，
        # 数组形态此前裁剪掉 high/low/percent → 盘中分时兜底 minute_bar.build_today_bar_from_minute
        # 读到的 high/low 恒 0 → 构造今日 bar 的日内最高/最低退化为 current，振幅失真。
        # 保留三字段（下游三个评分函数只读 current/volume/avg_price，纯增量无破坏）。
        high = _num(raw[3]) if len(raw) > 3 else 0.0
        low = _num(raw[4]) if len(raw) > 4 else 0.0
        percent = _num(raw[7]) if len(raw) > 7 else 0.0
    except (IndexError, TypeError):
        return {"timestamp": 0, "volume": 0, "avg_price": 0.0, "current": 0.0, "high": 0.0, "low": 0.0, "percent": 0.0}
    return {
        "timestamp": ts,
        "volume": volume,
        "avg_price": avg_price,
        "current": current,
        "high": high,
        "low": low,
        "percent": percent,
    }


def _fetch_minute_data(session: requests.Session, symbol: str) -> list[dict] | None:
    now = time.time()
    with _minute_data_cache_lock:
        if symbol in _MINUTE_DATA_CACHE:
            data, ts = _MINUTE_DATA_CACHE[symbol]
            if now - ts < MINUTE_DATA_CACHE_TTL_SEC:
                return data
    try:
        ts_ms = int(time.time() * 1000)
        url = f"https://stock.xueqiu.com/v5/stock/chart/minute.json?symbol={symbol}&period=1d&_={ts_ms}"
        resp = _request_with_retry(session, url)
        d = resp.json()
        # 同 fetch_market_index：`(x or {})` 防 {"data": null} 的 AttributeError（2026-09-29）
        raw_items = (d.get("data") or {}).get("items", [])
        # 10→2：开盘前 ~9:40 前不足 10 根分时 bar，原硬门会令 opening_strength /
        # intraday / live_volume 在开盘关键窗口整体静默，错失早盘动量触发。
        # 放宽到 >=2 后 intraday(>=2) / live_volume(>=1) 约 9:32 起可用；
        # opening_strength 仍需 >=6（自身 len() 兜底），约 9:36 起生效。
        if raw_items and len(raw_items) >= 2:
            items = [_normalize_minute_item(it) for it in raw_items]
            # 兜底强转：dict 直通形态（_normalize_minute_item 对 dict 保持原样，含
            # 单测恒等契约）的数值字段可能仍是字符串/None/NaN，数组形态已强转。
            # 统一在此收敛，保证 analyze_opening_strength / estimate_live_volume /
            # analyze_intraday 三个消费者不再对字符串做算术抛 TypeError。
            for it in items:
                for key in ("volume", "current", "avg_price"):
                    if isinstance(it, dict) and key in it:
                        it[key] = _num(it[key])
            with _minute_data_cache_lock:
                _cache_put(_MINUTE_DATA_CACHE, symbol, (items, now))
            return items
        with _minute_data_cache_lock:
            _cache_put(_MINUTE_DATA_CACHE, symbol, (None, now))
        return None
    except EXTERNAL_FAILURES as e:
        print(f"  [!] 获取分时数据失败 {symbol}: {e}", file=sys.stderr)
        with _minute_data_cache_lock:
            _cache_put(_MINUTE_DATA_CACHE, symbol, (None, now))
        return None


def analyze_opening_strength(session: requests.Session, symbol: str, items: list[dict] | None = None) -> float | None:
    """开盘强度因子: 分析前5分钟(9:30-9:35)的量价行为.

    items 由调用方（adapter.fetch_minute）传入时直接使用，不重复拉取；
    items=None 走旧路径：内部 _fetch_minute_data 拉取（保留缓存语义）。
    """
    if items is None:
        items = _fetch_minute_data(session, symbol)
    if not items or len(items) < 6:
        return None

    first_5 = items[:5]
    open_px = first_5[0]["current"]
    five_min_px = first_5[-1]["current"]

    opening_chg = (five_min_px - open_px) / open_px * 100 if open_px > 0 else 0
    opening_vol = sum(item.get("volume", 0) for item in first_5)
    avg_vol_per_min = sum(item.get("volume", 0) for item in items) / max(len(items), 1)
    vol_ratio = opening_vol / (avg_vol_per_min * 5) if avg_vol_per_min > 0 else 1.0

    score = 0.0
    if opening_chg > 2:
        score += 4.0
    elif opening_chg > 1:
        score += 3.0
    elif opening_chg > 0.5:
        score += 2.0
    elif opening_chg < -2:
        score -= 4.0
    elif opening_chg < -1:
        score -= 3.0
    elif opening_chg < -0.5:
        score -= 2.0

    if vol_ratio > 2.0:
        score += 2.0
    elif vol_ratio > 1.5:
        score += 1.0
    elif vol_ratio < 0.5:
        score -= 1.0

    return max(-5.0, min(5.0, score))


def estimate_live_volume(session: requests.Session, symbol: str, items: list[dict] | None = None) -> float | None:
    """实时量比投影：items 由调用方传入时直接使用，否则内部拉取。"""
    if items is None:
        items = _fetch_minute_data(session, symbol)
    if not items:
        return None
    total_vol = sum(item.get("volume", 0) for item in items)
    minutes_elapsed = len(items)
    trading_minutes_total = 240
    return total_vol * trading_minutes_total / max(minutes_elapsed, 1)


def analyze_intraday(session: requests.Session, symbol: str, items: list[dict] | None = None) -> float | None:
    """分时强度评分（三段早/中/晚加权）。

    items 由调用方（adapter.fetch_minute）传入时直接使用且不读写 _INTRADAY_CACHE
    （分时源数据已由 adapter 层缓存）；items=None 走旧路径：内部拉取 + 评分缓存。
    """
    now = time.time()
    use_cache = items is None
    if use_cache:
        with _intraday_cache_lock:
            if symbol in _INTRADAY_CACHE:
                val, ts = _INTRADAY_CACHE[symbol]
                if val is not None and now - ts < INTRADAY_CACHE_TTL_SEC:
                    return val
                if val is None and now - ts < INTRADAY_CACHE_FAIL_TTL_SEC:
                    return None

    if items is None:
        items = _fetch_minute_data(session, symbol)
    if not items or len(items) < 2:
        if use_cache:
            with _intraday_cache_lock:
                _cache_put(_INTRADAY_CACHE, symbol, (None, now))
        return None

    try:

        def _score_period(period_items: list[dict], period_weight: float) -> float:
            if len(period_items) < 2:
                return 0.0
            pxs = [p["current"] for p in period_items]
            p_high = max(pxs)
            p_low = min(pxs)
            p_first = pxs[0]
            p_last = pxs[-1]
            p_score = 0.0

            if p_high > p_low and p_high > p_first * 1.005:
                fade = (p_high - p_last) / p_high * 100
                if fade > 3:
                    p_score -= 5.0
                elif fade > 1.5:
                    p_score -= 3.0
                elif fade > 0.5:
                    p_score -= 1.0

            position = (p_last - p_low) / (p_high - p_low) if p_high > p_low else 0.5
            if position > 0.7:
                p_score += 2.5
            elif position < 0.3:
                p_score -= 2.5

            n = len(period_items)
            segs = min(5, n)
            seg_sz = n // segs
            if seg_sz > 0:
                seg_chgs = []
                for i in range(segs):
                    idx = min(i * seg_sz, n - 1)
                    nxt = min((i + 1) * seg_sz, n - 1)
                    if idx != nxt:
                        base = period_items[idx]["current"]
                        if base > 0:
                            # 分母守卫：current=0 的脏分时 bar（强转失败归 0）不得拖垮
                            # 整票分时评分（此前 ZeroDivisionError → 整段信号降级 None）
                            seg_chgs.append((period_items[nxt]["current"] - base) / base * 100)
                attacks = sum(1 for c in seg_chgs if c > 0.15)
                declines = sum(1 for c in seg_chgs if c < -0.15)
                net = attacks - declines
                if net >= 2:
                    p_score += 2.0
                elif net <= -2:
                    p_score -= 2.0

            return p_score * period_weight

        total_items = len(items)
        early_end = min(total_items, 60)
        mid_end = min(total_items, 180)

        early_items = items[:early_end]
        mid_items = items[early_end:mid_end]
        late_items = items[mid_end:]

        early_score = _score_period(early_items, 0.4)
        mid_score = _score_period(mid_items, 0.3)
        late_score = _score_period(late_items, 0.3)

        score = early_score + mid_score + late_score

        # 大单资金(capital) 不在分钟 bar 中（分钟接口无该字段），该 ±2 加分恒为 0，
        # 属预期收敛，不伪造数据。如需大单维度应改用 capital_flow 独立接口。

        score = max(-10.0, min(10.0, score))
        if use_cache:
            with _intraday_cache_lock:
                _cache_put(_INTRADAY_CACHE, symbol, (score, now))
        return score
    except EXTERNAL_FAILURES as e:
        print(f"  [!] 分析分时强度失败 {symbol}: {e}", file=sys.stderr)
        if use_cache:
            with _intraday_cache_lock:
                _cache_put(_INTRADAY_CACHE, symbol, (None, now))
        return None


def analyze_minute_trend(session: requests.Session, symbol: str, items: list[dict] | None = None) -> dict | None:
    """分时趋势摘要（盘中操作纪律 rule 3/5/7 的数据源，2026-08-31）。

    从已拉取的分时 bar（items 由调用方传 入，不重复拉取）计算：
      - steady_rise_ratio: 近 TACTICS_STEADY_RISE_MINS 个采样中价格爬升占比（0~1）
      - day_high_pct: 当日分时最高涨幅（%，item.percent 字段，vs 昨收）
      - am_high_pct: 早盘（11:30 前）最高涨幅（%）
      - vol_trend: 近段均量 / 全期均量（>1 放量，<1 缩量）
    items 为空 / 采样不足 / 全脏数据 → 返回 None（调用方 fail-open 跳过对应纪律）。
    """
    if items is None:
        items = _fetch_minute_data(session, symbol)
    if not items or len(items) < 2:
        return None
    try:
        percents = [p for p in (_num(it.get("percent")) for it in items) if p != 0.0]
        currents = [c for c in (_num(it.get("current")) for it in items) if c > 0]
        if not percents or not currents:
            return None

        # 早/午分段：按 timestamp 转北京时间判 11:30 前后（无 timestamp 的 bar 归早盘）
        am_high = 0.0
        day_high = max(percents)
        for it in items:
            pct = _num(it.get("percent"))
            ts = it.get("timestamp")
            is_am = True
            if ts:
                try:
                    is_am = datetime.fromtimestamp(ts / 1000, tz=BEIJING_TZ).time() <= _dt_time(11, 30)
                except (OSError, OverflowError, ValueError):
                    is_am = True
            if is_am and pct > am_high:
                am_high = pct

        # 稳步走高：近 N 个采样爬升占比
        window = items[-TACTICS_STEADY_RISE_MINS:]
        prices = [_num(it.get("current")) for it in window]
        rises = sum(1 for i in range(1, len(prices)) if prices[i] > prices[i - 1] > 0)
        steady_ratio = rises / max(len(prices) - 1, 1)

        # 量能趋势：近段均量 / 全期均量
        vols = [_num(it.get("volume")) for it in items]
        recent_n = min(TACTICS_MINUTE_VOL_RECENT_BARS, len(vols))
        recent_avg = sum(vols[-recent_n:]) / max(recent_n, 1)
        overall_avg = sum(vols) / max(len(vols), 1)
        vol_trend = recent_avg / overall_avg if overall_avg > 0 else 1.0

        return {
            "steady_rise_ratio": round(steady_ratio, 3),
            "day_high_pct": round(day_high, 2),
            "am_high_pct": round(am_high, 2),
            "vol_trend": round(vol_trend, 3),
        }
    except EXTERNAL_FAILURES:
        return None
