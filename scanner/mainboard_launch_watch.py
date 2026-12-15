"""主板连扳「启动点」观察区（2026-12-04 首版；2026-12 实证重构）。

解决的问题：主板强票在真正连扳前有一段可识别结构。初版规则按**常山北明
一只票**总结（强启动日 → 高位分歧 → 假破位不破强日收盘 → 当日反包站回），
全市场实证只覆盖 4.8% 的连板启动点、命中区晋级率≈基准（见
docs/research/mbl-launch-startup-2026-12.md）。本版改为两层：

  Layer 1 形态识别：7 类互斥标签（间隔式 / 涨停后回调 / 深度调整 /
           均线下方 / 假破位反包 / 高位回调 / 平淡突破）。**纯展示，不过滤**。
  Layer 2 启动判据：两条实证稳健的结构，任一成立即命中
           ① 洗盘后企稳：T-2 涨幅 ≤ -7% 且 T-1 跌幅 > -8%（唯一显著特征 p=0.0001）
           ② 常山北明式反包（初版规则，保留为假破位反包类的子形态）

数据源（2026-12-14 换代，见 `scanner/mbl_universe.py`）：
  · 样本：**主板涨停池**（近 `MBL_UNIVERSE_DAYS` 日首板票，后台预热）为主；
    池未就绪时退回飙升榜主板票，块头标出来源域；
  · 当日快照：`market_extra_cache.fund_flow`（既有 f62 单源，零新增请求）；
  · 日线：本地 `daily_kline` 优先（离线 `scripts/mbl_backfill_pool.py` 用 THS 补），
    缺才走 `adapter.fetch_kline` 且**单轮限额** `MBL_NET_KLINE_MAX`；
    只用 `date < today` 的历史 bar ⇒ 无前视、不随盘中重复取数。

本模块只维护进程内状态，和 `crosssection` 同款：
  `observe()` 写入，`format_terminal_block()` / `snapshot_payload()` 读取。

存档（m033，2026-12-12）：
  · `observe()` 把当轮命中写进 `mainboard_launch_hit`（首写冻结 + `last_*` 覆盖），
    供 AI 分析（`--source mbl` = **今日累计**）与离线回看；`RTS_MB_PERSIST=0` 关闭。
  · 边界不变：只服务观察，不写 recommendations / 不进飞书 / 不参与排序过门。

展示口径（改前必读）：
  · 状态存**全量**命中，`MBL_TOP_N` 只在出口截断 —— 否则块头的「命中 N 只」
    与形态分布会被展示上限污染（命中 6 只打「命中 5 只」）；
  · 数据缺口与「没命中」分开报：K 线取不到（`missing`）、无当日资金流
    （`flow_missing`，判据②对它们不可能命中）都写进块头；
  · K 线首轮**并发取**（`MBL_KLINE_WORKERS`），同一只票当日内只取一次。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping

from scanner import mbl_universe, mbl_wash_pool
from scanner.config import (
    MBL_CURRENT_MIN_MAIN_NET,
    MBL_CURRENT_MIN_PCT,
    MBL_ENABLED,
    MBL_FORM_HIGH_DIST,
    MBL_FORM_MA20,
    MBL_FORM_PIERCE_RATIO,
    MBL_FORM_PULLBACK_DIST,
    MBL_FORM_ZT_COUNT,
    MBL_FORM_ZT_LOOKBACK,
    MBL_FORM_ZT_PCT,
    MBL_HOLD_RATIO,
    MBL_KEEP_DAYS,
    MBL_KLINE_DAYS,
    MBL_KLINE_WORKERS,
    MBL_LOCAL_KLINE_FIRST,
    MBL_NET_KLINE_MAX,
    MBL_PERSIST,
    MBL_POOL_CHECK_MAX,
    MBL_SHAKEOUT_MAX_PCT,
    MBL_STAGE_PENDING,
    MBL_STAGE_STARTED,
    MBL_STARTED_MIN_PCT,
    MBL_STRONG_MIN_PCT,
    MBL_TOP_N,
    MBL_UNIVERSE_DAYS,
    MBL_WASH_FORMS,
    MBL_WASH_LOOKBACK,
    MBL_WASH_POOL,
    MBL_WASH_POOL_MAX,
    MBL_WASH_T1_MIN_PCT,
    MBL_WASH_T2_MAX_PCT,
    now_beijing,
)
from scanner.db.queries import get_cached_klines, get_market_extra_snapshot
from scanner.market_extra import register_fund_flow_codes
from scanner.trading_session import is_trading_time
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

_MAINBOARD_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")

#: 启动判定最少需要的 bar 数（T-2/T-1 + 强日回溯 + 当日快照）。
_MIN_BARS = 4

_state: dict[str, Any] = {
    "date": "",
    "time": "",
    "rows": [],  # 命中行（**全量**，展示截断在出口做）
    "forms": [],  # 未命中的形态标签（纯展示/分布）
    "candidates": 0,  # 本轮候选票数（池内待核 / 榜内主板）
    "checked": 0,  # 实际参与判定的只数（有足够 K 线）
    "missing": 0,  # 因 K 线取不到/不足而未参与判定的只数
    "flow_missing": 0,  # 无当日资金流快照的只数（判据②对它们不可能命中）
    "source": "",  # 本轮样本来源域（涨停池 / 飙升榜兑底）—— 不标注就会被误读
}

_kline_cache: dict[str, list[dict[str, Any]]] = {}


def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    return None


def _bar_get(bar: Any, key: str) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(key)
    return getattr(bar, key, None)


def _is_mainboard(symbol: str, name: str = "") -> bool:
    """主板 A 股 + 非 ST/退市整理。

    ⚠ 必须**恰好 6 位纯数字**：飙升榜（type=10 热度榜）里混有港股（`00100`/`03993`）
    与 ETF（`159509`/`513100`）。港股 5 位码 `00100` 会被「取后 6 位 + 前缀」误判成
    「001 深主板」⇒ 白取一次 K 线，还把它计进 `checked` 与形态分布（实测
    2026-12-11 榜上就有）。ETF 已被前缀挡住，港股只能靠位数挡。
    """
    code = symbol[-6:]
    if len(code) != 6 or not code.isdigit():
        return False
    if not code.startswith(_MAINBOARD_PREFIXES):
        return False
    up = name.upper()
    return "ST" not in up and "退" not in name


def _normalize_bars(raw: list[Any], today: str) -> list[dict[str, Any]]:
    """上游 bar → 本模块字段（**只保留 `date < today`** 的历史 bar ⇒ 无前视）。"""
    bars: list[dict[str, Any]] = [
        {
            "date": str(_bar_get(b, "date") or ""),
            "open": _num(_bar_get(b, "open")),
            "high": _num(_bar_get(b, "high")),
            "low": _num(_bar_get(b, "low")),
            "close": _num(_bar_get(b, "close")),
            "percent": _num(_bar_get(b, "percent")),
            "volume": _num(_bar_get(b, "volume")),
        }
        for b in raw
        if str(_bar_get(b, "date") or "") < today
    ]
    bars.sort(key=lambda b: b["date"])
    return bars


def _fetch_bars(adapter: Any, symbol: str) -> list[Any] | None:
    """取单票原始 bar（并发工作单元）；失败返回 None（**不写缓存**，下轮重试）。"""
    try:
        return adapter.fetch_kline(symbol, MBL_KLINE_DAYS + 4) or []
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点 K 线跳过 %s: %s: %s", symbol, type(e).__name__, e)
        return None


def _load_bars(conn: Any, adapter: Any, symbols: list[str], today: str) -> dict[str, list[dict[str, Any]]]:
    """批量取日线：缓存 → 本地 `daily_kline` → 联网补（限额）→ `{symbol: bars}`。

    取不到的票由调用方统一计入 `missing`（**只在这一处计数**：两边各数一次会把
    「1 只缺 K 线」报成 2 只）。

    三级来源（2026-12-14 池化后必需）：
      ① 进程内当日缓存（同一只票当日只处理一次）；
      ② 本地 `daily_kline` 一次 SQL 批量读（离线 `scripts/mbl_backfill_pool.py` 补完
         就零网络）—— 池化后单轮要核 100+ 只票，逐只联网会把 60s 节拍打穿；
      ③ 联网（`adapter.fetch_kline`）**并发但限额** `MBL_NET_KLINE_MAX`：超出的直接
         跳过并计入 `missing`，留待离线补。
    """
    out: dict[str, list[dict[str, Any]]] = {}
    uniq = list(dict.fromkeys(symbols))
    for sym in uniq:
        cached = _kline_cache.get(sym)
        if cached is not None:
            out[sym] = cached

    rest = [s for s in uniq if s not in out]
    if not rest:
        return out

    if MBL_LOCAL_KLINE_FIRST:
        local = get_cached_klines(conn, rest)
        pending: list[str] = []
        for sym in rest:
            bars = _normalize_bars(list(local.get(sym) or []), today)
            if len(bars) >= _MIN_BARS:
                _kline_cache[sym] = bars
                out[sym] = bars
            else:
                pending.append(sym)
    else:
        pending = rest

    if pending and MBL_NET_KLINE_MAX <= 0:
        return out
    pending = pending[:MBL_NET_KLINE_MAX] if MBL_NET_KLINE_MAX > 0 else []
    if not pending:
        return out
    if len(pending) == 1:
        raws = [_fetch_bars(adapter, pending[0])]
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(MBL_KLINE_WORKERS, len(pending))) as pool:
            raws = list(pool.map(lambda s: _fetch_bars(adapter, s), pending))
    for sym, raw in zip(pending, raws, strict=True):
        if raw is None:
            continue
        bars = _normalize_bars(raw, today)
        _kline_cache[sym] = bars
        out[sym] = bars
    return out


def _bar_pct(bar: Mapping[str, Any]) -> float | None:
    return _num(bar.get("percent"))


#: 形态字母 → 展示标签（单源；字母与实证报告 §三 一致）。
MBL_FORM_LABELS: dict[str, str] = {
    "A": "A 间隔式",
    "B": "B 涨停后回调",
    "C": "C 深度调整",
    "D": "D 均线下方",
    "E": "E 假破位反包",
    "F": "F 高位回调",
    "G": "G 平淡突破",
}


def classify_form(hist: list[dict[str, Any]]) -> tuple[str, str]:
    """启动前形态分类（互斥标签）。**纯展示，不过滤。**

    返回 (形态字母, 简短说明)。字母与实证报告 docs/research/mbl-launch-startup-2026-12.md
    §三 一致：A 间隔式 / B 涨停后回调 / C 深度调整 / D 均线下方 /
    E 假破位反包 / F 高位回调 / G 平淡突破。
    展示时用 `form_label(letter)` 拼完整标签。
    """
    if len(hist) < 3:
        return "?", "数据不足"
    b1, b2 = hist[-1], hist[-2]

    zt_n = sum(1 for b in hist[-MBL_FORM_ZT_LOOKBACK:] if (_bar_pct(b) or 0) >= MBL_FORM_ZT_PCT)
    if zt_n >= MBL_FORM_ZT_COUNT:
        return "A", f"近{MBL_FORM_ZT_LOOKBACK}日{zt_n}次涨停"

    if zt_n == 1:
        p1 = _bar_pct(b1) or 0.0
        if p1 <= -4:
            return "B", "涨停后深回调"
        return "B", "涨停后整理"

    closes = [float(b["close"]) for b in hist[-10:] if b.get("close")]
    c1 = b1.get("close")
    hi10 = max(closes) if closes else None
    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_HIGH_DIST:
            return "C", f"距10日高{dist:.0f}%"

    ma20_closes = [float(b["close"]) for b in hist[-20:] if b.get("close")]
    if len(ma20_closes) >= 20 and c1:
        ma20 = sum(ma20_closes) / len(ma20_closes)
        if ma20 and (c1 / ma20 - 1) * 100 <= MBL_FORM_MA20:
            return "D", f"低于MA20 {(c1 / ma20 - 1) * 100:.0f}%"

    # 假破位：低点破前一日收盘但收盘拉回（实证占比最高的形态）
    c2 = b2.get("close")
    low1, close1 = b1.get("low"), b1.get("close")
    if c2 and low1 is not None and close1 is not None and low1 < c2 and close1 >= c2 * MBL_FORM_PIERCE_RATIO:
        return "E", f"低点破{c2:.2f}后收回"

    if hi10 and c1:
        dist = (c1 / hi10 - 1) * 100
        if dist <= MBL_FORM_PULLBACK_DIST:
            return "F", f"距10日高{dist:.0f}%"

    return "G", "无明显形态"


def form_label(letter: str) -> str:
    """形态字母 → 展示标签（缺字母回退原样）。"""
    return MBL_FORM_LABELS.get(letter, letter or "?")


def detect_wash(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """洗盘后企稳判据（实证唯一显著特征）。

    T-2 涨幅 ≤ MBL_WASH_T2_MAX_PCT（先杀后拉）且 T-1 跌幅 > MBL_WASH_T1_MIN_PCT
    （排除连续杀跌：大跌日普跌会被误判成个股洗盘）。

    只看历史 bar ⇒ 无前视。
    """
    hist = bars[-MBL_WASH_LOOKBACK:]
    if len(hist) < 2:
        return None
    t1_pct = _bar_pct(hist[-1])
    t2_pct = _bar_pct(hist[-2])
    if t1_pct is None or t2_pct is None:
        return None
    if t2_pct > MBL_WASH_T2_MAX_PCT:
        return None
    if t1_pct <= MBL_WASH_T1_MIN_PCT:
        return None
    return {
        "wash_date": hist[-2]["date"],
        "wash_pct": t2_pct,
        "settle_date": hist[-1]["date"],
        "settle_pct": t1_pct,
    }


def detect_start(bars: list[dict[str, Any]], quote: Mapping[str, Any], form: str = "") -> dict[str, Any] | None:
    """启动点判定；只用历史日线 + 当日盘中快照，不读未来数据。

    `form` = 形态字母（classify_form 的返回值）。判据①（洗盘后企稳）**仅适用于**
    MBL_WASH_FORMS 指定的形态（实证：B/C 命中晋级率 47.8%/41.5%，而 E 类 0%、
    A 类仅 30.2%）⇒ 形态不对时只走判据②（反包启动）。
    form 缺省（空）时不做形态过滤，仅当调用方已自行判定。

    返回 None 表示不命中（形态标签仍会由调用方单独取）。
    """
    hist = bars[-MBL_KLINE_DAYS:]
    if len(hist) < 4:
        return None
    # 已经在连扳中（昨收仍是涨停）不算启动点。
    last_pct = hist[-1]["percent"]
    if last_pct is not None and last_pct >= MBL_STRONG_MIN_PCT:
        return None

    wash = None
    if not form or form in MBL_WASH_FORMS:
        wash = detect_wash(hist)  # 与 rebound 同一个决策窗口（不看 `hist` 以外的 bar）
    rebound = detect_rebound(hist, quote)

    if wash is None and rebound is None:
        return None

    out: dict[str, Any] = {"kind": "wash" if wash is not None else "rebound"}
    if wash is not None:
        out.update(
            {
                "wash_date": wash["wash_date"],
                "wash_pct": wash["wash_pct"],
                "settle_date": wash["settle_date"],
                "settle_pct": wash["settle_pct"],
            }
        )
    if rebound is not None:
        out.update(
            {
                "strong_date": rebound["strong_date"],
                "strong_close": rebound["strong_close"],
                "shake_date": rebound["shake_date"],
                "shake_close": rebound["shake_close"],
            }
        )
    return out


def detect_rebound(hist: list[dict[str, Any]], quote: Mapping[str, Any]) -> dict[str, Any] | None:
    """常山北明式反包启动判定（初版规则，保留为「假破位反包」类的子形态）。

    强启动日 → 高位分歧换手 → 假破位不破强日收盘 → 当日反包站回。
    只用历史日线 + 当日盘中快照，不读未来数据。
    """
    if len(hist) < 4:
        return None
    # 已经在连扳中（昨收仍是涨停）不算启动点。
    last_pct = hist[-1]["percent"]
    if last_pct is not None and last_pct >= MBL_STRONG_MIN_PCT:
        return None

    strong = None
    for i in range(len(hist) - 3, -1, -1):
        pct = hist[i]["percent"]
        close = hist[i]["close"]
        if pct is not None and close and pct >= MBL_STRONG_MIN_PCT:
            strong = hist[i]
            break
    if not strong or not strong["close"]:
        return None
    s_close = strong["close"]

    shake = None
    for b in hist[hist.index(strong) + 1 :]:
        pct, low, close = b["percent"], b["low"], b["close"]
        if (
            pct is not None
            and pct <= MBL_SHAKEOUT_MAX_PCT
            and low is not None
            and close is not None
            and low <= s_close * 1.03
            and close >= s_close * MBL_HOLD_RATIO
        ):
            shake = b
            break
    if shake is None:
        return None

    cur_pct = _num(quote.get("percent"))
    cur_price = _num(quote.get("price") or quote.get("current"))
    main_net = _num(quote.get("main_net"))
    if (
        cur_pct is None
        or cur_pct < MBL_CURRENT_MIN_PCT
        or cur_price is None
        or cur_price <= s_close
        or main_net is None
        or main_net <= MBL_CURRENT_MIN_MAIN_NET
    ):
        return None

    return {
        "strong_date": strong["date"],
        "strong_close": s_close,
        "shake_date": shake["date"],
        "shake_close": shake["close"],
    }


def _fmt_money_bare(v: float | None) -> str:
    """金额（元）→ `+1.02亿` / `-753万` / `—`（**不带前缀**，供 AI 素材的列值）。

    单位换算是**唯一实现**：终端画像（`_fmt_money`）与 AI 行（`--source mbl`）都从这里来，
    否则两处各写一份「万/亿」会给出不同量级（本项目最忌讳的那种静默漂移）。
    """
    if v is None:
        return "—"
    sign = "+" if v > 0 else "-"
    mag = abs(v)
    return f"{sign}{mag / 1e8:.2f}亿" if mag >= 1e8 else f"{sign}{mag / 1e4:.0f}万"


def _fmt_money(v: float | None) -> str:
    """终端画像用：`主力+1.02亿` / `资金—`（列名已说「主力」，素材侧改用 `_fmt_money_bare`）。"""
    if v is None:
        return "资金—"
    return f"主力{_fmt_money_bare(v)}"


def _row_from(
    board: Mapping[str, Any], quote: Mapping[str, Any], evidence: Mapping[str, Any], form: str, form_note: str
) -> dict[str, Any]:
    symbol = str(board.get("symbol") or "")
    name = str(board.get("name") or quote.get("name") or symbol)
    price = _num(quote.get("price") or quote.get("current"))
    pct = _num(quote.get("percent"))
    main_net = _num(quote.get("main_net"))

    # 阶段：今日已拉升 ⇒ 「已启动」（确认）；否则 ⇒ 「待启动」（进场时机）。
    # ⚠ 判据①（洗盘后企稳）不看当日涨幅 ⇒ 今日拉升前就能命中，属「待启动」；
    #   判据②（反包启动）本身就要求当日大涨 ⇒ 必属「已启动」。
    started = pct is not None and pct >= MBL_STARTED_MIN_PCT
    stage = MBL_STAGE_STARTED if started else MBL_STAGE_PENDING

    if evidence.get("kind") == "wash":
        profile = (
            f"洗盘后企稳·{evidence['wash_date']} {evidence['wash_pct']:+.2f}% → "
            f"{evidence['settle_date']} {evidence['settle_pct']:+.2f}%企稳·"
            f"{_fmt_money(main_net)}"
        )
        section = "洗盘后企稳"
    else:
        profile = (
            f"反包启动·强日{evidence['strong_date']} {evidence['strong_close']:.2f}·"
            f"回踩{evidence['shake_date']} {evidence['shake_close']:.2f}·{_fmt_money(main_net)}"
        )
        section = "反包启动"

    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "percent": pct,
        "persist": 0,
        "profile": profile,
        "section": section,
        "stage": stage,
        "form": form_label(form),
        "form_letter": form,
        "form_note": form_note,
        "main_net": main_net,
        "rank_change": _num(board.get("rank_change")) or 0.0,
    }


def _persist_hits(conn: Any, date: str, rows: list[dict[str, Any]], stamp: str) -> None:
    """当轮命中行 → `mainboard_launch_hit`（观察存档，m033）。失败由调用方 fail-open。

    ⚠ **首写冻结 + last_* 覆盖**（与 B 段 `offboard_launch_log` 同纪律）：
    冻结列只在 INSERT 时写（`ON CONFLICT DO UPDATE` 只更新 last_*）—— 它记录的是
    「当初以什么身份被推出」，不是当前值；拿冻结列当实时价会得出过期的判断。
    """
    stamp_full = f"{date} {stamp}"
    conn.executemany(
        "INSERT INTO mainboard_launch_hit("
        "date, symbol, name, round_time, first_stage, first_percent, price,"
        " form, form_note, profile, main_net,"
        " last_stage, last_percent, last_price, last_main_net, last_seen, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(date, symbol) DO UPDATE SET"
        "  last_stage=excluded.last_stage, last_percent=excluded.last_percent,"
        "  last_price=excluded.last_price, last_main_net=excluded.last_main_net,"
        "  last_seen=excluded.last_seen, updated_at=excluded.updated_at",
        [
            (
                date,
                str(r.get("symbol") or ""),
                str(r.get("name") or ""),
                stamp,
                str(r.get("stage") or ""),
                _num(r.get("percent")),
                _num(r.get("price")),
                str(r.get("form_letter") or ""),
                str(r.get("form_note") or ""),
                str(r.get("profile") or ""),
                _num(r.get("main_net")),
                str(r.get("stage") or ""),
                _num(r.get("percent")),
                _num(r.get("price")),
                _num(r.get("main_net")),
                stamp_full,
                stamp_full,
            )
            for r in rows
            if r.get("symbol")
        ],
    )
    # 按天淘汰：ISO 日期字典序 = 时间序（与 crosssection_store 同款语义）
    conn.execute(
        "DELETE FROM mainboard_launch_hit WHERE date NOT IN ("
        "SELECT DISTINCT date FROM mainboard_launch_hit ORDER BY date DESC LIMIT ?)",
        (MBL_KEEP_DAYS,),
    )
    conn.commit()


def load_hits(conn: Any, date: str) -> list[dict[str, Any]] | None:
    """当日**累计**进入过启动点的票（AI / 离线读侧，只读）。

    返回 `None` = **读不了**（表未建 / 库异常），`[]` = 读了、当天没有记录 ——
    两者必须分开：前者是「这层没在工作」（该报错），后者是「今天没有启动点」（正常结果）。
    把前者当 `[]` 会把「没装上表」读成「今天没异动」，正是本项目反复踩的那类坑。

    行内的形态名已用 `MBL_FORM_LABELS` 还原（单源，不另拼一份）。
    """
    try:
        rows = conn.execute(
            "SELECT symbol, name, round_time, first_stage, first_percent, price, form,"
            " form_note, profile, main_net, last_stage, last_percent, last_price,"
            " last_main_net, last_seen"
            " FROM mainboard_launch_hit WHERE date=? ORDER BY round_time, symbol",
            (date,),
        ).fetchall()
    except EXTERNAL_FAILURES as e:
        logger.warning("主板启动点存档不可读（m033 未应用？）: %s: %s", type(e).__name__, e)
        return None
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "symbol": r[0],
                "name": r[1] or r[0],
                "round_time": r[2] or "",
                "first_stage": r[3] or "",
                "first_percent": r[4],
                "price": r[5],
                "form": form_label(str(r[6] or "")),
                "form_note": r[7] or "",
                "profile": r[8] or "",
                "main_net": r[9],
                "last_stage": r[10] or "",
                "last_percent": r[11],
                "last_price": r[12],
                "last_main_net": r[13],
                "last_seen": r[14] or "",
            }
        )
    return out


def _pool_candidates(
    pool: Mapping[str, Mapping[str, Any]], quotes: Mapping[str, Mapping[str, Any]], today: str
) -> list[dict[str, Any]]:
    """涨停池 → 候选行（与飙升榜 board_items 同形状），并按「涨停日新→旧 + 封单额降序」
    截断到 `MBL_POOL_CHECK_MAX`。

    为什么同形状：下游 `classify_form` / `detect_start` / `_row_from` 只认 `symbol`/`name`/
    `current`/`percent`/`rank_change`，换源不该改动判据代码。
    名字与实时价取自当日资金流快照（市场单源 `fund_flow`，零新增请求）；快照缺失时用代码兜底。
    """
    rows: list[dict[str, Any]] = []
    for sym, info in pool.items():
        q = quotes.get(sym) or {}
        zt_date = str(info.get("zt_date") or "")
        try:
            days_ago = (datetime.fromisoformat(today).date() - datetime.fromisoformat(zt_date).date()).days
        except ValueError:
            days_ago = 999
        rows.append(
            {
                "symbol": sym,
                "name": str(q.get("name") or sym),
                "current": q.get("price"),
                "percent": q.get("percent"),
                "zt_date": zt_date,
                "days_ago": days_ago,
                "fengban_amt": _num(info.get("fengban_amt")) or 0.0,
                "industry": str(info.get("industry") or ""),
            }
        )
    rows.sort(key=lambda r: (r["days_ago"], -(r["fengban_amt"] or 0.0), r["symbol"]))
    return rows[:MBL_POOL_CHECK_MAX]


def _wash_candidates(
    wash: Mapping[str, Mapping[str, Any]], quotes: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """洗盘池 → 候选行（与 `_pool_candidates` 同形状）。

    实时价/名取当日资金流快照（缺失时用代码兜底）：判据①只看历史 bar，
    无快照的票仍能命中「待启动」，缺资金流只影响判据②（与涨停池同纪律）。
    """
    rows: list[dict[str, Any]] = []
    for sym, info in wash.items():
        q = quotes.get(sym) or {}
        rows.append(
            {
                "symbol": sym,
                "name": str(q.get("name") or sym),
                "current": q.get("price"),
                "percent": q.get("percent"),
                "wash_date": str(info.get("wash_date") or ""),
                "rank_change": 0.0,
            }
        )
    rows.sort(key=lambda r: (str(r.get("wash_date") or ""),), reverse=True)
    return rows[:MBL_WASH_POOL_MAX]


def observe(conn: Any, adapter: Any, board_items: list[dict] | None = None) -> None:
    """筛启动点。候选来源（2026-12-15 换代）：

      ① **主板涨停池**（主）近 `MBL_UNIVERSE_DAYS` 日首板票 —— 后台预热，就绪即用；
      ① **洗盘池**（首选，2026-12-15）本地 `daily_kline` 筛 T-2/T-1 洗盘企稳票 ——
         判据①命中日当日涨幅中位 -1%、0% 涨停，票在拉升前从未涨停、进不了涨停池；
      ② **涨停池**（兜底）近 `MBL_UNIVERSE_DAYS` 日首板票，洗盘池未就绪时用；
      ③ **飙升榜主板票**（末兜底）前两者都不可用时退回原口径。
    三档来源都在块头标出，避免「没取到」被读成「没有启动点」。

    形态标签对**所有**检查过的票都算（纯展示不过滤）；只有启动判据命中的才进 rows。
    命中行**全量入状态**（`MBL_TOP_N` 只在渲染时截断）——否则命中 6 只时块头会写
    「命中 5 只」、形态分布也少算，统计口径被展示上限污染。
    """
    if not MBL_ENABLED or not is_trading_time():
        return
    now: datetime = now_beijing()
    today = now.date().isoformat()
    if _state["date"] != today:
        _state.update(
            {
                "date": today,
                "time": "",
                "rows": [],
                "forms": [],
                "candidates": 0,
                "checked": 0,
                "missing": 0,
                "flow_missing": 0,
                "source": "",
            }
        )
        _kline_cache.clear()

    quotes = get_market_extra_snapshot(conn, "fund_flow", today)
    wash = mbl_wash_pool.wash_pool(conn) if MBL_WASH_POOL else None
    if wash is not None:
        candidates = _wash_candidates(wash, quotes)
        source = "洗盘池·T-2洗盘企稳"
        pool_total = len(wash)
        # 洗盘票多不在飙升榜上 ⇒ 不会被主循环注册进资金流取数域，快照缺实时价/主力。
        # 注册本轮候选，让紧随其后的 collect_market_extra（scan_with_raw 内）拉取；
        # 幂等且按日清零，开销极小。fail-open：注册失败不影响观察层展示。
        try:
            register_fund_flow_codes(c["symbol"] for c in candidates)
        except EXTERNAL_FAILURES as e:
            logger.warning("洗盘池资金流码注册失败: %s: %s", type(e).__name__, e)
    else:
        mbl_universe.request_warmup()
        pool = mbl_universe.universe()
        board_candidates = [
            b for b in (board_items or []) if _is_mainboard(str(b.get("symbol") or ""), str(b.get("name") or ""))
        ]
        if pool:
            candidates = _pool_candidates(pool, quotes, today)
            source = f"涨停池·近{MBL_UNIVERSE_DAYS}日首板"
            pool_total = len(pool)
        else:
            candidates = board_candidates
            source = "飙升榜（池未就绪·兜底）"
            pool_total = len(board_candidates)

    if not candidates:
        # 本轮没有可用样本：清空命中并归零计数（否则会沿用上一轮的 checked，
        # 让「本轮没取到样本」在终端长得像「检查了 N 只」）。
        _state.update(
            {
                "rows": [],
                "forms": [],
                "candidates": 0,
                "checked": 0,
                "missing": 0,
                "flow_missing": 0,
                "source": source,
                "pool_total": pool_total,
                "time": now.strftime("%H:%M:%S"),
            }
        )
        return

    bars_map = _load_bars(conn, adapter, [str(b.get("symbol") or "") for b in candidates], today)
    rows: list[dict[str, Any]] = []
    forms: list[dict[str, Any]] = []
    checked = 0
    missing = 0
    flow_missing = 0
    for b in candidates:
        symbol = str(b.get("symbol") or "")
        quote = dict(quotes.get(symbol) or {})
        quote.setdefault("name", b.get("name"))
        quote.setdefault("current", b.get("current"))
        if quote.get("percent") is None:
            quote["percent"] = b.get("percent")
        if quote.get("main_net") is None:
            # 没当日资金流 ⇒ 判据②（反包启动）对这只票**不可能命中**。
            # 必须计数：否则「快照缺了」在终端长得像「没有启动点」。
            flow_missing += 1
        bars = bars_map.get(symbol)
        if not bars or len(bars) < _MIN_BARS:
            # 取不到/不足：既不算「检查过」，也不能静默吞（otherwise 计数会虚高）
            missing += 1
            continue
        checked += 1
        hist = bars[-MBL_KLINE_DAYS:]
        form, form_note = classify_form(hist)
        evidence = detect_start(bars, quote, form)
        if evidence:
            rows.append(_row_from(b, quote, evidence, form, form_note))
        else:
            forms.append(
                {
                    "symbol": symbol,
                    "name": str(b.get("name") or symbol),
                    "form": form_label(form),
                    "form_note": form_note,
                }
            )

    rows.sort(key=lambda r: (-(r["main_net"] or 0), -(r["rank_change"] or 0), r["symbol"]))
    forms.sort(key=lambda f: f["symbol"])
    stamp = now.strftime("%H:%M:%S")
    _state.update(
        {
            "time": stamp,
            "rows": rows,
            "checked": checked,
            "missing": missing,
            "candidates": len(candidates),
            "flow_missing": flow_missing,
            "forms": forms,
            "source": source,
            "pool_total": pool_total,
        }
    )
    if MBL_PERSIST and rows:
        # 观察存档（m033）：面板每轮整份覆盖 ⇒ 不落库就永远拿不到「今日累计」。
        # ⚠ 写库失败**不能**影响渲染（观察层绝不影响主循环）：只告警。
        try:
            _persist_hits(conn, today, rows, stamp)
        except EXTERNAL_FAILURES as e:
            logger.warning("主板启动点存档写入失败（不影响展示）: %s: %s", type(e).__name__, e)


def note() -> str:
    """观察段口径说明 —— 阈值全部从 config 派生。

    ⚠ 以前把 7%/8%/9.5%/5% 手抄在这里：改 `config_mainboard_launch` 后说明文字会
    继续念旧阈值，而它正是读者用来核对屏幕上那几只票的依据。
    """
    return (
        f"待启动 = 洗盘后企稳（T-2跌幅≤{MBL_WASH_T2_MAX_PCT:g}%且T-1>{MBL_WASH_T1_MIN_PCT:g}%，"
        "不看当日涨幅）；"
        f"已启动 = 反包启动（强日≥{MBL_STRONG_MIN_PCT:g}%→分歧≤{MBL_SHAKEOUT_MAX_PCT:g}%→"
        f"假破位不破强日收盘×{MBL_HOLD_RATIO:g}→当日≥{MBL_CURRENT_MIN_PCT:g}%站回、"
        f"主力>{MBL_CURRENT_MIN_MAIN_NET:g}）；形态标签7类仅展示；"
        f"样本 {_state.get('source') or f'涨停池·近{MBL_UNIVERSE_DAYS}日首板'}，"
        f"展示前 {MBL_TOP_N} 只，观察段"
    )


def _form_histogram() -> str:
    """形态分布（一行）：A间隔式/B涨停后回调/C深度调整/D均线下方/
    E假破位反包/F高位回调/G平淡突破。"""
    forms = _state.get("forms") or []
    rows = list(_state["rows"])
    # 命中的票也算进分布（它们的形态已算出）
    extra = [{"form": r.get("form")} for r in rows]
    counts: dict[str, int] = {}
    for f in list(forms) + extra:
        key = str(f.get("form") or "?")
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    parts = []
    for key in sorted(counts):
        parts.append(f"{key}×{counts[key]}")
    return "形态分布 " + " ".join(parts)


def _display_rows() -> list[dict[str, Any]]:
    """终端/面板展示用：按资金流排序后的前 `MBL_TOP_N` 只。

    ⚠ 截断只在**出口**做（状态里存全量）：以前在 `observe` 里截，块头就只能看到
    截断后的 `len(rows)`，命中 6 只时打「命中 5 只」——统计口径被展示上限污染。
    """
    return list(_state["rows"])[:MBL_TOP_N]


def _missing_note() -> str:
    """块头的「为什么少了」注解（缺 K 线 / 缺资金流）。

    两个都是**数据缺口**，不是「没命中」：不写出来，读者会把「取不到」当成「没有启动点」。
    """
    parts: list[str] = []
    if _state["missing"]:
        parts.append(f"K线缺 {_state['missing']} 只")
    if _state["flow_missing"]:
        parts.append(f"资金流缺 {_state['flow_missing']} 只（判据②对它们未生效）")
    return "".join(f" · {p}" for p in parts)


def format_terminal_block() -> str:
    if not MBL_ENABLED:
        return ""
    rows = _display_rows()
    hits = len(_state["rows"])
    if not _state["candidates"]:
        # 非交易时段 / 飙升榜无主板票：整块不打印（避免空噪音）。
        return ""
    if not _state["checked"]:
        # 一只都没判定成功（K 线全废）：必须留痕 —— 否则与「本轮没跑」无法区分。
        return (
            f"◆ 主板连扳启动点 · {_state['time']} | 样本 {_state.get('source') or '-'} "
            f"{_state.get('pool_total') or _state['candidates']} 只 | ⚠ K线全部取不到，本轮未判定{_missing_note()}"
        )

    head = (
        f"◆ 主板连扳启动点 · {_state['time']} | 样本 {_state.get('source') or '-'} "
        f"{_state.get('pool_total') or _state['candidates']} 只 · 核对 {_state['candidates']} 只 "
        f"· 检查 {_state['checked']} 只 | 命中 {hits} 只"
    )
    if hits > len(rows):
        head += f"（展示前 {MBL_TOP_N}）"
    head += _missing_note()
    if not rows:
        # 命中 0 也要留痕：否则「本轮没跑」与「跑了没命中」在终端长得一模一样
        # （用户为此问过一次「没显示是不是没数据」）。
        lines = [head + "（无启动点）"]
        hist = _form_histogram()
        if hist:
            lines.append(f"  {hist}")
        return "\n".join(lines)

    lines = [head]
    pending = [r for r in rows if r.get("stage") == MBL_STAGE_PENDING]
    started = [r for r in rows if r.get("stage") == MBL_STAGE_STARTED]
    if pending:
        lines.append("  — 待启动（结构成立·今日未拉升）")
        for i, r in enumerate(pending, 1):
            lines.append(f"    {i}. {_row_line(r)}")
    if started:
        lines.append("  — 已启动（今日已拉升·确认）")
        for i, r in enumerate(started, 1):
            lines.append(f"    {i}. {_row_line(r)}")
    lines.append(f"  {note()}")
    hist = _form_histogram()
    if hist:
        lines.append(f"  {hist}")
    return "\n".join(lines)


def _row_line(r: Mapping[str, Any]) -> str:
    price = f"{r['price']:.2f}" if r.get("price") is not None else "—"
    pct = f"{r['percent']:+.2f}%" if r.get("percent") is not None else "—%"
    return f"{r['symbol']} {r['name']} {price} {pct} | [{r.get('form') or '?'}] {r['profile']}"


def snapshot_payload() -> dict[str, Any]:
    if not MBL_ENABLED:
        return {"enabled": False}
    rows = _display_rows()
    return {
        "enabled": True,
        "time": _state["time"],
        "checked": int(_state["checked"]),
        "candidates": int(_state["candidates"]),
        #: 截断前的命中总数（`rows`/`pending`/`started` 是截断后的展示集）
        "hits": len(_state["rows"]),
        "missing": int(_state["missing"]),
        "flow_missing": int(_state["flow_missing"]),
        "note": note(),
        "form_histogram": _form_histogram(),
        "pending": [r for r in rows if r.get("stage") == MBL_STAGE_PENDING],
        "started": [r for r in rows if r.get("stage") == MBL_STAGE_STARTED],
        "rows": [_signal_row(r) for r in rows],
    }


def _signal_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """面板复用横截面列（不新增前端 cell 定义），画像/分节由本模块单源给。"""
    return {
        "symbol": r.get("symbol"),
        "name": r.get("name"),
        "price": r.get("price"),
        "percent": r.get("percent"),
        "persist": r.get("persist") or 0,
        "profile": r.get("profile"),
        "section": r.get("section"),
        "stage": r.get("stage"),
        "form": r.get("form"),
    }


__all__ = [
    "classify_form",
    "detect_rebound",
    "detect_start",
    "detect_wash",
    "form_label",
    "format_terminal_block",
    "load_hits",
    "note",
    "observe",
    "snapshot_payload",
]
