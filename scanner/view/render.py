from scanner.categories import CAT_LABEL
from scanner.config import (
    FUND_OUTFLOW_NET_PCT,
    HIST_LOOKBACK_DAYS,
    HOT_HIGHLIGHT_STREAK,
    PUSH_GATE_ENABLED,
    TOP40_THRESHOLD,
    now_beijing,
)

# 「读法」图例（scanner/label_registry.legend_line）2026-09-28 按用户决策**双端整体移除**，
# 本文件不再 import 它；文案单源仍在 registry 里（scripts/label_audit.py 打印），挂回时两端
# 都调 legend_line(section)，不要另起第二份文案。
from scanner.models import Candidate, RecommendationRow

# 排序/画像纯逻辑单源在 scanner.ranking；display 只导入渲染所需子集。
# 此前的全量 re-export（供 scripts 的 display._entry_* 属性访问）已下线：
# 消费方直接 import scanner.ranking（scripts/review_tier_replay.py 已改）。
from scanner.ranking import (
    fresh_candidate,
)

# 走势美感标记（日线定准入、分时定级别）的判定单源在 scanner.trend_beauty，
# 经下方 `import *` 带入 _beauty_mark_for / beauty_mark，本模块不重复持有判定逻辑。
from scanner.utils import clear_screen, to_int
from scanner.view.assemble import *  # noqa: F401,F403
from scanner.view.model import *  # noqa: F401,F403

# ANSI 探测（_is_console / _supports_ansi）/ ANSI / CAT_COLOR / _ANSI_ESCAPE 的单源在
# scanner.view.model —— 上方两个 `import *` 已带入，本模块不再重复定义。
# 2026-09-14 去重：拆分脚本曾把这段 Windows 终端探测头原样复制进三个文件，后果有二：
#   ① SetConsoleMode 被重复调用三次（无害但无谓）；
#   ② `__all__` 由「AST 模块级名 ∩ dir()」推导，把仅 Windows 分支存在的
#      _kernel32/_handle/_mode 也写进了导出表 —— Linux/macOS 下
#      `from scanner.view.model import *` 会因 __all__ 缺名直接 AttributeError。
# CAT_LABEL 本模块在用（类别标签显示），故在上方显式 import；CAT_COLOR 仍取自 model。


__all__ = (
    "ANSI",
    "CAT_COLOR",
    "console_safe",
    "_ANSI_ESCAPE",
    "_fmt_hot_amount",
    "_fmt_hot_volume_hand",
    "_is_console",
    "_print_priority_row",
    "_render_hist_watch_region",
    "_render_hot_watch_region",
    "_supports_ansi",
    "_table_header",
    "_table_row",
    "_watch_tail_terminal",
    "display",
    "display_priority",
    "render_hist_watch_standalone",
    "render_hot_watch_standalone",
    "render_offboard_standalone",
    "render_terminal",
)


def display(
    gem_total: int,
    interval: int,
    filtered_large_cap: int = 0,
    conn=None,
    live_quotes: dict[str, dict] | None = None,
    rank_map: dict[str, int] | None = None,
    today_pool: dict[str, Candidate] | None = None,
    last_ranks: dict[str, int] | None = None,
    hot_rows: list | None = None,
    offboard_rows: list | None = None,
    onboard_rows: list | None = None,
    hist_rows: list | None = None,
    market_idx_pct: float | None = None,
    new_symbols: set[str] | None = None,
) -> "ScanView | None":
    """扫描主屏：头部摘要 + 展示视图（构建/渲染委托 display_priority）。

    ScanView 定义在本文件更下方（视图模型区），此处为前向引用故写成字符串注解；
    render_terminal / build_scan_view 均在类定义之后，无需引号。

    返回本轮 ScanView 供飞书复用（同一份选择，避免两端分叉与重复计算）；
    无 conn，或今日无推荐且沪深飙升三段均无内容时返回 None。

    today_pool：本轮候选池快照（symbol → Candidate），由调用方（scan_with_raw 的
    ScanResult）传入，display 不直接访问 orchestrator 内部状态。
    last_ranks: 上一轮扫描的榜单排名 {symbol: rank}，供「排名」列显示变化（+N 升 / -N 降）。
    new_symbols：本轮**新进入**今日推荐池的票集，透传给 build_scan_view 作 v1 主表第 1
    排序键与行尾「新」标记。由 unified_scanner 持有跨轮快照做差集（与 last_ranks 同款
    循环态）；缺省 None ⇒ 不标记、排序还原（口径详见 build_scan_view docstring）。
    """
    clear_screen()
    now = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{'=' * 96}")
    print(f"  创业板飙升榜监控  ({now})")
    filter_info = f" | 过滤{filtered_large_cap}只" if filtered_large_cap else ""
    # 市况信号：优先使用真实市场指数（创业板指 pct），无数据时回退到 DB 推荐历史。
    _real_weak = _real_market_regime(market_idx_pct)
    if _real_weak is not None:
        weak = _real_weak
    elif conn is not None:
        weak = _regime_weak(conn)
    else:
        weak = False
    _suggestion = _market_suggestion_text(weak, market_idx_pct)
    print(f"  创业板共 {gem_total} 只{filter_info} | 每{interval}s刷新 | {_market_env_tag(weak)} | {_suggestion}")
    print(f"{'=' * 96}")
    return display_priority(
        conn=conn,
        live_quotes=live_quotes,
        rank_map=rank_map,
        today_pool=today_pool,
        last_ranks=last_ranks,
        weak=weak,
        hot_rows=hot_rows,
        offboard_rows=offboard_rows,
        onboard_rows=onboard_rows,
        hist_rows=hist_rows,
        market_idx_pct=market_idx_pct,
        new_symbols=new_symbols,
    )


