"""AI 调研工具箱（2026-11-03）—— 让模型**自己取真实市场数据**，而不是只吃我们给的数字。

为什么有这个模块：用户反馈「不要按桶算账，要真正做市场数据调研」。进程内模型没有联网，
但**网关支持 tool-calling**（实测 `finish_reason=tool_calls`）⇒ 我们把项目里已有的真实
数据源包装成工具，让模型自己决定查什么、查几次，再基于查到的数据给判断。

工具的取材原则（每条都是「真实市场数据」，不是我们编的口径）：

| 工具 | 数据源 | 联网? | 多票? |
|---|---|---|---|
| `get_kline` | 本地 `daily_kline`（收盘定稿），不足则雪球实时 K 线 | 缺数据才联 | `symbols` |
| `get_realtime_quote` | 雪球批量报价（现价/涨幅/换手/市值；**无量比**） | 是 | `symbols` |
| `get_fund_flow` | 东财资金流（主力净占比/超大单/大单） | 是（缓存优先） | `symbols` |
| `get_concepts` | 东财 F10 概念板块（本地 `concept_cache` 优先） | 缺则联 | `symbols` |
| `get_sector_heatmap` | `concept_cache` 反查成分 × `daily_kline` 当日涨幅 | 否 | — |
| `get_market_overview` | 创业板指 + 涨停池 + 本地 K 线样本涨跌家数 | 指数/涨停池需联 | — |
| `get_board_rank` | 雪球飙升榜（名次/涨幅/排名变化） | 是 | — |
| `get_stock_record` | 本系统历史（出现次数/类别/次日收益） | 否 | — |
| `get_announcements` | 本地 `announcement_cache`（m025，按日水位）优先，miss 才东财 | 缺则联 | `symbols` |

失败纪律：任一工具失败都**返回一句人话给模型**（不抛异常、不静默），让模型知道「这块查不到」
而不是拿到空数据瞎猜。工具输出会被截断（token 预算），截断也明说。

**为什么工具尽量批量**（2026-11-11）：12 个工具串行跑一遍只要 ~15 秒，但整次调研要 47~72 秒
—— 成本的大头是**LLM 往返次数**（网关后面是推理模型），不是取数。而 9 个工具原先只能查单票，
模型分析 8 只票就得「8 次 K 线 + 8 次概念 + 8 次公告」，直接吃掉 30 次调用预算。
故 `get_kline` / `get_concepts` / `get_announcements` 都改成 `symbols` 数组（单票 `symbol`
保留兼容），一次调用查多票 —— 少一次往返就省掉整轮推理的几十秒。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from scanner.config import now_beijing
from scanner.models import KlineBar
from scanner.utils import EXTERNAL_FAILURES

logger = logging.getLogger(__name__)

__all__ = ["ResearchContext", "ToolSpec", "build_tools"]

#: 单个工具输出的字符上限（超出截断并明说 —— 静默截断会让模型以为数据就这么多）。
_MAX_TOOL_CHARS = 3000

#: 单次工具调用最多接受多少个代码。
#: ⚠ 以前这里是 `[:20]` **静默截断** —— 第 21 只以后的票模型压根看不到，
#:   它却会以为「都查过了」（数据缺失被读成「没有异动」，是幻觉的温床）。
#:   现在：超过上限时**明说截掉了哪几只**，让模型知道哪些没查。
_MAX_SYMBOLS_PER_CALL = 20


def _note_truncated(syms: list[str]) -> str:
    """超上限被截掉的代码（明说，避免模型误以为「全部都查过了」）。"""
    if len(syms) <= _MAX_SYMBOLS_PER_CALL:
        return ""
    dropped = syms[_MAX_SYMBOLS_PER_CALL:]
    return f"（本次只查了前 {_MAX_SYMBOLS_PER_CALL} 只，{len(dropped)} 只未查：{'、'.join(dropped)}；需要请分批查）"


def _parse_symbols(args: dict[str, Any]) -> list[str]:
    """从工具参数里取代码列表：`symbols`（推荐，数组）优先，回退 `symbol`（单票，兼容）。

    ⚠ 两个参数都要认：老提示词 / 老调用记录里模型写的是 `symbol`，schema 一改成数组就
      直接报参数错误 ⇒ 那轮调研白跑。去重保序，避免同一只票重复占额度。
    """
    syms = [str(s).strip().upper() for s in (args.get("symbols") or []) if str(s).strip()]
    if not syms and args.get("symbol"):
        syms = [str(args["symbol"]).strip().upper()]
    return list(dict.fromkeys(syms))


def _symbols_param_schema() -> dict[str, Any]:
    """`symbols` + `symbol` 双参数（批量推荐用法 + 单票兼容用法）。"""
    return {
        "symbols": {
            "type": "array",
            "items": {"type": "string"},
            "description": f"代码数组（推荐），最多 {_MAX_SYMBOLS_PER_CALL} 个，如 [\"SZ300289\",\"SZ300770\"]",
        },
        "symbol": {"type": "string", "description": "单票代码（兼容用法，等价于 symbols 只给一个）"},
    }


#: 缓存 miss 哨兵（`dict.get` 与「值为 None」区分）。
_MISS: object = object()


@dataclass
class ResearchContext:
    """工具运行上下文（连接 / 雪球 session / 缓存）。

    ## 为什么有 `conn_for_thread()`

    `agent.run_research` 在同一轮里**并行**执行模型一次发出的多个工具调用（省 LLM 往返），
    而 `sqlite3` 连接**不能跨线程**（实测 `ProgrammingError: SQLite objects created in a
    thread can only be used in that same thread`）。故这里按线程各开一条只读连接：
    主线程仍用传入的 `conn`（调用方/测试的行为逐字不变），子线程各自懒建。

    文件库才能这么做（靠 `PRAGMA database_list` 反查路径）；`:memory:` 库拿不到路径 ⇒
    退回共享 `conn`，由调用方（`agent`）检测到后**自动降级为串行**，不硬闯。
    """

    conn: sqlite3.Connection
    session: Any = None
    #: 分析基准日（YYYY-MM-DD）。None = 今天（北京）。
    #: ⚠ 回放历史日时必须显式给，否则 `recommendations.next_day_pct` 会把
    #:   「当时还不知道」的标签喂给模型（详见 `features._system_history`）。
    as_of: str | None = None
    _cache: dict[str, Any] = field(default_factory=dict)
    # 锁**急切建**（2026-12-10）：原先惰性 `if self._lock is None: 建锁` 本身有竞态 ——
    # 并行工具同时首次进来会各建一把锁，double-check 就失效了。
    _lock: Any = field(default_factory=threading.Lock, repr=False)
    _tl: Any = field(default_factory=threading.local, repr=False)
    #: 每 key 一把锁：同 key 只算一次，**异 key 完全并发**（见 `cached`）。
    _key_locks: dict[str, Any] = field(default_factory=dict, repr=False)
    _db_path: str | None = field(default=None, repr=False)  # None=未探测；""=非文件库
    _session_lock: Any = field(default_factory=threading.Lock, repr=False)

    def get_session(self) -> Any:
        """懒加载雪球 session（工具需要原始 session 的：报价 / 榜单 / K 线）。

        ⚠ 刻意**不**走 `adapter.session`：适配器（`XueqiuAdapter`/`FallbackAdapter`）
        没有公开的 session 属性（内部是 `_get_session()`），从外部取会 `AttributeError`
        —— 2026-11-03 实测踩到（`FallbackAdapter object has no attribute 'session'`）。
        这里直接用 `api.make_session()`，与主循环同一条握手路径。

        ⚡ 并发安全（2026-12-09）：同轮多个工具并行调用时，若各自看到 `session is None`
        就都会握手一次（`make_session` 实测 2.8~3.2s/次）⇒ demo 首轮 5 工具并行
        实测握手 6 次、耗时 9.4s（NOT 最慢工具的 3.8s）。用 double-check 锁保证
        一次调研只握手一次 —— 所有工具拿到同一个已握手 session，与串行行为一致，
        零口径变化。`_session_lock` 与 `_lock` 分开（producer 里会调 `cached`，共用一把
        锁会可重入死锁）；两把锁都在构造时急切建好，不存在「同时首次建锁」的竞态。
        """
        if self.session is None:
            with self._session_lock:
                if self.session is None:  # double-check：等锁期间可能已被别的线程建好
                    from scanner.api import make_session

                    self.session = make_session()
        return self.session

    def _locks(self) -> Any:
        return self._lock

    @property
    def as_of_date(self) -> str:
        """可用的最晚日期（含）：默认今天（北京），`as_of` 给了就用它。"""
        return self.as_of or now_beijing().date().isoformat()

    def _key_lock(self, key: str) -> Any:
        """取该 key 的专用锁（不存在则建；建锁本身在全局锁内，原子）。"""
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _main_db_path(self) -> str:
        """探测主干连接指向的文件路径；`:memory:`/探测失败 → `""`。"""
        cached = self._db_path
        if cached is None:
            try:
                rows = self.conn.execute("PRAGMA database_list").fetchall()
                cached = next((str(r[2]) for r in rows if r[1] == "main"), "")
            except sqlite3.Error:
                cached = ""
            object.__setattr__(self, "_db_path", cached)
        return cached

    def can_parallelize(self) -> bool:
        """能否安全地并行执行工具（= 主干是文件库，可给子线程另开连接）。"""
        return bool(self._main_db_path())

    def conn_for_thread(self) -> sqlite3.Connection:
        """当前线程可用的连接。

        主线程（创建 `conn` 的那个）直接返回原连接 → 单线程调用方（测试、脚本）行为不变；
        子线程懒建一条自己的只读连接（不建库：路径已存在才来这儿）。
        """
        self._locks()
        if not self.can_parallelize():
            return self.conn
        local = self._tl
        got = getattr(local, "conn", None)
        if got is None:
            got = sqlite3.connect(f"file:{self._main_db_path()}?mode=ro", uri=True)
            local.conn = got
        return got

    def cached(self, key: str, producer: Callable[[], Any]) -> Any:
        """同一次运行内的工具结果缓存：同 key 只算一次，**异 key 并发**。

        ⚠ 锁粒度（2026-12-10 修）：原实现持**一把全局锁**跑 producer —— 而 producer
        多是网络调用（报价/榜单/涨停池/资金流），等于把同一轮里本该并行的几个工具
        重新串起来（实测 3 个异 key、各睡 0.4s 仍耗 1.21s，与串行同）。
        现为 **per-key 锁 + 双重检查**：同 key 并发时第二个等第一个（不重复外呼），
        异 key 真正并行。⚠ producer 内不得用**同一个 key** 递归调本方法（per-key 锁不可重入）；
        不同 key 的嵌套调用是安全的。
        """
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        with self._key_lock(key):
            with self._lock:
                got = self._cache.get(key, _MISS)
            if got is not _MISS:
                return got
            value = producer()  # 只持 per-key 锁 ⇒ 不阻塞其他 key
            with self._lock:
                self._cache[key] = value
            return value


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], ResearchContext], str]

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _pct(v: Any) -> str:
    """百分比格式化（None → `—`）。"""
    return f"{v:.2f}%" if isinstance(v, int | float) else "—"


def _money(v: Any) -> str:
    """金额人读格式化（元 → 万/亿）。

    ⚠ 为什么在工具里换算：模型若自己把「641890989.56 元」写成「6.42 亿」，那一亿是
    **它换算出来的**、不是工具给的 ⇒ 幻觉巡检（正文数字 ⊆ 工具输出）会判它编造。
    让工具直接给「6.42亿」，模型照抄即可 —— 换算责任留在确定性代码里。
    """
    if not isinstance(v, int | float):
        return "—"
    av = abs(v)
    if av >= 1e8:
        return f"{v / 1e8:.2f}亿"
    if av >= 1e4:
        return f"{v / 1e4:.2f}万"
    return f"{v:.2f}"


def _num_or_dash(v: Any) -> str:
    """普通数值格式化（None → `—`）—— 与 `_pct`/`_money` 同一「缺失即 `—`」风格。

    存在的理由只有一个：**别把 Python 的 `None` 直接打进给模型看的字符串**。
    `f"{None}"` 得到字面量「None」，模型分不清那是「取不到」还是「这个字段的语义值」，
    于是自己脑补（2026-11-11 实测：`量比 None` 被模型当成了真实读数）。
    """
    if isinstance(v, bool) or not isinstance(v, int | float):
        return "—"
    return f"{v:.2f}"


def _as_float(v: Any) -> float | None:
    """数值化（None/非法 → `None`）。用于从上游 JSON 里取百分比字段。

    与 `_num_or_dash` 的分工：那个负责**渲染**（缺失显示 `—`），这个负责**判定**
    （缺失返回 `None`，让调用方决定是跳过还是标缺）。
    """
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v)


def _truncate(text: str) -> str:
    """超过字符预算就截断，但**只在行边界**切。

    ⚠ 从固定下标硬切会把行尾的数字切成半截（`主力净额 12345万` → `1234`），而模型会
    把它当成真值引用——幻觉巡检也拦不住（基里同一串半截字符）。找不到合适换行时才硬切。
    """
    if len(text) <= _MAX_TOOL_CHARS:
        return text
    head = text[:_MAX_TOOL_CHARS]
    cut = head.rfind("\n")
    body = head[:cut] if cut > _MAX_TOOL_CHARS // 2 else head
    return body + f"\n…（输出过长已截断，原始长度 {len(text)} 字符）"


def _fit_blocks(blocks: list[tuple[str, list[str]]], *, drop_head: bool, reserve: int = 0) -> str:
    """把多个 `(标题, 明细行)` 块拼成一份**每只票都还在**的文本，超预算就每块少给几行。

    ⚠ 为什么不能直接交给 `_truncate`：那是从尾部一刀切字符。批量工具的输出量随票数
      线性涨（20 票 × 15 根日线 ≈ 16.8k 字符，预算 3k）⇒ 一刀切之后**第 3 只票以后全
      没了**，连「已截断」那句提示本身也被切在尾巴上。模型看不到某只票 ≠ 那只票没异动，
      它会把「输出里没有」读成「查了没数据」—— 这比静默截断更坏。
      所以按票均分预算，每票内部丢最早的那几条，并**逐票说明**丢了几条。

    `drop_head=True` 表示明细行是「旧→新」（日线），丢时从头部丢；否则是「新→旧」
    （公告），从尾部丢。两种情况下留下的都是**最近**的数据。
    `reserve` 给调用方追加的尾巴（如「本次只查了前 20 只…」）留预算 —— 不留的话
       `run_tool` 的 `_truncate` 会把它连同最后一只票一起切掉。
    """
    budget = _MAX_TOOL_CHARS - reserve
    rendered = [head + ("\n" + "\n".join(lines) if lines else "") for head, lines in blocks]
    if sum(len(r) + 2 for r in rendered) <= budget:
        return "\n\n".join(rendered)

    # 每块预算 = 均分 - 标题/省略说明的固定开销（60 字符足够放下「省略 N 条」那句）
    per = max(80, budget // max(1, len(blocks)) - 60)
    out: list[str] = []
    for head, lines in blocks:
        ordered = list(reversed(lines)) if drop_head else lines  # 先按「最近优先」取
        keep: list[str] = []
        used = len(head) + 1
        for line in ordered:
            if keep and used + len(line) + 1 > per:
                break
            keep.append(line)
            used += len(line) + 1
        if drop_head:
            keep.reverse()  # 还原成「旧→新」的展示顺序
        text = head + ("\n" + "\n".join(keep) if keep else "")
        dropped = len(lines) - len(keep)
        if dropped:
            text += f"\n…（输出预算所限，本票省略 {dropped} 条较早的记录）"
        out.append(text)
    return "\n\n".join(out)


def _fit_inline(blocks: list[tuple[str, list[str]]], *, sep: str, reserve: int = 0) -> str:
    """把 `(前缀, 词项列表)` 逐票渲染成**一行**（`前缀 + sep.join(词项)`），超预算就少给几个词。

    概念板块一票能有 20+ 个标签（worst case 实测：20 票合计 3793 字符 > 3000 预算），
    尾部一刀切会直接切掉最后 4 只票 —— 模型看不到某只票的板块，就会以为它「没有板块」。
    所以按票均分预算、每票内部少给几个标签，并写清「等 N 项」。
    """
    budget = _MAX_TOOL_CHARS - reserve
    rendered = [prefix + sep.join(terms) for prefix, terms in blocks]
    if sum(len(r) + 1 for r in rendered) <= budget:
        return "\n".join(rendered)

    per = max(80, budget // max(1, len(blocks)) - 24)  # 24 字符留给「…等 N 项」
    out: list[str] = []
    for prefix, terms in blocks:
        keep: list[str] = []
        used = len(prefix)
        for term in terms:
            if keep and used + len(term) + len(sep) > per:
                break
            keep.append(term)
            used += len(term) + len(sep)
        text = prefix + sep.join(keep)
        if len(keep) < len(terms):
            text += f"…等 {len(terms)} 项"
        out.append(text)
    return "\n".join(out)


def _p(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


# ── 工具实现 ──────────────────────────────────────────────────────────────────


def _kline_rows_by_symbol(conn: sqlite3.Connection, syms: list[str], n: int) -> dict[str, list[tuple]]:
    """一次 `WHERE symbol IN (...)` 取回多票的最近 n 根日线，按票分组（**不循环查询**）。

    为什么不用 N 次单票查询：8 只票就是 8 次 `SELECT ... ORDER BY date DESC LIMIT n`，
    每次都走一遍 `idx_kline_sym_date` 的定位 + 排序。一次 IN 查询只做一遍，本地表
    1149 票 × 141 行这个量级下差距是毫秒级到几十毫秒 —— 而调研一轮要跑好几次。
    逐票 `ORDER BY date DESC LIMIT n` 的语义用窗口函数 `ROW_NUMBER()` 保持（否则
    全局 LIMIT 会把票数也截掉）。
    """
    if not syms:
        return {}
    marks = ",".join("?" for _ in syms)
    sql = (  # noqa: S608 - 占位符由 ",".join("?" * n) 生成，值经参数化传入
        "SELECT symbol, date, open, close, high, low, volume FROM ("  # noqa: S608
        "  SELECT symbol, date, open, close, high, low, volume,"
        "         ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) AS rn"
        f"  FROM daily_kline WHERE symbol IN ({marks})"
        ") WHERE rn <= ? ORDER BY symbol, date DESC"
    )
    grouped: dict[str, list[tuple]] = {}
    for row in conn.execute(sql, (*syms, n)).fetchall():
        grouped.setdefault(str(row[0]), []).append(row[1:])
    return grouped


def _remote_bars(ctx: ResearchContext, symbol: str, n: int) -> list[KlineBar]:
    """实时 K 线（本地日线不足 3 根时才调用）：雪球主源，失败降级 THS。

    雪球被 WAF 567/EdgeOne 拦住时 fetch_kline 重试后返回 None；THS 走独立通道、
    不依赖雪球 token，两者同 KlineBar 契约。返回类型写 `list[KlineBar]` 而不是
    `list[dict[str, Any]]`：KlineBar 是 TypedDict，mypy 不把二者视为兼容。

    单独成函数而不是循环里的 lambda：闭包在循环中捕获的是变量，`ruff B023` /
    `mypy` 都会在「缓存键与实查票错位」上报错。
    """
    from scanner.api import fetch_kline
    from scanner.ths_api import fetch_kline_bars

    session = ctx.get_session()

    def _load() -> list[KlineBar]:
        try:
            bars = fetch_kline(session, symbol, days=n)
        except EXTERNAL_FAILURES:
            bars = None
        if bars:
            return bars
        try:
            return fetch_kline_bars(symbol, days=n) or []
        except EXTERNAL_FAILURES:
            return []

    return ctx.cached(f"kline_rt:{symbol}:{n}", _load)


def _render_kline(symbol: str, rows: list[tuple], src: str) -> tuple[str, list[str]]:
    """一组 (date, o, c, h, l, v) → `(标题, 逐日行)`（逐日涨跌由相邻收盘算出）。"""
    lines = []
    prev_close = None
    # 循环变量不叫 `date`：会遮蔽 `from datetime import date`（ruff F402），
    # 而本模块的陈旧判定要用那个类型。
    for day, o, c, h, low, v in reversed(rows):
        chg = ""
        if prev_close:
            chg = f" ({(c / prev_close - 1) * 100:+.2f}%)"
        prev_close = c
        # 成交量给人读单位（万股）—— 模型若自己把 10491942 写成「1049万」，
        # 那是它换算的，幻觉巡检会判它编造（工具已给单位，模型照抄即可）。
        lines.append(f"{day} O{o:.2f} C{c:.2f} H{h:.2f} L{low:.2f} 量{v / 1e4:.0f}万股{chg}")
    return f"{symbol} 最近 {len(rows)} 根日线（{src}）：", lines


#: 本地日线「够新」的阈值（自然日）。超过就联网补真值，而不是拿旧 bar 当现状。
#:
#: 与 `features._MAX_STALE_DAYS` 同值但**用途不同**：那边决定「要不要把特征喂进提示词」，
#: 这边决定「要不要联网补取」。两边独立可调 —— 特征侧宁可保守（喂错比不喂坏），
#: 工具侧可以更积极（它本来就是去查数据的）。
_KLINE_MAX_STALE_DAYS = 5


def _latest_kline_date(ctx: ResearchContext, syms: list[str]) -> str | None:
    """全表最新交易日（作为「今天」的基准）。

    ⚠ 不能用 `date.today()`：盘前/周末跑时今天还没有 K 线，按自然日算会把所有票
    都判成陈旧，于是**每只都去联网**（一次调研能打几十个请求）。
    """
    try:
        row = ctx.conn_for_thread().execute("SELECT MAX(date) FROM daily_kline").fetchone()
    except EXTERNAL_FAILURES:
        return None
    return str(row[0]) if row and row[0] else None


def _latest_bar_date(rows: list[tuple]) -> str:
    """`_kline_rows_by_symbol` 最新一根的日期（按 `date DESC` ⇒ `rows[0]`）。

    ⚠ 元组是 `(date, open, close, high, low, volume)`，日期在**第 0 列**。
    `features.build_features` 的 SELECT 是 `(symbol, date, close, high, volume,
    percent, finalized)`，那里 `bars[0][1]` 才是日期 —— 曾照抄该下标写成
    `rows[0][1]`（开盘价）⇒ `date.fromisoformat` 恒抛 ValueError ⇒ `_stale_days`
    恒返回 0 ⇒ 下面整条「陈旧必须联网补取」分支成了死代码，模型拿到的是几个月
    前的形态还被标成「本地 daily_kline」。日期下标只在这一个函数里取。
    """
    return str(rows[0][0]) if rows else "—"


def _stale_days(rows: list[tuple], latest: str | None) -> int:
    """某票最新 bar 距全表最新交易日的自然日数（无数据/解析失败 → 0）。

    ⚠ `rows` 来自 `_kline_rows_by_symbol`，按 `date DESC` 追加 —— `rows[0]` 是
    **最新**一根，`rows[-1]` 是最旧。曾在这里写反成 `rows[-1]`：全库 1148/1149 只
    被误判为「落后 20 天」，每只都触发联网补取（正是 `_latest_kline_date` 注释里
    要防的那件事），补取失败还把好数据标成「非当前形态」。
    """
    if not rows or not latest:
        return 0
    try:
        return (date.fromisoformat(latest) - date.fromisoformat(_latest_bar_date(rows))).days
    except (ValueError, TypeError):
        return 0


def _tool_get_kline(args: dict[str, Any], ctx: ResearchContext) -> str:
    """个股日线（本地优先，支持多票一次查）。

    ## 陈旧数据必须**补取**，不是只提示（2026-11-12）

    `daily_kline` 是扫描过程的副产物，只覆盖「曾被扫描器选中过」的票。实测面板 14 只里
    6 只的本地日线落后 9~108 天。原实现的补取条件是 `len(rows) < 3` —— 而陈旧票往往有
    20+ 根**旧 bar**，条件不成立 ⇒ **永远不补**，模型拿到几个月前的形态却以为是最新的。

    现在：`len(rows) < 3` **或** 最新一根落后 > `_KLINE_MAX_STALE_DAYS` ⇒ 联网取真值。
    联网也失败时才退回旧 bar，并在标题里**明说落后多少天、非当前形态**。
    """
    all_syms = _parse_symbols(args)
    n = max(3, min(int(args.get("n") or 15), 60))
    if not all_syms:
        return '参数错误：需要 symbols（代码数组，如 ["SZ300289"]）或 symbol（单票）'
    syms = all_syms[:_MAX_SYMBOLS_PER_CALL]
    trunc_note = _note_truncated(all_syms)

    # ① 本地日线：一次 IN 查询覆盖所有票（0.00s 级），这是绝大多数情况下的全部数据。
    try:
        grouped = ctx.cached(
            "kline:" + ",".join(syms) + f":{n}",
            lambda: _kline_rows_by_symbol(ctx.conn_for_thread(), syms, n),
        )
    except EXTERNAL_FAILURES as e:  # sqlite3.Error 属 EXTERNAL_FAILURES（库锁/磁盘）
        return f"日线查询失败（{type(e).__name__}）"

    blocks: list[tuple[str, list[str]]] = []
    # ② 本地数据不可用（不足 3 根 **或已陈旧**）的票才联网补。
    #
    # ⚠ **陈旧判定是 2026-11-12 补的关键分支**：原条件只有 `len(rows) < 3`，
    #   而陈旧票往往有 20+ 根**旧 bar**（`len >= 3` 成立）⇒ **永远不会补取**，
    #   模型拿到的是几个月前的形态。实测面板 14 只里有 6 只落后 9~108 天，
    #   全部走的是「本地 daily_kline」这条正常分支，没有任何提示。
    #
    #   这正是「修复旧数据」而不是「提示旧数据」的地方：能补就补，补不到才降级说明。
    latest_local = _latest_kline_date(ctx, syms)
    for s in syms:
        rows = grouped.get(s) or []
        stale_days = _stale_days(rows, latest_local)
        if len(rows) >= 3 and stale_days <= _KLINE_MAX_STALE_DAYS:
            blocks.append(_render_kline(s, rows, "本地 daily_kline"))
            continue
        # 走到这里 = 本地不足 3 根，或最新一根太旧 ⇒ 联网取真值
        try:
            bars = _remote_bars(ctx, s, n)
            if bars:
                lines = [
                    f"{b['date']} O{b['open']:.2f} C{b['close']:.2f} H{b['high']:.2f} L{b['low']:.2f} "
                    f"量{b['volume'] / 1e4:.0f}万股"
                    for b in bars
                ]
                why = (
                    f"本地仅 {len(rows)} 根"
                    if len(rows) < 3
                    else f"本地最新一根为 {_latest_bar_date(rows)}，已落后 {stale_days} 天"
                )
                blocks.append((f"{s} 最近 {len(bars)} 根日线（雪球实时 K 线；{why} ⇒ 已补取）：", lines))
                continue
        except EXTERNAL_FAILURES as e:
            blocks.append(
                (
                    f"{s}：本地日线不可用（{len(rows)} 根，最新 {_latest_bar_date(rows)}）"
                    f"且实时拉取失败（{type(e).__name__}）",
                    [],
                )
            )
            continue
        if not rows:
            blocks.append((f"{s}：本地无日线数据（该票不在 daily_kline 覆盖内）", []))
        else:
            # 联网也失败：本地有几根就给几根，但**必须说清它缺什么**——
            # 否则模型会把 3 个月前的形态当当前形态，或把 1 根当完整形态。
            # ⚠ 两种原因要分开说：`stale_days > 0` = 数据太旧；`stale_days == 0`
            #   说明是**根数不足**（本地只有 1~2 根，联网也没补到）。混成一句
            #   「已落后 0 天」既是假话，也丢掉了「形态不完整」这个关键信息。
            if stale_days > 0:
                why = f"最新一根 {_latest_bar_date(rows)}，**已落后 {stale_days} 天，非当前形态**"
            else:
                why = f"仅 {len(rows)} 根，**形态不完整**（实时补取失败）"
            blocks.append(_render_kline(s, rows, f"本地 daily_kline，{why}"))
    # 明细行是「旧→新」⇒ 超预算时丢最早的几根（形态看最近的才准）
    body = _fit_blocks(blocks, drop_head=True, reserve=len(trunc_note) + 1)
    return body + (f"\n{trunc_note}" if trunc_note else "")



def _tool_get_realtime_quote(args: dict[str, Any], ctx: ResearchContext) -> str:
    """雪球实时批量报价。"""
    all_syms = _parse_symbols(args)
    if not all_syms:
        return '参数错误：需要 symbols（代码数组，如 ["SZ300289"]）'
    syms = all_syms[:_MAX_SYMBOLS_PER_CALL]
    trunc_note = _note_truncated(all_syms)

    def produce() -> dict[str, dict]:
        from scanner.api import fetch_hot_quotes_batch

        session = ctx.get_session()
        return fetch_hot_quotes_batch(session, syms)

    try:
        quotes = ctx.cached("quotes:" + ",".join(syms), produce)
    except EXTERNAL_FAILURES as e:
        return f"实时报价失败（{type(e).__name__}）"
    if not quotes:
        return "实时报价为空（雪球接口可能熔断）"
    lines = []
    for s in syms:
        q = quotes.get(s)
        if not q:
            lines.append(f"{s}: 无数据")
            continue
        # ⚠ 缺失字段一律写 `—`（与 `_pct`/`_money` 同风格），**绝不能把 Python 的 None
        #   打进字符串**：模型看到字面量「量比 None」会当成「量比为 0/异常」自己脑补。
        parts = [
            f"现价 {_num_or_dash(q.get('current'))}",
            f"涨幅 {_pct(q.get('percent'))}",
            f"量比 {_num_or_dash(q.get('volume_ratio'))}",
            f"换手 {_pct(q.get('turnover_rate'))}",
            f"市值 {_money(q.get('market_capital'))}",
            f"成交额 {_money(q.get('amount'))}",
        ]
        lines.append(f"{s}: " + " | ".join(parts))
    # ⚠ 量比在批量接口里**恒为缺失**（`batch/quote.json` 没有这个字段，只有单票
    #   `quote.json?extend=detail` 才有，1 请求/票）⇒ 不解释的话，一排 `—` 会被模型
    #   读成「这些票量比都异常」，或者它干脆自己编一个。
    body = "实时报价：\n" + "\n".join(lines)
    if any((quotes.get(s) or {}).get("volume_ratio") is None for s in syms):
        body += "\n（注：批量报价接口不提供「量比」字段，需量比请参考候选清单里终端面板给的值）"
    return body + (f"\n{trunc_note}" if trunc_note else "")


#: 收盘后多久，本地快照才算「已定格」（收盘 15:00 → 15:06 留出尾盘结算宽限）。
#: 依据：`market_extra_cache` 的当日行会被后续快照 INSERT OR REPLACE **持续覆盖**，
#: 而主循环最后一轮实测落在 14:54 —— **还差 6 分钟的尾盘 + 集合竞价**。
#: 实测 2026-11-11 伊之密：本地 14:54 快照 main_pct=21.73% / volume=1277.78万，
#: 收盘终值 24.38% / 1374.48万（差 +2.65pp / +96.7万手）。这不是"缓存旧了"的小事：
#: 尾盘主力净流入是**判断次日承接**的核心证据，用盘中值会系统性低估强势票。
_CLOSE_SETTLED_AFTER = (15, 6)

#: A 股收盘时刻（用于判定本地快照是否已定格）。
_MARKET_CLOSE = (15, 0)


def _local_snapshot_final(now: Any) -> bool:
    """当前时刻是否已过「本地快照定格线」（收盘 + 宽限）。"""
    return (now.hour, now.minute) >= _CLOSE_SETTLED_AFTER


def _tool_get_fund_flow(args: dict[str, Any], ctx: ResearchContext) -> str:
    """资金流（主力净占比 / 超大单 / 换手 / 量比）—— **本地缓存优先，但按时点分档**。

    ## 为什么要本地优先（2026-11-11）

    主扫描器每轮把全市场（实测 1453 只）的今日资金流落进 `market_extra_cache`
    （`data_type='fund_flow'`），而这里原先**无条件**调 `fetch_fund_flow_rank()`
    走东财 —— 同一天同源的数据，盘后分析时又白跑一次网络。

    字段已核：本地 payload 与联网版**完全一致**（`main_net` / `main_pct` / `super_net` /
    `turnover` / `vol_ratio` / `amount` / `float_cap` / `name` 全有），可直接互换。

    ## 但不能无条件用本地 —— 本地最后一轮落在 14:54

    实测差异（2026-11-11，本地 vs 收盘后实时）：

    | 票 | main_pct | volume | 差 |
    |---|---|---|---|
    | 伊之密 | 21.73% → 24.38% | 1277.78万 → 1374.48万 | +2.65pp / +96.7万手 |
    | 顺网科技 | 15.19% → 15.14% | 7635.33万 → 7762.66万 | −0.05pp / +127万手 |
    | 富瀚微 | 3.02% → 2.90% | 3503.85万 → 3592.05万 | −0.12pp / +88万手 |

    成交量的差异是**系统性的**（全部为负增量 ⇒ 本地缺尾盘+集合竞价）。
    `main_pct` 方向不一，但伊之密那种强势票被低估 2.65pp —— 足以改变「首选」排序。

    ## 分档规则

    - **盘中 / 收盘前**：`market_extra_cache` 就是当前最新（主循环 60 秒一轮在写）⇒ 用本地，
      零联网。这是多数使用场景（终端跑着、人盯着看）。
    - **收盘后（≥15:06）**：本地已定格但**不是终值** ⇒ 优先联网取终值；联网失败才退回本地，
      并在输出里**明说是盘中快照**（让模型知道这个数偏低，别据此下强结论）。
    - 本地无当日条目的票：并入联网那次全量拉取（`fetch_fund_flow_rank` 是**无参全量**接口，
      不能按票逐只请求）。
    """
    syms = [str(s).strip().upper() for s in (args.get("symbols") or []) if str(s).strip()]
    if not syms:
        return "参数错误：需要 symbols"
    all_syms = syms
    syms = syms[:_MAX_SYMBOLS_PER_CALL]
    trunc_note = _note_truncated(all_syms)
    # ① 请求域注册（2026-12-12）：东财 f62 的取数域是**创业板全集 ∪ 注册码**，而本工具
    #    是「按票查」。候选现可来自主板（`--source mbl` 主板连扳启动点）⇒ 不注册就永远
    #    查不到，且输出只是一句「无资金流数据」（把「取数域没有它」读成「没有资金」）。
    try:
        from scanner.market_extra import register_fund_flow_codes

        register_fund_flow_codes(syms)
    except EXTERNAL_FAILURES as e:  # 注册失败只影响取数域广度，不拦查询
        logger.warning("资金流请求域注册失败（不影响其余工具）: %s: %s", type(e).__name__, e)

    from scanner.config import now_beijing

    settled = _local_snapshot_final(now_beijing())

    local: dict[str, Any] = {}
    try:
        from scanner.db.queries import get_market_extra_cache

        local = ctx.cached(
            "fflocal:" + ",".join(syms),
            lambda: get_market_extra_cache(ctx.conn_for_thread(), syms, "fund_flow"),
        )
    except EXTERNAL_FAILURES:
        local = {}

    rows: dict[str, Any] = {}
    src_note = ""
    remote_note = ""

    if not settled and local:
        # 盘中：本地就是最新，零联网
        rows = dict(local)
        src_note = "本地 market_extra_cache（盘中最新快照）"
    else:
        # 收盘后：本地已定格但非终值 ⇒ 取终值
        try:
            from scanner.market_extra import fetch_fund_flow_rank

            remote = ctx.cached("ff:live", fetch_fund_flow_rank)
            for s in syms:
                r = (remote.get(s) or remote.get(s[2:])) if remote else None
                if r:
                    rows[s] = r
            if rows:
                src_note = "东财实时（收盘终值）"
                if local:
                    gained = len(rows) - len([s for s in syms if s in local])
                    if gained > 0:
                        remote_note = f"\n（本地快照缺 {gained} 只，已由联网补齐）"
            else:
                raise ValueError("联网返回空")
        except EXTERNAL_FAILURES as e:
            if local:
                rows = dict(local)
                src_note = "本地 market_extra_cache（收盘定格快照，**非终值**）"
                remote_note = (
                    f"\n（联网取终值失败：{type(e).__name__} ⇒ 以上为 15:00 收盘前最后一轮快照，"
                    f"成交量与主力净额**低于**收盘终值，判断强势票时请留出余量）"
                )
            else:
                return f"资金流查询失败（{type(e).__name__}）"
    if not rows:
        return "资金流数据为空"

    lines = []
    for s in syms:
        # ⚠ 东财行的键名是 `main_net`/`super_net`/`turnover`/`vol_ratio`（实测 2026-11-03），
        #   不是猜的 `xl_net`/`lg_net`/`turnover_rate` —— 后者全是 None。
        r = rows.get(s) or rows.get(s[2:]) or {}
        if not r:
            lines.append(f"{s}: 无资金流数据")
            continue
        lines.append(
            f"{s} {r.get('name') or ''}: 主力净占比 {_pct(r.get('main_pct'))}"
            f" | 主力净额 {_money(r.get('main_net'))}"
            f" | 超大单净额 {_money(r.get('super_net'))}"
            f" | 换手 {_pct(r.get('turnover'))}"
            f" | 量比 {_num_or_dash(r.get('vol_ratio'))}"
            f" | 成交额 {_money(r.get('amount'))}"
            f" | 流通市值 {_money(r.get('float_cap'))}"
        )
    head = f"资金流（金额单位：万/亿；{src_note}）："
    tail = "".join(x for x in (remote_note, f"\n{trunc_note}" if trunc_note else "") if x)
    return head + chr(10).join(lines) + tail


def _tool_get_concepts(args: dict[str, Any], ctx: ResearchContext) -> str:
    """个股所属概念/板块（F10，支持多票一次查）。"""
    all_syms = _parse_symbols(args)
    if not all_syms:
        return '参数错误：需要 symbols（代码数组，如 ["SZ300289"]）或 symbol（单票）'
    syms = all_syms[:_MAX_SYMBOLS_PER_CALL]
    trunc_note = _note_truncated(all_syms)
    try:
        from scanner.db.queries import get_concepts_cache

        # 本地 concept_cache **一次查多票**（`get_concepts_cache` 本身就是批量接口，
        # 内部一条 IN 查询）—— 这是 99% 情况下的全部数据，零请求。
        hit = ctx.cached("concepts:" + ",".join(syms), lambda: get_concepts_cache(ctx.conn_for_thread(), syms))
    except EXTERNAL_FAILURES as e:
        return f"概念查询失败（{type(e).__name__}）"

    # 只有缓存 miss（过期/新票）的票才走 F10 单票接口 —— 联网成本按 miss 数走，
    # 不再按「查了几只」走。
    miss = [s for s in syms if not (hit.get(s) or [])]
    fetched: dict[str, list[str]] = {}
    if miss:
        try:
            from scanner.concept import _fetch_many

            # ⚠ 用 `_fetch_many` 而**不是** `_collect_concepts`：后者末尾会
            #   `save_concepts_cache(conn, ...)` 写库，而本包的连接是 `mode=ro`
            #   （AI 输出零落库的硬约束）⇒ 一写就 sqlite3.OperationalError。
            #   `_fetch_many` 复用主线的并行取数（线程池 + 阶段限时），只读不写。
            fetched = _fetch_many(miss) or {}
        except EXTERNAL_FAILURES as e:
            return f"概念查询失败（{type(e).__name__}）"

    blocks: list[tuple[str, list[str]]] = []
    for s in syms:
        boards = list(hit.get(s) or fetched.get(s) or [])
        if not boards:
            blocks.append((f"{s}：无概念板块数据", []))
            continue
        blocks.append((f"{s} 所属概念/板块：", boards))
    # 概念标签一票能有 20+ 个 ⇒ 超预算时每票少给几个标签，但**每只票都必须在**
    body = _fit_inline(blocks, sep="、", reserve=len(trunc_note) + 1)
    return body + (f"\n{trunc_note}" if trunc_note else "")


def _tool_get_sector_heatmap(args: dict[str, Any], ctx: ResearchContext) -> str:
    """某概念下各成分股的**当日**涨幅（谁领涨/谁掉队）—— 板块共振还是个股孤军。

    ## 为什么必须联网补齐（2026-11-12）

    原实现只读本地 `daily_kline` 的 `MAX(date)` 行。实测「人工智能」概念有 **208 只**
    成分股，而当日有 K 线的只有 **10 只（4.8%）** —— 但输出写的是「当日 N 只有本地数据」，
    模型读到的是「这个板块今天只有 7 只涨跌」。

    **这会把 7 只的分化当成整个板块的分化**：实测输出「领涨 +5.77%、靠后 -6.38%」
    看着像板块内剧烈分化，实际只是 3.4% 的样本。而「游戏概念」更糟 —— 7 只成分股
    全部陈旧，直接返回「本地无成分股当日数据」，模型会认为该板块没有成分股。

    这不是「标注一下」能解决的：板块共振的判断**依赖成分股涨跌分布**，样本残缺时
    任何结论都是假的。故改为：本地有当日数据就用；缺的用**雪球批量报价**补齐。

    成本可控：批量接口 50 只/请求，实测 200 只 **1.6 秒**（一次请求覆盖，含实时涨幅）。
    与 `get_realtime_quote` 共享 `ctx.cached` 缓存，模型后续再查同一批票零额外请求。
    """
    concept = str(args.get("concept") or "").strip()
    if not concept:
        return "参数错误：需要 concept（概念名）"

    conn = ctx.conn_for_thread()
    # ⚠ `concept_cache.concepts` 存的是 **JSON 数组文本**（如 `["算力","东数西算",...]`）。
    #
    # ❌ 不能用 `LIKE '%AI%'` 子串匹配：实测输入「AI」命中 216 行、精确匹配 0 行 ——
    #   全是「AI手机/AI应用/AI智能体/AIGC/AI制药」等假阳性（"AI制药"也含"AI"）。
    #   输入「军工」会把「国防军工」混进来，「机器人」会混入「服务机器人/人形机器人」。
    #   那样热力图算的就是**另一个板块**，且输出看起来数据齐全 —— 比样本残缺更隐蔽。
    #
    # ✅ 取出全部 concepts 后 Python 侧 `json.loads` + **全等匹配**。宁可 0 匹配
    #   （返回「概念名不匹配」提示），也不要子串假阳性。
    import json as _json

    try:
        members: list[str] = []
        for sym, raw in conn.execute("SELECT symbol, concepts FROM concept_cache").fetchall():
            try:
                arr = _json.loads(str(raw)) if raw else []
            except (ValueError, TypeError):
                continue
            if isinstance(arr, list) and concept in [str(x) for x in arr]:
                members.append(str(sym))
    except EXTERNAL_FAILURES as e:
        return f"概念「{concept}」查询失败（{type(e).__name__}）"
    if not members:
        return f"概念「{concept}」：本地无该概念的成分股名单（可能概念名不匹配）"

    # ② 本地**当日**涨幅（只覆盖被扫描器选中过的票，实测占比很低）
    #
    # ⚠ 不能裸用 `MAX(date)` 当"今天"：库里可能只有几周前的行（实测某概念 7 只成分股
    #   全部停在旧日期），那时 `date = MAX(date)` 会命中**一个月前的涨幅**，
    #   被当成"今日板块表现"——比样本残缺更坏，因为它看起来数据齐全。
    #   故必须再校验 `MAX(date)` 离真实今天足够近，否则整段本地数据视为不可用。
    from scanner.ai_digest.features import _MAX_STALE_DAYS  # 单源：与特征新鲜度同一阈值

    local: dict[str, float] = {}
    try:
        latest = conn.execute("SELECT MAX(date) FROM daily_kline").fetchone()
        latest_day = str(latest[0]) if latest and latest[0] else None
        if latest_day:
            from scanner.config import now_beijing

            gap = (now_beijing().date() - date.fromisoformat(latest_day)).days
            if gap > _MAX_STALE_DAYS:
                latest_day = None  # 整库都陈旧 ⇒ 本地数据不可用作"当日"
        if latest_day:
            marks = ",".join("?" for _ in members)
            sql = (  # noqa: S608 - 占位符由 ",".join("?" * n) 生成，值经参数化传入
                "SELECT symbol, percent FROM daily_kline "  # noqa: S608
                f"WHERE date = ? AND symbol IN ({marks})"  # noqa: S608
            )
            for sym, pct in conn.execute(sql, (latest_day, *members)).fetchall():
                v = _as_float(pct)
                if v is not None:
                    local[str(sym)] = v
    except EXTERNAL_FAILURES:
        latest_day = None

    # ③ 缺的票用批量报价补齐（一次请求 50 只，实测 200 只 1.6s）
    missing = [s for s in members if s not in local]
    fetched: dict[str, float] = {}
    fetch_note = ""
    if missing:
        try:
            from scanner.api import fetch_hot_quotes_batch

            session = ctx.get_session()
            quotes = ctx.cached(
                "sector_quotes:" + concept,
                lambda: fetch_hot_quotes_batch(session, missing) or {},
            )
            for sym, q in (quotes or {}).items():
                v = _as_float((q or {}).get("percent"))
                if v is not None:
                    fetched[str(sym)] = v
            if len(fetched) < len(missing):
                # ⚠ 「补齐 0 只」也是**样本残缺**，必须与「补齐 N 只」区别标注 ——
                #   否则模型看到「本地缺 2 只，补齐 0 只」会读成「已经补过了」，
                #   进而把 1 只的样本当成整个板块。
                fetch_note = (
                    f"（⚠ 本地缺 {len(missing)} 只，联网只补到 {len(fetched)} 只，"
                    f"**样本仍不完整**，结论请自行打折）"
                )
            else:
                fetch_note = f"（本地缺 {len(missing)} 只，已用雪球批量报价补齐 {len(fetched)} 只）"
        except EXTERNAL_FAILURES as e:
            fetch_note = f"（⚠ 本地缺 {len(missing)} 只，联网补齐失败：{type(e).__name__}）"

    merged = {**local, **fetched}
    if not merged:
        return f"概念「{concept}」：{len(members)} 只成分股均无当日涨跌数据"

    ranked = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)
    head = "、".join(f"{s} {p:+.2f}%" for s, p in ranked[:8])
    tail = "、".join(f"{s} {p:+.2f}%" for s, p in ranked[-5:]) if len(ranked) > 8 else ""
    # 上涨家数才是「板块共振」的可比读数 —— 直接算好，别让模型自己数
    # （模型自己数 = 它算出来的数，巡检会判编造）。
    up = sum(1 for _, p in ranked if p > 0)
    ratio = up / len(ranked) * 100.0
    body = (
        f"概念「{concept}」成分股 {len(members)} 只，取到当日涨跌 {len(ranked)} 只，"
        f"上涨 {up} 只（{ratio:.0f}%）{fetch_note}：\n领涨：{head}"
    )
    if tail:
        body += f"\n靠后：{tail}"
    return body


def _tool_get_market_overview(args: dict[str, Any], ctx: ResearchContext) -> str:
    """市场概览：指数、涨停家数、样本涨跌分布 —— 判断这是普涨还是结构行情。

    ## 为什么样本数要写得这么啰嗦（2026-11-11）

    实测事故：模型在结尾写「跟随 **287 只样本**普涨」，而工具当时给的是
    「上涨 77 / 下跌 13 / 共 92」。287 既不在工具输出里、也不在提示词里 ——
    是模型**自己补的**。

    根因不是它想编，而是原表述给了它「这个数不完整、需要修正」的暗示：
    `共 92（覆盖 92 只）` 里 `覆盖` 一词容易被读成「样本覆盖不全」，
    而 A 股有 5000+ 只，92 看着就像个残缺的抽样 ⇒ 模型顺手"补全"成一个更像全市场的数。

    故改为：① 明说这是**本地库**的滚动窗口（不是全市场统计）；
    ② 明说这个数**本身可信、不需要修正**；③ 给出「上涨+下跌」与「共」的加总关系，
    并提示平盘票的存在 —— 否则模型自己算 `77+13=90≠92` 会以为数据有矛盾。
    """
    parts: list[str] = []
    # ① 本地 K 线样本的涨跌分布（免费）
    # ⚠ `daily_kline` 的列名是 **`percent`**（不是 `pct`）—— 写错会 OperationalError
    row = ctx.conn_for_thread().execute(
        "SELECT SUM(CASE WHEN percent > 0 THEN 1 ELSE 0 END), SUM(CASE WHEN percent < 0 THEN 1 ELSE 0 END), "
        "count(*), MAX(date), SUM(CASE WHEN percent = 0 THEN 1 ELSE 0 END) "
        "FROM daily_kline WHERE date = (SELECT MAX(date) FROM daily_kline)"
    ).fetchone()
    if row and row[2]:
        up, down, total, day, flat = row[0] or 0, row[1] or 0, row[2], row[3], row[4] or 0
        # 上涨率才是「普涨还是结构行情」的可比读数 —— 直接算好给模型，别让它自己除
        # （模型自己做除法 = 它算出来的数，巡检会判编造，是「721 万」那类误报的同源问题）。
        up_ratio = (up / total * 100.0) if total else 0.0
        parts.append(
            f"本地样本涨跌（{day}）：上涨 {up} / 下跌 {down} / 平盘 {flat} / 合计 {total} 只，"
            f"上涨率 {up_ratio:.1f}%（样本=本地库当日有 K 线的票，非全市场家数）"
        )
    # ② 创业板指
    try:
        from scanner.api import fetch_market_index

        session = ctx.get_session()
        pct = ctx.cached("index", lambda: fetch_market_index(session))
        parts.append(f"创业板指：{pct}%" if pct is not None else "创业板指：取不到")
    except EXTERNAL_FAILURES as e:
        parts.append(f"创业板指：取不到（{type(e).__name__}）")
    # ③ 涨停池（情绪温度）
    # ⚠ 原表述是「{n} 家（连板数据见下）」—— 但**下面并没有任何连板数据**，
    #   `fetch_zt_pool` 返回的 `lianban`/`zt_stat` 从未被输出过。模型会去找一段
    #   不存在的内容（实测它会转而自己编一个数字来"补全"）。
    #   现在直接把连板分布算出来给它 —— 情绪温度看的是「几进几」，不是总家数。
    try:
        from scanner.market_extra import fetch_zt_pool

        zt = ctx.cached("zt", fetch_zt_pool)
        if zt:
            dist: dict[int, int] = {}
            for item in zt.values():
                lb = item.get("lianban")
                if isinstance(lb, int) and lb > 0:
                    dist[lb] = dist.get(lb, 0) + 1
            if dist:
                # 按板数降序，只列有票的档位：`5板1家、3板2家、首板81家`
                detail = "、".join(
                    f"{'首板' if k == 1 else f'{k}板'}{dist[k]}家"
                    for k in sorted(dist, reverse=True)
                )
                parts.append(f"涨停池：{len(zt)} 家（连板分布：{detail}）")
            else:
                parts.append(f"涨停池：{len(zt)} 家（连板分布：取不到）")
        else:
            parts.append("涨停池：取不到")
    except EXTERNAL_FAILURES as e:
        parts.append(f"涨停池：取不到（{type(e).__name__}）")
    return "市场概览：\n" + "\n".join(parts)


#: 榜单里 A 股（SH/SZ 前缀）占比低于此值 ⇒ 判定为「非 A 股时段」，输出必须降级说明。
#:
#: 依据（实测 2026-11-11 `leaderboard_log.symbol_snapshot` + 收盘后实拉）：
#: - 盘中 09:30~14:59：A 股占 **82%~95%**（尾盘 14:50~14:59 稳定 95%）
#: - 收盘后 18:10 实拉：A 股仅 **8/30 = 27%**（前排是 NVDA / SK海力士 / CoreWeave / AMD）
#:
#: 为什么用「实际占比」而不是「时钟」判断：榜单是**全球**市场热度的读数，收盘后 A 股
#: 停止交易 ⇒ 飙升榜自然由海外票占据。这不是数据坏了，是**数据换了语义**。
#: 用实际占比判断，天然适配节假日/周末（当天 A 股根本没交易，占比同样会塌）。
_BD_ASHARE_MIN_RATIO = 0.5


def _board_ashare_note(items: list[dict[str, Any]]) -> str:
    """按榜单里 A 股的实际占比给出时段说明（数据驱动，不靠时钟猜）。"""
    if not items:
        return ""
    a = sum(
        1
        for it in items
        if str(it.get("symbol") or it.get("code") or "")[:2] in ("SH", "SZ")
    )
    ratio = a / len(items)
    if ratio >= _BD_ASHARE_MIN_RATIO:
        return f"（A 股占 {a}/{len(items)}，榜单当前以 A 股为主，可直接用作题材共振参考）"
    return (
        f"（**当前 A 股仅占 {a}/{len(items)}**，榜单主体是海外标的 —— "
        f"A 股已收盘/非交易时段，飙升榜反映的是全球热度而非 A 股资金关注度；"
        f"**不可用于论证 A 股个股的题材共振**，仅作大盘情绪背景参考）"
    )


def _tool_get_board_rank(args: dict[str, Any], ctx: ResearchContext) -> str:
    """雪球飙升榜当前排名 —— 榜单热度是「资金关注度」的独立读数。

    ⚠ **盘后降级说明**（2026-11-11 加）：收盘后 A 股停止交易，飙升榜由海外票占据
    （实测 18:10 实拉：前排 NVDA / SK海力士 / CoreWeave / AMD，A 股仅 8/30）。
    此时榜单对「A 股个股的题材共振」**没有参考价值**，但模型若不加区分，会拿
    英伟达的涨幅去论证 A 股某只票的算力题材 ⇒ 幻觉式推理。
    故按**实际 A 股占比**（数据驱动，非时钟判断）降级输出。
    """
    try:
        from scanner.api import fetch_biaosheng

        session = ctx.get_session()
        items = ctx.cached("board", lambda: fetch_biaosheng(session, 30))
    except EXTERNAL_FAILURES as e:
        return f"飙升榜获取失败（{type(e).__name__}）"
    if not items:
        return "飙升榜为空（可能熔断中）"
    lines = []
    for i, it in enumerate(items[:15], 1):
        sym = it.get("symbol") or it.get("code") or "?"
        lines.append(f"#{i} {sym} {it.get('name') or ''} 涨幅 {it.get('percent')}%")
    note = _board_ashare_note(items)
    head = "飙升榜前 15："
    return head + ("\n" + note if note else "") + "\n" + "\n".join(lines)


def _tool_get_stock_record(args: dict[str, Any], ctx: ResearchContext) -> str:
    """该票在本系统的历史记录（出现史 / 类别 / 次日收益）—— 它到底是不是「老面孔」。

    ⚠ **as-of**：只查 `date <= 基准日` 的记录，且基准日当天的次日标签置空（当时未产生）。
    """
    symbol = str(args.get("symbol") or "").strip().upper()
    if not symbol:
        return "参数错误：需要 symbol"
    as_of = ctx.as_of_date
    # ⚠ `appearances` 表的列是 (id, symbol, name, date, rank, percent, value, next_day_pct)
    #   —— **没有** category/score/excluded（那是 `recommendations` 的列）⇒ 用后者。
    rows = ctx.conn_for_thread().execute(
        "SELECT date, category, score, percent, excluded, next_day_pct FROM recommendations "
        "WHERE symbol = ? AND date <= ? ORDER BY date DESC LIMIT 15",
        (symbol, as_of),
    ).fetchall()
    if not rows:
        return f"{symbol}：本系统近 15 条出现史为空（该票没进过 v1 推荐池）"
    lines = [
        f"{d} {cat} score={sc} 涨幅={_pct(pct)} excluded={ex} "
        f"次日={_pct(ndp) if (ndp is not None and str(d) < as_of) else '—'}"
        for d, cat, sc, pct, ex, ndp in rows
    ]
    return f"{symbol} 最近 {len(rows)} 条系统记录（v1 推荐池，截至 {as_of}）：" + chr(10).join(lines)


def _announcements_local(conn: sqlite3.Connection, syms: list[str], day: str, n: int) -> dict[str, list[dict]]:
    """一次 `WHERE symbol IN (...)` 读本地 `announcement_cache`，返回 `{symbol: [items]}`。

    逐票 `LIMIT n` 用窗口函数保语义（全局 LIMIT 会把「票数 × n」截成 n 条）。
    表不存在（新库未迁移）⇒ 返回空 dict，由调用方 fail-open 走联网，**不静默返回空**。
    """
    marks = ",".join("?" for _ in syms)
    sql = (  # noqa: S608 - 占位符由 ",".join("?" * n) 生成，值经参数化传入
        "SELECT symbol, notice_date, title, ann_type FROM ("  # noqa: S608
        "  SELECT symbol, notice_date, title, ann_type,"
        "         ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY notice_date DESC, title) AS rn"
        f"  FROM announcement_cache WHERE symbol IN ({marks}) AND notice_date <= ?"
        ") WHERE rn <= ? ORDER BY symbol, notice_date DESC, title"
    )
    try:
        rows = conn.execute(sql, (*syms, day, n)).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, list[dict]] = {}
    for sym, notice_day, title, ann_type in rows:
        out.setdefault(str(sym), []).append(
            {"date": notice_day, "title": title, "type": ann_type or ""}
        )
    return out


def _announcements_waterline(conn: sqlite3.Connection) -> str:
    """公告同步水位（新鲜度）。表缺失/读失败返回「未知」—— 绝不能因此整块失败。"""
    try:
        row = conn.execute("SELECT MAX(end_date) FROM ann_sync_waterline").fetchone()
    except sqlite3.Error:
        return "未知"
    return str(row[0] or "未知") if row else "未知"


def _tool_get_announcements(args: dict[str, Any], ctx: ResearchContext) -> str:
    """最近公告：**本地 `announcement_cache`（m025）优先**，miss 才联网。

    `ResearchContext.cached` 只在单次调研内有效（进程退出即丢）；m025 把公告按日增量
    落库并记水位（`ann_sync_waterline`），所以不同会话 / 不同票共用同一份，不必每次联网。
    ⚠ 缓存表不存在（新库未迁移）或查询失败 ⇒ fail-open 回退东财实时查询，绝不静默返回空。
    ⚠ 读侧 `notice_date <= 今天` 无前视；水位日期写进输出，让模型知道新鲜度。
    ⚠ 批量：本地一次查多票；只有**本地一条都没有**的票才联网，且走
      `fetch_announcements_batch`（`stock_list` 接受逗号分隔多码，12 票 1 请求）。
    """
    all_syms = _parse_symbols(args)
    if not all_syms:
        return '参数错误：需要 symbols（代码数组，如 ["SZ300289"]）或 symbol（单票）'
    syms = all_syms[:_MAX_SYMBOLS_PER_CALL]
    trunc_note = _note_truncated(all_syms)
    n = max(3, min(int(args.get("n") or 8), 30))
    from scanner.config import now_beijing

    day = now_beijing().date().isoformat()

    local = ctx.cached(f"ann_local:{','.join(syms)}:{n}", lambda: _announcements_local(ctx.conn_for_thread(), syms, day, n))
    # miss = 本地一条都没有的票。⚠ 这可能是「该票真没公告」也可能是「缓存没同步到」，
    #   两种都得联网确认一次 —— 静默当成「没公告」是最危险的读法。
    miss = [s for s in syms if not local.get(s)]
    remote: dict[str, list[dict]] = {}
    remote_failed = False
    if miss:
        try:
            from scanner.ai_digest.em_data import fetch_announcements_batch

            remote = ctx.cached(
                "ann_remote:" + ",".join(miss),
                lambda: fetch_announcements_batch(miss, days=30) or {},
            )
        except EXTERNAL_FAILURES as e:
            if not local:
                return f"公告查询失败（{type(e).__name__}）"
            # 本地已有部分数据 ⇒ 不整体失败，但**必须把联网失败说出口**（2026-11-12 修）：
            # 此前 `remote={}` 静默吞掉 —— miss 票被渲染成「缓存与接口都为空**或该票无公告**」，
            # 模型会把「查询失败」读成「无公司事件」（审计 2026-11-12 #3：三分歧义里
            # 最危险的读法）。改为记下失败，渲染时对 miss 票单独标注。
            remote_failed = True

    wl = _announcements_waterline(ctx.conn_for_thread())
    blocks: list[tuple[str, list[str]]] = []
    for s in syms:
        items = (local.get(s) or remote.get(s) or [])[:n]
        if not items:
            if remote_failed and s in miss:
                # 联网那部分失败了 —— 不能让模型把「查询失败」读成「该票无公告」
                blocks.append((f"{s}：本地缓存无公告，且实时查询失败 —— **公告状态未知**（不能当作无公告）", []))
            else:
                blocks.append((f"{s}：最近无公告可查（缓存与接口都为空或该票无公告）", []))
            continue
        source = f"本地公告缓存(m025, 水位 {wl})" if local.get(s) else "东财实时查询"
        lines = [f"{it['date']} {it['title']}" + (f"［{it['type']}］" if it.get("type") else "") for it in items]
        blocks.append((f"{s} 最近 {len(items)} 条公告（{source}；仅标题与日期，**未经核实其利好/利空**）：", lines))
    # 公告明细是「新→旧」⇒ 超预算时丢最旧的几条（`drop_head=False`）
    return _fit_blocks(blocks, drop_head=False, reserve=len(trunc_note) + 1) + (
        f"\n{trunc_note}" if trunc_note else ""
    )


def _tool_get_dragon_tiger(args: dict[str, Any], ctx: ResearchContext) -> str:
    """龙虎榜历史（东财）：上榜原因、买卖净额、**D1/D2/D5/D10 后续涨幅**。

    D* 是「上榜后第 N 个交易日收盘涨跌幅」—— 游资参与 + 事后涨幅，硬证据。
    """
    symbol = str(args.get("symbol") or "").strip().upper()
    if not symbol:
        return "参数错误：需要 symbol"
    try:
        from scanner.ai_digest.em_data import fetch_dragon_tiger

        rows = ctx.cached(f"dtb:{symbol}", lambda: fetch_dragon_tiger(symbol, 5))
    except EXTERNAL_FAILURES as e:
        return f"龙虎榜查询失败（{type(e).__name__}）"
    if not rows:
        return f"{symbol}：无龙虎榜记录（该票历史上没上过榜）"
    lines = []
    for r in rows:
        lines.append(
            f"{r['date']} 上榜原因：{r['reason'] or '—'} | 榜单净额 {_money(r['net'])}"
            f" | 成交占比 {_pct(r['deal_ratio'])} | 当日涨跌 {_pct(r['change'])}"
            f" | 后续 D1 {_pct(r['d1'])} D2 {_pct(r['d2'])} D5 {_pct(r['d5'])} D10 {_pct(r['d10'])}"
        )
    return f"{symbol} 龙虎榜历史（{len(rows)} 次）：\n" + chr(10).join(lines)


def _tool_get_fund_flow_trend(args: dict[str, Any], ctx: ResearchContext) -> str:
    """多日资金流趋势（东财日频序列，近 121 个交易日）—— 主力是在持续流入还是持续流出。

    ⚠ 这是**日频**不是分时（`klt=101` 实测返回 121 个交易日）；日内节奏由
    `get_intraday_minute`（雪球分时）负责。
    """
    symbol = str(args.get("symbol") or "").strip().upper()
    if not symbol:
        return "参数错误：需要 symbol"
    try:
        from scanner.ai_digest.em_data import fetch_intraday_fund_flow

        pts = ctx.cached(f"fflow_trend:{symbol}", lambda: fetch_intraday_fund_flow(symbol))
    except EXTERNAL_FAILURES as e:
        return f"资金流趋势查询失败（{type(e).__name__}）"
    if not pts:
        return f"{symbol}：无资金流序列数据"
    lines = [f"覆盖 {len(pts)} 个交易日（{pts[0]['date']} ~ {pts[-1]['date']}）"]
    for n, label in ((5, "近5日"), (20, "近20日"), (60, "近60日"), (len(pts), "全部")):
        window = pts[-n:] if n <= len(pts) else pts
        main = sum(p["main"] for p in window)
        xl = sum(p["xl"] for p in window)
        pos = sum(1 for p in window if p["main"] > 0)
        lines.append(f"{label}：主力净额合计 {_money(main)}（净流入天数 {pos}/{len(window)}）｜超大单合计 {_money(xl)}")
    lines.append("最近5日主力净额：" + "、".join(f"{p['date'][5:]} {_money(p['main'])}" for p in pts[-5:]))
    return f"{symbol} 资金流趋势（日频累计净额）：\n" + chr(10).join(lines)


def _tool_get_intraday_minute(args: dict[str, Any], ctx: ResearchContext) -> str:
    """当日分时（雪球 minute.json）—— 日内节奏：开盘强度、量能分布、均价线、尾盘拉升。"""
    symbol = str(args.get("symbol") or "").strip().upper()
    if not symbol:
        return "参数错误：需要 symbol"
    try:
        from scanner.api import _fetch_minute_data

        session = ctx.get_session()
        items = ctx.cached(f"minute:{symbol}", lambda: _fetch_minute_data(session, symbol) or [])
    except EXTERNAL_FAILURES as e:
        return f"分时查询失败（{type(e).__name__}）"
    items = [i for i in (items or []) if i.get("current")]
    if len(items) < 5:
        return f"{symbol}：无分时数据（非交易时段或接口无数据）"

    first = items[0]
    last = items[-1]
    highs = max(items, key=lambda i: i.get("high") or i["current"])
    lows = min(items, key=lambda i: (i.get("low") or i["current"]) if i.get("low") else i["current"])
    total_vol = sum(i.get("volume") or 0 for i in items)

    # 尾盘 30 分钟量占比（分钟 bar 的时间戳是毫秒）
    def hhmm(item):
        ts = item.get("timestamp") or 0
        try:
            from datetime import datetime

            from scanner.config import BEIJING_TZ

            return datetime.fromtimestamp(float(ts) / 1000, tz=BEIJING_TZ).strftime("%H:%M")
        except (TypeError, ValueError, OSError):
            return "00:00"

    tail_items = [i for i in items if hhmm(i) >= "14:30"]
    tail_vol = sum(i.get("volume") or 0 for i in tail_items)
    tail_share = (tail_vol / total_vol * 100) if total_vol else 0.0
    avg = last.get("avg_price") or 0.0
    close = last.get("current") or 0.0
    lines = [
        f"分时点数 {len(items)}｜开盘 {first['current']:.2f}｜最新 {close:.2f}"
        f"｜日内最高 {highs.get('high') or highs['current']:.2f}｜最低 {lows.get('low') or lows['current']:.2f}"
        f"｜均价 {avg:.2f}",
        f"收盘/均价 {'高于' if close >= avg else '低于'}均价（{close:.2f} vs {avg:.2f}）",
        f"全天成交量 {total_vol / 1e4:.0f}万股｜尾盘(14:30后)量占比 {tail_share:.1f}%",
        f"最新时间 {hhmm(last)}｜尾盘量占比高说明资金在收盘前集中进场",
    ]
    return f"{symbol} 当日分时（雪球）：\n" + chr(10).join(lines)


def build_tools() -> list[ToolSpec]:
    """工具清单（顺序 = 给模型看到的顺序，先便宜后贵）。"""
    return [
        ToolSpec(
            name="get_kline",
            description=(
                "取多只创业板股票最近 N 根日线（开收高低量 + 逐日涨跌），用于看形态、位置、量能变化。"
                "**一次给多个代码**（symbols 数组，最多 20 个），不要一票一次地调。n 默认 15。"
            ),
            parameters=_p(
                {
                    **_symbols_param_schema(),
                    "n": {"type": "integer", "description": "取几根日线，默认 15，最多 60"},
                },
                ["symbols"],
            ),
            handler=_tool_get_kline,
        ),
        ToolSpec(
            name="get_realtime_quote",
            description=(
                "取多只票的实时/最新报价：现价、涨幅、换手、市值、成交额（批量接口不提供量比）。"
                "用于确认当前价格与热度。"
            ),
            parameters=_p(_symbols_param_schema(), ["symbols"]),
            handler=_tool_get_realtime_quote,
        ),
        ToolSpec(
            name="get_fund_flow",
            description="取多只票的东财资金流：主力净占比、主力净额、超大单净额、大单净额、换手率。用于看资金方向与力度。",
            parameters=_p(
                {"symbols": {"type": "array", "items": {"type": "string"}, "description": "代码数组，最多 20 个"}},
                ["symbols"],
            ),
            handler=_tool_get_fund_flow,
        ),
        ToolSpec(
            name="get_concepts",
            description=(
                "取多只票所属的概念/板块（如 CPO、光模块、存储芯片）。用于判断它们属于哪个题材、有没有板块效应。"
                "**一次给多个代码**（symbols 数组，最多 20 个）。"
            ),
            parameters=_p(_symbols_param_schema(), ["symbols"]),
            handler=_tool_get_concepts,
        ),
        ToolSpec(
            name="get_sector_heatmap",
            description="取某概念下所有本地有数据的成分股当日涨幅排名（谁领涨、谁掉队）。用于判断是个股孤军还是板块共振。",
            parameters=_p({"concept": {"type": "string", "description": "概念名，如 CPO"}}, ["concept"]),
            handler=_tool_get_sector_heatmap,
        ),
        ToolSpec(
            name="get_market_overview",
            description="取市场概览：本地样本涨跌家数、创业板指涨跌、涨停池家数。用于判断当前是普涨还是结构行情、情绪冷热。",
            parameters=_p({}, []),
            handler=_tool_get_market_overview,
        ),
        ToolSpec(
            name="get_board_rank",
            description="取雪球飙升榜当前前 15 名（名次、代码、涨幅）。榜单热度是资金关注度的独立读数。"
            "⚠ 收盘后 A 股休市，榜单主体会变成海外标的（英伟达/AMD 等），此时**不能**用它论证 "
            "A 股个股的题材共振；工具输出会标明当前 A 股占比，据此判断可用性。",
            parameters=_p({}, []),
            handler=_tool_get_board_rank,
        ),
        ToolSpec(
            name="get_stock_record",
            description="取该票在本扫描系统的出现史（日期、类别、评分）。用于判断它是不是反复上榜的熟悉票。",
            parameters=_p({"symbol": {"type": "string"}}, ["symbol"]),
            handler=_tool_get_stock_record,
        ),
        ToolSpec(
            name="get_announcements",
            description=(
                "取多只票最近的上市公司公告（标题+日期）。用于判断近期有没有实质公司事件（业绩预告/重组/增减持等）。"
                "**一次给多个代码**（symbols 数组，最多 20 个）。"
            ),
            parameters=_p(
                {
                    **_symbols_param_schema(),
                    "n": {"type": "integer", "description": "每只票取几条，默认 8，最多 30"},
                },
                ["symbols"],
            ),
            handler=_tool_get_announcements,
        ),
        ToolSpec(
            name="get_fund_flow_trend",
            description=(
                "取该票近 121 个交易日的资金流日频序列汇总（主力/超大单净额合计、净流入天数）。"
                "用于判断主力资金是在持续流入还是持续流出。"
            ),
            parameters=_p({"symbol": {"type": "string"}}, ["symbol"]),
            handler=_tool_get_fund_flow_trend,
        ),
        ToolSpec(
            name="get_intraday_minute",
            description=(
                "取该票当日分时（雪球分钟 bar）：开盘价、日内高低、均价、成交量、尾盘半小时量占比。"
                "用于看日内节奏：开盘冲高回落、尾盘拉升、收盘是否站上均价。"
            ),
            parameters=_p({"symbol": {"type": "string"}}, ["symbol"]),
            handler=_tool_get_intraday_minute,
        ),
        ToolSpec(
            name="get_dragon_tiger",
            description=(
                "取该票龙虎榜历史：上榜原因、榜单买卖净额、成交占比，以及 D1/D2/D5/D10 后续涨幅。"
                "用于看游资参与痕迹，以及「以前上榜后到底涨没涨」的硬证据（该票没上过榜会返回空）。"
            ),
            parameters=_p({"symbol": {"type": "string"}}, ["symbol"]),
            handler=_tool_get_dragon_tiger,
        ),
    ]


class ToolOutput(str):
    """带 `ok` 标记的工具输出文本。

    `str` 子类 ⇒ 所有既有消费者（字符串比较、消息拼接、`_truncate`）零改动；
    agent 侧用 `.ok` 取代「'失败' not in text[:40]」的字符串启发式。
    """

    ok: bool

    def __new__(cls, text: str, ok: bool) -> "ToolOutput":
        obj = super().__new__(cls, text)
        obj.ok = ok
        return obj


def run_tool(spec: ToolSpec, args: dict[str, Any], ctx: ResearchContext) -> ToolOutput:
    """执行一个工具并返回给模型的文本（**永不抛异常** —— 失败要说人话）。"""
    ok = True
    try:
        raw = spec.handler(args, ctx)
    except EXTERNAL_FAILURES as e:
        raw = f"工具 {spec.name} 查询失败：{type(e).__name__}（该数据本轮不可用）"
        ok = False
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as e:
        # ⚠ 工具边界上**显式列出**常见数据形状错误，而不是「捕获所有异常」：
        #   一个工具挂掉不该让整轮调研作废（模型会看到「该工具不可用」并继续用别的），
        #   但也不能吞掉一切 —— 异常类型会写进返回文本。
        raw = f"工具 {spec.name} 数据形状异常：{type(e).__name__}（该数据本轮不可用）"
        ok = False
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, default=str)
    return ToolOutput(_truncate(raw), ok)