def _print_priority_row(
    entry: RecommendationRow | dict,
    i: int,
    flow_pct_map: dict,
    breakout_mark: bool = False,
    last_ranks: dict[str, int] | None = None,
) -> None:
    """综合排序单行的统一渲染（主表与回马枪独立区共用），避免两处复制大段渲染逻辑。

    ⚠ 2026-09-14 现状：本函数的两个展示消费方（核心方向低吸区、回马枪区）都已不再
    渲染 —— 低吸区按用户决策隐藏、回马枪区自 2026-09-03 起就无展示区。故当前**无生产
    调用方**（仅单测覆盖）。**有意保留**：它是 COLS_DETAIL 列规格的唯一渲染实现，
    删除会让「恢复低吸区」变成重写而非复原；且 `scripts/_verify_view_split.py` 把
    拆分时的函数清单当契约（缺一个 top-level def 即报错）。要彻底清掉请连带处理该脚本。

    flow_pct_map: {symbol: 主力净占比} DB 快照回退（候选缺失/扫描失败时仍显示资金流图标）。
    breakout_mark: 动量加速观察画像（⚡）——新面孔/首推或重上榜 short_term + T-1 已连涨加速
    （见 _is_breakout_setup / _is_relist_breakout_setup；2026-08-22 渲染合并为单一 ⚡，
    变体区分保留在判定函数供样本统计）。纯观察标记，不参与排序/评分/落库。
    视觉标记，不参与排序/评分/落库；行尾标记统一走 _entry_row_suffix（与优选池行同口径）。
    last_ranks: 上一轮扫描的榜单排名 {symbol: rank}，用于「排名」列展示雪球榜单排名变化
    （+N 升 / -N 降），与已下线策略桶的 _rank_delta_str 同口径；缺省 None 不显示变化。

    （原 `nextday_mark`（🎯）入参 2026-09-14 删除：全仓无任何调用方传入，且 🎯 行尾
    渲染自 2026-09-04 已停用 —— 纯哑参。2026-09-16：🎯 画像与回马枪桶按用户决策整体
    删除，本函数的 `cat == "comeback"` 变体渲染分支（反转/回踩单行保留）一并移除。）
    """
    # 2026-09-16：原 `c = entry.get("_candidate")` 随回马枪变体标签渲染一并删除
    # （它是该分支的唯一消费者）。
    # 标签/优先级列统一用 entry["category"]（与排序口径一致），
    # 不用候选对象的 category：双挂票的 today_pool 按 symbol 覆盖会拿到 short_term
    # 候选，而 DB 保留的是最高分行的 category（可能是 new_face），两者不一致会导致
    # 排到 new_face 档却显示 ST 标签 + 回避建议的矛盾。
    cat = entry["category"]
    # 板块列单源（_entry_sector）：与主表 MainRow.sector 同一实现。
    sector = _entry_sector(entry)
    # 涨幅/现价/排名统一回退链：实时行情(live_quotes/rank_map) → 候选池当前扫描快照 →
    # appearances(DB) → 推荐时落库值。
    # 候选可信性走 fresh_candidate 单源助手（2026-08-24 第二轮审查收口）：stale
    # 掉榜候选的冻结快照（仙乐健康案例：掉榜后仍显示上榜时的 rank 15）与双挂票
    # 类别错位候选都视同无候选，落 DB 回退链。
    _fresh_c = fresh_candidate(entry)
    # 涨幅/现价走 entry_display_quote 单源回退链（与优选池行/涨幅升序排序键同口径）。
    pct, live_cur = entry_display_quote(entry)
    live_rank = entry.get("live_rank")
    if not live_rank and _fresh_c and _fresh_c.stock.rank:
        live_rank = _fresh_c.stock.rank
    price_str = f"{live_cur:.2f}" if live_cur else "—"
    # 排名列：当前名次 + 较上一轮扫描的变化（+N 升 / -N 降），无上轮或不变化仅显名次。
    # 名次在雪球榜单前 TOP40_THRESHOLD 内时高亮（加粗 + 红色），TOP40 视为热度强势信号。
    if live_rank:
        delta_str = _rank_delta_str(entry["symbol"], live_rank, last_ranks or {})
        rank_num = f"{live_rank}"
        if 0 < live_rank <= TOP40_THRESHOLD:
            rank_num = f"{ANSI['BOLD']}{ANSI['RED']}{rank_num}{ANSI['RESET']}"
        rank_str = f"{rank_num}{delta_str}" if delta_str else rank_num
    else:
        rank_str = "—"
    label_display = f"{CAT_COLOR.get(cat, '')}{CAT_LABEL.get(cat, cat)}{ANSI['RESET']}"
    # 回马枪变体（反转/回踩）标签渲染已于 2026-09-16 删除（回马枪桶整体移除）。
    # 辨识度（↻）行内标记已下线（2026-08-22 标记精简）：回测证独立增量≈0、已退出排序，
    # 纯装饰性噪音；prominence 数据仍在 today_report 归因中使用，不受影响。
    first_time = str(entry.get("first_time") or entry.get("time") or "")[:5]
    # 5日累计涨幅：优先用候选池可信快照（fresh_candidate），否则用 DB 落库值
    accum_val = _fresh_c.kline.accumulated_pct if _fresh_c and _fresh_c.kline else entry.get("accumulated_pct")
    accum_str = "—" if accum_val is None else f"{accum_val:+.2f}%"
    # 行尾标记（风险/资金流/连板/⚡）走 _entry_row_suffix 单源，与优选池行同口径。
    tail = _entry_row_suffix(entry, flow_pct_map, breakout_marked=breakout_mark)
    # 板块普涨避雷行尾标记已下线（2026-08-17 用户反馈「太扎眼」）：小板块共振避雷
    # 结论保留于回测（cnt<15 票 hit 5.9-6.7%/cum_3d -2.2~-2.6 最差），但黄色长文本
    # 移除，避免干扰档位主信号。
    # 核心股高亮（2026-08-19）：该票今日在核心方向低吸区（category=core_dip）→ 判定
    # 为核心股，名称加粗品红高亮（判定在 display_priority 预计算 _core_stock，主表与
    # 回马枪区共用本函数同规则）。纯展示层不改评分不落库。
    name_str = entry["name"]
    if entry.get("_core_stock"):
        name_str = f"{ANSI['BOLD']}{ANSI['MAGENTA']}{name_str}{ANSI['RESET']}"
    # 列宽/对齐统一走 COLS_DETAIL（与 _table_header 同源）。此前表头用 1 个空格
    # 分隔序号列、数据行用 2 个，导致「代码」列起整体右偏 1 列——现由同一 spec 推导。
    print(
        _table_row(
            [
                str(i),
                entry["symbol"],
                name_str,
                pct_colored(pct),
                accum_str,
                price_str,
                rank_str,
                _trunc(sector, COLS_DETAIL[7][1]),
                label_display,
                to_int(entry["score"]),
                first_time,
            ],
            COLS_DETAIL,
        )
        + tail
    )


def _table_header(spec: tuple) -> str:
    """按列 spec 生成表头（与 _table_row 同源，杜绝表头/行宽漂移）。"""
    return "  " + " ".join(_pad(title, width, align) for title, width, align in spec)


def _table_row(cells, spec: tuple) -> str:
    """按列 spec 拼一行（宽度/对齐与 _table_header 同源）。

    单元格可含 ANSI 色码：_pad 按可见宽度补位，已着色的单元格宽度达标时不额外补。
    """
    parts = [_pad(str(cell), width, align) for cell, (_, width, align) in zip(cells, spec, strict=True)]
    return "  " + " ".join(parts)


def _fmt_hot_volume_hand(volume: float) -> str:
    """成交量（股）→ 手（1 手 = 100 股），带中文单位。"""
    if volume <= 0:
        return "—"
    hands = volume / 100.0
    if hands >= 1e8:
        return f"{hands / 1e8:.2f}亿手"
    if hands >= 1e4:
        return f"{hands / 1e4:.2f}万手"
    return f"{hands:.0f}手"


def _fmt_hot_amount(amount: float) -> str:
    """成交额（元）→ 亿/万。"""
    if amount <= 0:
        return "—"
    if amount >= 1e8:
        return f"{amount / 1e8:.2f}亿"
    if amount >= 1e4:
        return f"{amount / 1e4:.1f}万"
    return f"{amount:.0f}"


def _watch_tail_terminal(ff_pct, beauty: str) -> str:
    """独立观察区（沪深飙升 / v1 回捞）的行尾标记：资金流 ▼/▼▼ + 日线美感「稳」。

    与主表 `_entry_row_suffix` 同一分工 —— 判定单源（`signals.fund_flow_signal` /
    `display_gates.beauty_marks_daily`），本层只负责成形（ANSI）。两个独立区共用本函数，
    免得「同一个标记在两个区各画一遍、其中一个少了个空格」。

    追加位置在定宽列**之外**：塞进列内会撑破 `COLS_HOT` / `COLS_HIST` 的对齐。

    可达性（两个区都有，都不是 bug）：正流入的 ▲/▲▲ **不画**（2026-09-28 撤下，
    依据见 view.model._FUND_FLOW_ICON）；▼▼ 不可达（≤-8% 已被通用门剔除）；
    稳★ 不可达（两区都不抓分时，`beauty_marks_daily` 只给日线档）。
    """
    tail = _fund_flow_icon_str(ff_pct)
    if tail:
        tail = f" {tail}"
    if beauty:
        tail += f" {ANSI['GREEN']}{beauty}{ANSI['RESET']}"
    return tail


def _hot_row_cells(c, idx: int, *, board_segment: bool) -> list[str]:
    """独立区一行 → `COLS_HOT` 的 16 个单元格（**三段共用**，列集不许分叉）。

    **列集统一、每列只承载一种量**（2026-10-13）。此前「评分」一列同时装榜内飙升段的
    复合分与榜外两段的层级 `T1`/`T2`，表头与格子的语义对不上；现拆成
    「评分」（恒为分数）与「层」（恒为 `T1`/`T2`），任一段用不到的那一列显 `—`。

    榜内飙升段带榜单专属量：「排名上升」= `+rank_change`、「连击」= streak（≥
    `HOT_HIGHLIGHT_STREAK` 标 ★）、「评分」= 本区复合分、「层」= `—`（本段无分层概念）。
    榜内异动段 / 榜外异动段**结构上**没有榜单排名与连击，也没有复合分（排序键是
    `offboard_watch.sort_key` 的元组，不引入复合权重）⇒ 「排名上升」「连击」「评分」
    显 `—`（不是 0：0 会被读成「排名没动/没连击/评 0 分」），「层」显 `T1`/`T2`。

    「板块」（2026-09-22，三段同列同源）：值在**产出阶段**已由
    `concept.attach_display_boards` 填好，本层只成形 —— 与 v1 池选同一条回退链、
    同一批数据源，故同一只票在两个区块显示同一个名字。空值显 `—`（取数失败）
    而非「其他」（确实没匹配上关键词），两者语义不同。按可见宽度 `_trunc`：
    F10 概念名无上界，不截会撑破定宽对齐（与主表 _print_priority_row 同处理）。

    量比/市值/成交额可能因快照缺字段而为 0 → 显示 —（不伪造为 0.00）。

    （历史注记：2026-10-14~15 曾有「反复进前十」粉名标识（MAGENTA 染名），
    2026-10-16 按用户决策整体删除；沿革见 git 历史。榜内两段该注记恒 0、
    getattr 兜底的共用结构随标识一并退场。）
    """
    if board_segment:
        streak = c.streak
        streak_str = f"{streak}"
        if streak is not None and streak >= HOT_HIGHLIGHT_STREAK:
            streak_str = f"{ANSI['RED']}★{streak}{ANSI['RESET']}"
        rank_str = f"+{c.rank_change}"
        score_str = f"{c.score:.1f}"
        tier_str = "—"
    else:
        streak_str = "—"
        rank_str = "—"
        score_str = "—"
        tier_str = getattr(c, "tier", "") or "—"
    sector = str(getattr(c, "sector", "") or "")
    name = c.name
    return [
        str(idx),
        c.code,
        name,
        pct_colored(c.percent),
        f"{c.accum_5d:+.2f}%" if c.accum_5d is not None else "—",
        f"{c.current:.2f}" if c.current else "—",
        rank_str,
        _fmt_hot_volume_hand(c.volume),
        _fmt_hot_amount(c.amount),
        f"{c.volume_ratio:.2f}" if c.volume_ratio > 0 else "—",
        f"{c.turnover_rate:.1f}" if c.turnover_rate > 0 else "—",
        f"{c.market_capital / 1e8:.0f}" if c.market_capital > 0 else "—",
        _trunc(sector, COLS_HOT[12][1]) if sector else "—",
        score_str,
        tier_str,
        streak_str,
    ]


def _render_hot_watch_region(rows, offboard_rows=None, onboard_rows=None) -> None:
    """渲染「沪深飙升·极有可能大涨」独立区（**三段**都空时整区跳过，不留空表）。

    ## 三段并列、不混排（理由两段各不相同）

    **榜内飙升段**（`hot_watch.HotCandidate`）、**榜内异动段**
    （`onboard_anomaly.OffboardCandidate`，同样来自榜内但只看 T1「量先动·价未动」）
    与**榜外异动段**同区并列：

    · **榜外异动段**（榜外）：结构上恒缺 `rank_change` —— 榜内飙升段的复合分里该项
      独占 35/100，而榜外票按定义不在榜上 ⇒ 混排必被永久压到最末。**这是结构性缺失，
      不是排序偏好。**
    · **榜内异动段**（榜内）：`rank_change` **是有的**（实测 T1 带内 22/22 可得），
      混排不会因缺项而沉底。真正的理由是**两段量的不是一回事**：
      榜内飙升段评分 = 排名跃升35/涨幅25/价格15/量能25，其中**涨幅独占 25/100**；
      而 T1 的定义上界恰好是 3.5%（`MOMENTUM_LAUNCH_TODAY_MIN`）—— 涨幅越小分越低。
      换算下来 T1 票在涨幅维度最多只能拿 12.1/25 分，**混排等于把「价未动」这一段
      的全部票系统性压在榜内飙升段之后**，而那正是本段存在的唯一理由。

    ⚠ 不要把这两条理由合并成一句「另外两段结构上恒缺 rank_change」——对榜内异动段
      是错的。2026-09-30 首版曾这样写，后经实测（rank_change 覆盖率 100%）修正。

    ## 区标题中性化（2026-10-13）

    区标题此前是「◆ 沪深飙升 · 极有可能大涨（创业板 · **当日动能+热度跃升** · 与上方
    主线口径独立）」—— 括号里那半句描述的是**榜内飙升段**的口径，却挂在**整区**标题
    上，由此产生两个具体故障：

    1. **命名维度错位**：区标题「沪深飙升」是**市场名**（听着像沪深两市，实际样本面
       只有创业板），另两段「榜内异动」「榜外异动」是**来源域名**。读者无法从名字判断
       榜内飙升段属榜内还是榜外。
    2. **空段时的幽灵表**：区标题与列头只在榜内飙升段非空时打（2026-09-21 用户决策，
       因为标题带该段口径）。现在标题不再描述任何一段，三段任一非空即可打区标题。

    故区标题改为**中性框架词**（只说样本面 + 三段结构），三段口径**各自下沉到段标题**
    （`view.model.hot_subtitle` / `onboard_subtitle` / `offboard_subtitle`），
    三段名统一到「**来源域·形态**」同一维度：榜内飙升 / 榜内异动 / 榜外异动。

    ⚠ 段标题一律用 `—` 前缀、**不得**用 `◆`：`scripts/panel_m0_check.py` 的
      `terminal_regions` 见到 `◆` 就重置当前区块，段标题带 `◆` 会把三段打散成三个
      独立区块，破坏「沪深飙升 = 一个区块」的约定（云端 `regions.hot` 同理）。

    ## 列

    三段共用 `COLS_HOT`（16 列，**列集不分叉**；每列只承载一种量，见 `_hot_row_cells`
    关于「评分 / 层」拆列的说明）。列头只打一份：榜内飙升段非空时打在它行之前
    （后两段复用），否则由第一个非空的后段自带一份。

    ⚠ 三段口径两两不同的可见性：榜内异动段与榜外异动段同门同层（`offboard_gate` +
    `classify_tier` 的 T1 分支），口径可比；榜内飙升段要求「已涨 + 热度跃升」，另两段
    要求「价还没动」。放同一张表但分段标题，就是为了让「口径不同」这件事在屏幕上可见。
    """
    if not rows and not offboard_rows and not onboard_rows:
        return

    print()
    # 区标题（2026-10-13 起中性化）：**任一段非空就打** —— 标题不再描述任何一段的
    # 口径，故无「榜内飙升段空时标题悬在空表之上」的问题（那正是 2026-09-21 把它改成
    # 条件打印的原因，标题一中性，该条件即失去依据）。
    print(
        f"{ANSI['BOLD']}{ANSI['CYAN']}◆ 沪深飙升 · 极有可能大涨{ANSI['RESET']}"
        f"（创业板 · 三段并列·互不排名 · 与上方主线口径独立）"
    )
    if rows:
        print(f"  {ANSI['CYAN']}— 榜内飙升{ANSI['RESET']}{hot_subtitle(len(rows))}")
        print(_table_header(COLS_HOT))
        for _hi, c in enumerate(rows, 1):
            print(
                _table_row(_hot_row_cells(c, _hi, board_segment=True), COLS_HOT)
                # 行尾标记（2026-09-16）：与 v1 回捞区/主表同源（_watch_tail_terminal）。
                + _watch_tail_terminal(c.ff_pct, c.beauty)
            )
    if onboard_rows:
        # 榜内异动段（2026-09-30）：榜内票的 T1「量先动·价未动」，填另两段之间的空档。
        # 段标题必须写明「榜内」来源、层级词表与「未回测」——否则最自然的误读是它是榜内
        # 飙升段的一部分（实际口径不同：那一段要求已涨）或它比榜外段可靠（实际同门同层，
        # 只是换了域）。
        print(f"  {ANSI['CYAN']}— 榜内异动{ANSI['RESET']}{onboard_subtitle(len(onboard_rows))}")
        # 榜内飙升段空时列头还没打过 —— 本段自带一份，否则 16 列数字整片没有列名，无从解读。
        if not rows:
            print(_table_header(COLS_HOT))
        for _oi, o in enumerate(onboard_rows, 1):
            print(
                _table_row(_hot_row_cells(o, _oi, board_segment=False), COLS_HOT)
                + _watch_tail_terminal(o.ff_pct, o.beauty)
            )
    if offboard_rows:
        # 榜外异动段小标题必须写明「候选来源 + 层级词表 + 排序键 + 未回测」：不写清楚，
        # 最自然的误读就是「它和榜内飙升段一样是热度跃升」，而两者的口径与证据强度
        # 完全不同；而屏幕上的 `T1`/`T2` 若无词表，读者的第一反应是「T 是什么的缩写」。
        # 括号正文单源在 view.model.offboard_subtitle（2026-09-22 起与飞书逐字一致）：
        # 此前两出口各写一份且都与 sort_key 不符，ANSI 只包标题、正文共用一份。
        # ⚠ 必须过 console_safe：段标题含 🔁（2026-10-14 重现标识），Windows GBK
        # 控制台直接 print emoji 会 UnicodeEncodeError 崩掉整轮 —— 独立 CLI 入口
        # （render_offboard_standalone / render_hot_watch_standalone）没有
        # unified_scanner 入口的 reconfigure 保护，见 model.console_safe 说明。
        print(f"  {ANSI['CYAN']}— 榜外异动{ANSI['RESET']}{console_safe(offboard_subtitle(len(offboard_rows)))}")
        # 榜内飙升段空时列头还没打过 —— 本段自带一份，否则 16 列数字整片没有列名，无从解读。
        # ⚠ 必须是「前两段都空」才补（2026-10-16 修复）：榜内异动段已自带一份时本段再打
        # 就成了同一张表两份列头（区 docstring 承诺「列头只打一份」）。
        if not rows and not onboard_rows:
            print(_table_header(COLS_HOT))
        for _bi, b in enumerate(offboard_rows, 1):
            print(
                _table_row(_hot_row_cells(b, _bi, board_segment=False), COLS_HOT)
                + _watch_tail_terminal(b.ff_pct, b.beauty)
            )
    print(f"  {'-' * 92}")
    # print(
    #     f"  排序=评分(排名上升35/涨幅25/价格15/量能25) | "
    #     f"已剔除 ST·非创业板·停牌/无成交·价格>{MAX_STOCK_PRICE:.0f}元·市值>{HOT_MAX_MARKET_CAP / 1e8:.0f}亿·"
    #     f"涨停·涨幅>{HOT_MAX_PERCENT:.0f}%（通用风险门 + 本区专有，见 scanner/display_gates.py）| "
    #     f"连击≥{HOT_HIGHLIGHT_STREAK}轮标★"
    # )
    # 行尾标记图例（2026-09-16）：飞书卡片有一份同义图例（build_feishu_card 的飙升节脚注），
    # 两处须同步改 —— 守卫 tests/test_display.py::test_hot_legend_printed_on_both_surfaces。
    # ⚠ 整块已停用；若复用，先删掉下面那半句 ▲ —— 2026-09-28 起正流入不再画图标
    #   （依据见 view.model._FUND_FLOW_ICON）。
    # if any((c.ff_pct is not None) or c.beauty for c in rows):
    #     print(
    #         f"  标记：{ANSI['GREEN']}▲▲/▲{ANSI['RESET']}=主力净流入(≥+8%/≥+5%)　"
    #         f"{ANSI['RED']}▼{ANSI['RESET']}=净流出(≤-5%；≤-8% 已被硬门剔除，故不出现 ▼▼)　"
    #         f"{ANSI['GREEN']}稳{ANSI['RESET']}=日线趋势稳（尾部回撤更小·非更易大涨；"
    #         f"日线数据不足则不标；本区默认开日线美感门，无分时档故不出现稳★）"
    #     )
    # ⚠ 2026-09-28 恢复的「一行反误读图例」同日按用户决策**再次移除**（「去掉显示读法」）：
    #   双端都不再打图例行，只留行内标记。图例文案仍在 scanner/label_registry.legend_line
    #   里维护（scripts/label_audit.py 打印），随时可挂回 —— 挂回时在本文件加一个调
    #   legend_line(section) 的打印点、并在 feishu 对应位置加同一个调用，两端必须同源。


def render_hot_watch_standalone(rows, offboard_rows=None, onboard_rows=None) -> None:
    """只渲染「沪深飙升·极有可能大涨」区（供 `python -m scanner.hot_watch` 独立运行）。

    与主循环的 render_terminal 共用同一个 _render_hot_watch_region，避免两套渲染
    逻辑分叉（独立区行宽/配色/脚注只此一份）。
    """
    _render_hot_watch_region(rows, offboard_rows, onboard_rows)


def render_offboard_standalone(rows) -> None:
    """只渲染「沪深飙升」区的 **B 段（榜外异动）**（供 `python -m scanner.offboard_watch`）。

    与终端主循环共用 `_render_hot_watch_region` —— 独立运行看到的列宽/配色与主屏
    一致（本区 A/B 两段同表，渲染逻辑只此一份）。A 段传空列表：单独查看 B 段时
    不必、也不该去构造 A 段的数据。
    """
    _render_hot_watch_region([], rows)


def _render_hist_watch_region(rows) -> None:
    """渲染「v1 回捞」独立区（无结果时整区跳过，不留空表）。

    终端主屏自 2026-09-28 起不再调用（用户决策「终端隐藏、飞书卡片保留」）；
    仅 `python -m scanner.historical_watch` 独立运行使用。

    行元素为 scanner.historical_watch.HistCandidate（主循环内已算好），本函数只做渲染
    —— 与 render_terminal 的「只画不算」纪律一致。形参取行列表而非 ScanView，理由同
    _render_hot_watch_region：独立运行（`python -m scanner.historical_watch`）不必构造
    一个满是空字段的 ScanView。

    脚注必须带「启发式·未做样本外校准」：本区排序键的可信度低于 nextday_prob 那条
    主线，不写清楚最自然的误读就是「评分高=更可能大涨」。
    """
    if not rows:
        return

    print(
        f"\n{ANSI['BOLD']}{ANSI['CYAN']}◆ v1 回捞{ANSI['RESET']}"
        f"（前 {HIST_LOOKBACK_DAYS} 个交易日进过 v1 · 今日回调到位 · 与上方口径独立）"
    )
    print(_table_header(COLS_HIST))
    for _hi, c in enumerate(rows, 1):
        # 行尾标记（2026-09-16；2026-09-28 起资金流只画 ▼/▼▼，正向不画）：
        # 资金流 + 日线美感「稳」，与飙升区共用
        # `_watch_tail_terminal`（判定单源 signals / display_gates，本层只成形）。
        # 本区结构上不会出现「稳★」与「▼▼」，原因见 scanner/historical_watch
        # 与 scanner/display_gates 的模块 docstring。
        print(
            _table_row(
                [
                    str(_hi),
                    c.code,
                    c.name[:9],
                    pct_colored(c.percent),
                    f"{c.accum_5d:+.2f}%" if c.accum_5d is not None else "—",
                    f"{c.current:.2f}" if c.current else "—",
                    f"{c.vol_ratio:.2f}" if c.vol_ratio > 0 else "—",
                    f"{c.rec_days_ago}日",
                    f"{c.score:.0f}",
                    c.rec_category,
                ],
                COLS_HIST,
            )
            + _watch_tail_terminal(c.ff_pct, c.beauty)
        )
    print(f"  {'-' * 92}")
    # print(
    #     f"  判据=今日回调 ≤{HIST_DIP_PCT:.0f}% 且 量比 ≥{HIST_MIN_VOL_RATIO:.1f}"
    #     f"（未缩量·有承接）| 距上次 v1 ≤{HIST_LOOKBACK_DAYS} 交易日 | 已剔除今日已推荐票"
    # )
    # 通用风险门与飙升区同一份实现（scanner/display_gates.py），故这里只列**本区参数**：
    # 市值上限 500 亿；其余（ST/非创业板/无报价/价格>200元/资金流出≤-8%）与另两区同值。
    # print(
    #     f"  通用风险门（与 v1 池选·沪深飙升同源）：ST·非创业板·无有效报价·价格>{MAX_STOCK_PRICE:.0f}元·"
    #     f"市值>{HIST_MAX_MARKET_CAP / 1e8:.0f}亿·资金流出≤{FUND_OUTFLOW_NET_PCT:.0f}%"
    # )
    # print(
    #     f"  排序=回调深度{HIST_W_DIP:.0f}+量能{HIST_W_VOL:.0f}+时效{HIST_W_RECENCY:.0f}"
    #     f"｜启发式排序·未做样本外校准（本区为观察窗口，非选股主线）"
    # )
    # 行尾标记图例（2026-09-16）：飞书卡片有一份同义图例（build_feishu_card 的回捞节脚注），
    # 两处须同步改 —— 守卫 tests/test_display.py::test_hist_legend_printed_on_both_surfaces。
    # ⚠ 整块已停用；若复用，先删掉下面那半句 ▲ —— 2026-09-28 起正流入不再画图标
    #   （依据见 view.model._FUND_FLOW_ICON）。
    # 两档的分档语义必须在**本区就地**说清，否则最自然的读法都是错的：
    #   ▼ 只回答「-8% 以上这一段的强弱」（≤-8% 已被硬门剔除，故 ▼▼ 不可达）；
    #   稳 表示「尾部回撤更小」，不是「更可能大涨」（trend_beauty 分档实测 hit 低于基线）。
    # print(
    #     f"  标记：{ANSI['GREEN']}▲▲/▲{ANSI['RESET']}=主力净流入(≥+8%/≥+5%)　"
    #     f"{ANSI['RED']}▼{ANSI['RESET']}=净流出(≤-5%；≤-8% 已被硬门剔除，故不出现 ▼▼)　"
    #     f"{ANSI['GREEN']}稳{ANSI['RESET']}=日线趋势稳（尾部回撤更小·非更易大涨；本区无分时档，不会出现稳★）"
    # )
    # ⚠ 图例已按用户决策移除（2026-09-28「去掉显示读法」），见 render.py 顶部 hot 区注释。


def render_hist_watch_standalone(rows) -> None:
    """只渲染「v1 回捞」区（供 `python -m scanner.historical_watch` 独立运行）。

    与主循环的 render_terminal 共用同一个 _render_hist_watch_region，避免两套渲染
    逻辑分叉。
    """
    _render_hist_watch_region(rows)


def _gate_names(rows) -> list[str]:
    """一批行 → 名称列表（MainRow 走 entry，其余走 .name）。空行返回 []。"""
    out = []
    for r in rows or []:
        entry = getattr(r, "entry", None)
        if isinstance(entry, dict):
            out.append(str(entry.get("name") or entry.get("symbol") or "?"))
        else:
            out.append(str(getattr(r, "name", None) or getattr(r, "symbol", None) or "?"))
    return out


def _render_push_gate_region(view: ScanView) -> None:
    """「飞书过门」透明区（2026-09-28）：显示**本轮通过严格过滤门**的票。

    ## 为什么要有这个区

    飞书自 2026-09-28 起多了一道严格过滤门（`scanner/push_gate.py`），而终端仍是
    全量信息面 —— 两端**故意分叉**。分叉的代价是「终端看到 40 只，飞书只推 6 只，
    用户不知道推的是哪 6 只、也不知道自己开盘前有没有错过」。本区补的就是这个缺口。

    ## 为什么**不是**第五张表

    它是四个区的**子集**，复述成表就是把同样的名字再打一遍 —— 与用户「信息太多」
    的原始诉求相反。故：一行一组、只打非空组、总高 ≤4 行。

    ## ⚠ 2026-11-27 起本区**不是**推送预览

    生产飞书卡片已改为只推横截面 ≡ 区（`feishu._build_crosssection_card`），不再读
    `ScanView`。故本区只剩「类别先验门过门观察」这一层含义：既不表示「已推」，
    也**不表示**「下一张卡会推」。旧文案「下一张卡片将推此集合」在 2026-11-27 后
    已失真（测试曾把它钉成不变量，现一并改正）。

    保留区块与标题是为了 web/desktop 面板的既有契约；语义靠副标题如实说明。

    ## 判定零重复

    直接调 `push_gate.apply_push_gate`（飞书卡片用的**同一个**纯函数），不另写一套阈值。
    `PUSH_GATE_ENABLED=False` 时整区跳过（门没开就没有「过门」这个概念）。
    """
    if not PUSH_GATE_ENABLED:
        return
    # 延迟导入：push_gate 只依赖 config/utils，理论上无环，但保持 view→push 单向更清晰
    from scanner.push_gate import apply_push_gate

    gate = apply_push_gate(view)
    if gate.passed_total <= 0:
        return

    groups = (
        ("池选", _gate_names(gate.main)),
        ("回捞", _gate_names(gate.hist)),
        ("飙升", _gate_names(gate.hot)),
        ("榜外", _gate_names(gate.offboard)),
    )
    print()
    print(
        f"  {ANSI['BOLD']}{ANSI['CYAN']}◆ 飞书过门{ANSI['RESET']}"
        f"（本轮 {gate.passed_total} 只通过类别先验门 · 当前飞书仅推 ≡ 横截面，此集合不代表实际推送）"
    )
    for label, names in groups:
        if not names:
            continue
        print(f"    {label}  {' '.join(names)}")


def render_terminal(view: ScanView) -> None:
    """把 ScanView 渲染到终端（纯渲染：不读库、不重算标记）。

    与 build_scan_view 分离的收益：飞书卡片可复用同一视图，杜绝此前「终端读 DB
    当日累计推荐 / 飞书读本轮候选桶」的选择分叉（同一只票两边排位可能不一致）。
    """
    for _w in view.warnings:
        print(f"  [!] {_w}")

    # 主线资金流出硬门（2026-09-14）：提示放在所有区块之前，否则用户只会看到
    # 「某些票不见了」却不知道为什么。过滤只在 build_scan_view 对 today_recs 做一次；
    # 沪深飙升三段的门在各自取数侧（阈值同源、开关独立），本计数不含它们。
    if view.flow_filtered:
        print(
            f"  {ANSI['YELLOW']}▸ v1 池选资金流出已剔除 {view.flow_filtered} 只"
            f"（主力净占比 ≤ {FUND_OUTFLOW_NET_PCT:.0f}% · 三段各自在取数侧判定）{ANSI['RESET']}"
        )

    # 终选参考区（2026-09-08 起与决策层合并渲染；2026-09-14 决策层删除后本区独立；
    # 2026-09-21 按用户决策**整体删除**——连同 scanner/final_pick.py、scanner/decision.py
    # 与 ScanView.final_pick_lines 字段）。终端现状：v1 池选、沪深飙升独立区
    # （榜内飙升 / 榜内异动 / 榜外异动三段并列）、◆ 飞书过门透明区；
    # v1 回捞于 2026-09-28 按用户决策终端隐藏（飞书卡片仍保留）。
    # 需复原见 git 历史。

    # ── 主表 / v2 池选区共用行渲染（同列 spec，行尾标记与回马枪/低吸区同源）──
    def _emit_pool_table_row(view: ScanView, row: MainRow, idx: int) -> None:
        _e = row.entry
        _nm = _e["name"]
        _nm_disp = f"{ANSI['BOLD']}{ANSI['MAGENTA']}{_nm}{ANSI['RESET']}" if row.core else _nm
        _av_str = f"{row.accum:+.2f}%" if row.accum is not None else "—"
        _rk_val = str(row.rank) if row.rank is not None else "—"
        _cur_str = f"{row.current:.2f}" if row.current else "—"
        _sec = _trunc(row.sector, COLS_POOL[7][1])
        # 类别·先验（2026-11-04 取代原「评分」列）：短标签 + 该类别历史命中率。
        _cat_prior = f"{row.cat_label}·{category_prior_pct(_e.get('category')):.1f}%"
        # 行尾标记与低吸区同源（_entry_row_suffix）：风险/资金流/⚡。
        # 💡低吸标签不再行尾展示（太杂乱，2026-09-03），仅作两段式排序依据（_v2_pool_sort_key）。
        _bolt = view.breakout_mark.get((_e["symbol"], _e["category"]), False)
        _suffix = _entry_row_suffix(
            _e,
            view.flow_pct_map,
            breakout_marked=_bolt,
            beauty=(view.beauty_mark or {}).get((_e["symbol"], _e["category"]), ""),
            guxing=(view.guxing_mark or {}).get((_e["symbol"], _e["category"]), ""),
        )
        if row.is_new_entry:
            # 本轮新进池标记（2026-09-21）：与 v1 排序第 1 键 is_new 同源。
            # 插在**行尾最前**（新 → ⚠风险 → 资金流 → ⚡ → 纪律标签 → 稳），与飞书卡片
            # _row_line 的插入位置一致 —— 同一条判定在两个出口必须给出同一种待遇。
            _suffix = f" {ANSI['BOLD']}{ANSI['MAGENTA']}新{ANSI['RESET']}" + _suffix
        print(
            _table_row(
                [
                    str(idx),
                    _e["symbol"],
                    _nm_disp,
                    pct_colored(row.pct),
                    _av_str,
                    _cur_str,
                    _rk_val,
                    _sec,
                    _cat_prior,
                ],
                COLS_POOL,
            )
            + _suffix
        )

    # ── v1 池选 ──
    # 标题 = 实际排序键的**全链**（2026-09-22 用户决策：删 tier 后整条链可入题）。
    # 实现在 assemble.build_scan_view：
    #   sort(key=(is_new, 类别优先级, 榜单排名, -资金流, -形态加分))
    #   第1键 新票优先            ← 本轮新进池（new_symbols 差集）。无新票时该键恒等
    #   第2键 类别展示优先级      ← 「kNF→MOM/NEW→ST」的分组
    #   第3键 榜单排名升序        ← **在生产路径是活的**（rank_map 只覆盖当轮在榜票，
    #                              2026-09-21 17:28 那轮正是它把 rank17 的义翘神州排在
    #                              rank43 的威尔高之前）
    #   第4键 资金流降序          ← 无榜内排名的行靠它定序（组内主力）
    #   第5键 形态加分（低吸/突破标签）← 稀有 tie-breaker，多数行恒 0，**不入标题**
    # ⚠ 沿革：2026-09-16~21 的键里还有第 2 键 tier（composite_tier 过热劣后 / composite
    #   分档），2026-09-22 按用户决策删除 —— 它与类别键高度重合且 composite 部分无法向
    #   用户解释。**副作用**：accum≥50% 过热票不再被排序劣后，只靠行内 ⚠ 标记提示；
    #   需恢复时从 git 历史取回 `composite_tier` 调用（assemble.py）。
    # 标题纪律：标题四词与第 1~4 键一一对应，**改键必须同批改标题**（09-16 换键漏改标题
    # 的教训——标题是用户判断「排序对不对」的唯一线索）。
    # 今日无推荐时不打 v1 池选空表，只让下方三段渲染（2026-11-04）。
    if view.main_rows:
        print(f"  {ANSI['BOLD']}◆ v1 池选 — 新票优先·类别优先·排名升序·资金流降序{ANSI['RESET']}")
        # 「类别·先验」列的口径说明（2026-11-04）：**本区不显示评分** ——
        # 实测（70 天 walkforward，n=1895 样本）分数在**类别内**毫无区分力
        # （类内 IC −0.020，正负天数接近 1:1），显示它只会让人误以为「高分=更可能涨」。
        # 排序真正依据的量是**类别先验**（类内 IC +0.027），故直接把它放进行里。
        # ⚠ 改键/改列必须同批改标题（标题是用户判断「排序对不对」的唯一线索）。
        print(
            f"  {ANSI['YELLOW']}类别·先验 = 该类别历史上的次日≥7%命中率（系统唯一口径）"
            f"· 本区不显示评分：分数在类别内无区分力{ANSI['RESET']}"
        )
        # 通用风险门清单（2026-09-16）：三个展示区共用一个实现（scanner/display_gates.py），
        # 故这里把「哪些门在起作用」显式打出来 —— 此前只有飙升/回捞两区写了脚注，
        # 主展示区什么都看不到，用户无从判断「这只票到底过没过风控」。
        # ⚠ 主线这批门**在扫描期施加**（candidates.filter_gem_stocks + pipeline.pool +
        # assemble 的资金流出过滤），展示期不再重复判一遍；飙升/回捞两区没有扫描链路，
        # 在各自取数时判。差别只在**何时判**，不在**判什么**。
        # print(
        #     f"  {ANSI['YELLOW']}▸ 风险门（与沪深飙升 · v1 回捞 同源）：ST·非创业板·停牌/无成交·"
        #     f"价格>{MAX_STOCK_PRICE:.0f}元·市值>{MAX_MARKET_CAP / 1e8:.0f}亿·资金流出≤{FUND_OUTFLOW_NET_PCT:.0f}%{ANSI['RESET']}"
        # )
        # 美感标记分档图例（2026-09-15）：仅在确有标记时打一行，避免常年占位。
        # ★ 必须就地解释成「回撤更小」——否则最自然的误读是「更可能大涨」，而数据不支持
        # （稳★ 与 稳 的 next_day hit 无正向区分度，只有尾部回撤有差别，见 trend_beauty docstring）。
        # ⚠ 2026-09-28 起本图例由 scanner/label_registry.legend_line 统一生成，
        #   同日按用户决策「去掉显示读法」整行移除（飞书 build_feishu_card 同批移除），
        #   下面这份旧注释块保留作历史 —— 当年「两处须同步改」的约束，现由 registry 单源承担。
        # if any((view.beauty_mark or {}).values()):
        #     print(
        #         f"  {ANSI['GREEN']}稳{ANSI['RESET']}=日线趋势稳　"
        #         f"{ANSI['GREEN']}稳★{ANSI['RESET']}=分时亦稳（尾部回撤更小·非更易大涨）"
        #     )
        print(_table_header(COLS_POOL))
        for _si, row in enumerate(view.main_rows, 1):
            _emit_pool_table_row(view, row, _si)

    # ── ⚡ 动量加速观察（动态推荐区已按需求移除，2026-09-03；其数据字段 adj_picks 亦
    # 于 2026-09-16 随 🎯/回马枪删除——该序列的语义完全由这两个特性构成）──
    # if any(view.breakout_mark.values()):
    # print(
    #     f"  {ANSI['CYAN']}⚡ 动量加速观察{ANSI['RESET']}（T-1 已连涨加速·含新面孔/重上榜两变体"
    #     f"·样本收集中·非排序因子）"
    # )

    # 2026-09-14 按用户决策隐藏的两个展示区（需复原见 git 历史）：
    #   ◆ v2 池选（2026-09-02 上线，双跑同屏）—— 池→排雷→低吸匹配。
    #   ◆ 核心方向低吸（2026-08-19 上线）—— 主线方向核心股回调参考。
    # 两者曾以「数据仍参与终选参考区合池」为保留理由；2026-09-21 终选参考区删除后，
    # 这两个类别在展示通路已无任何消费方（见 assemble.build_scan_view 的说明）。

    # ── 沪深飙升·极有可能大涨 独立区（2026-09-11 自 rts-xueqiu 合入）──
    # 与上方所有区块口径不同且互不干扰：样本面为**创业板**（300/301，与主线一致；
    # 2026-09-11 合入时曾为沪深主板+创业板，后收窄到创业板，见 hot_watch.hard_exclude），
    # 口径为「当日 momentum + 榜单热度跃升」（主线为 next_day 次日大涨）。
    # 独立成区而非并入主线表：两者排序键、评分体系、样本面都不同，混排会让
    # 「为什么这两只票排在同一个榜里」无法解释。
    # 2026-09-18 起本区含**两段**：A 段榜内飙升（view.hot_rows）+ B 段榜外异动
    # （view.offboard_rows）。同区两段并列、不混排（成因见 model.ScanView.offboard_rows）。
    # ── v1 回捞 独立区（2026-09-16）──
    # 候选来自 recommendations（前 N 个交易日的 v1 产出），与上方 v1 池选的「今日在榜票」
    # 样本域**互斥**（默认剔除今日已推荐票）—— 并列为两区而不是合并成一区，正是因为
    # 同一只票不可能同时出现在两边，不存在「同屏两种结论」的风险。
    # 2026-09-28 用户决策：终端隐藏 v1 回捞区块
    # _render_hist_watch_region(view.hist_rows)

    _render_hot_watch_region(view.hot_rows, view.offboard_rows, view.onboard_rows)

    # ── 飞书过门透明区（2026-09-28）──
    # 显示本轮通过严格过滤门的票（= 下一张飞书卡会推的集合）。不是第五张候选表，
    # 是四个区的子集视图；判定直接复用 push_gate.apply_push_gate，与卡片同一函数。
    _render_push_gate_region(view)

    # 综合判断摘要（2026-09-17 重写的「分区体检报告」）已于 2026-09-21 按用户决策整体
    # 删除：终端因此只剩「v1 池选 + 沪深飙升三段并列 + 飞书过门透明区」，
    # v1 回捞于 2026-09-28 按用户决策隐藏。各区互不排名、不给出任何买卖结论。
    # 需复原见 git 历史（_build_summary 与其 ScanView.summary 字段同批移除）。


def display_priority(
    conn=None,
    live_quotes: dict[str, dict] | None = None,
    rank_map: dict[str, int] | None = None,
    today_pool: dict[str, Candidate] | None = None,
    last_ranks: dict[str, int] | None = None,
    weak: bool | None = None,
    hot_rows: list | None = None,
    offboard_rows: list | None = None,
    onboard_rows: list | None = None,
    hist_rows: list | None = None,
    market_idx_pct: float | None = None,
    new_symbols: set[str] | None = None,
) -> "ScanView | None":
    """构建展示视图并渲染到终端（build_scan_view + render_terminal 的便捷入口）。

    weak：市况信号（弱市布尔）。None 时由 build_scan_view 内部按 _regime_weak 自算；
    传入则复用（display 主屏已在打印头部前算过一次，避免重复查询）。
    market_idx_pct：真实市场指数（创业板指 pct），优先用于弱市判定。
    返回 ScanView 供复用（display 主屏回传飞书 / 测试捕获输出后取数据两用）；
    无 conn，或今日无推荐且沪深飙升三段均无内容时返回 None。
    """
    view = build_scan_view(
        conn=conn,
        live_quotes=live_quotes,
        rank_map=rank_map,
        today_pool=today_pool,
        last_ranks=last_ranks,
        weak=weak,
        hot_rows=hot_rows,
        offboard_rows=offboard_rows,
        onboard_rows=onboard_rows,
        hist_rows=hist_rows,
        market_idx_pct=market_idx_pct,
        new_symbols=new_symbols,
    )
    if view is None:
        return None
    render_terminal(view)
    return view
