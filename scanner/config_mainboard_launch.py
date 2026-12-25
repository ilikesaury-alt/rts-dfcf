# scanner/config_mainboard_launch.py — 主板「连板启动」观察区配置
#
# 候选口径（2026-12-24 重适配）：本地 daily_kline 全主板 T-1 启动画像池 →
#   前 20 日涨幅 > 0 且 收盘 > MA20 且 形态 ∈ {A 间隔式, B 涨停后回调, E 假破位反包}；
#   盘中按实时报价分阶段：首板 / 连板N / 拉升 / 待启动 / 行情未就绪。
#   证据（scripts/launch_double_profile.py，2026 年 84 起「≥2 连板且 20 交易日翻倍」
#   事件/72 只主板票）：旧洗盘判据（T-2≤-7% ∧ B/C）只命中 2/84；上述画像门槛覆盖
#   44/84（52%），同期全部 ≥2 连板序列（n=1960）翻倍率 5.33% vs 基准 4.30%；
#   入口在首板日（86% 首板非一字）、形态分布 E 33%/A 21%/B 15%。
#   画像为弱信号，展示价值在减少噪音并结合 f62 主力异动确认。
#   画像池按活跃度截断（T-1 量比前250 ∪ 前20日涨幅前250，并集约370只/天）：
#   实测保留 37/44 画像内翻倍事件、翻倍率 6.42% vs 原池 5.33%；降低 f62 注册域。
#   展示硬过滤（2026-12-25）：剔除已涨停与贴板/加速末段/资金流出/极端量能，
#   只展示可买候选；资金异动告警与展示候选同源。位置/加速过滤按 2026-11-02~12-23
#   主板画像匹配 T 日非涨停样本（24056 条）收紧：高前20日涨幅/高MA20偏离/
#   近20日多涨停/近5日急涨组的开→收与次日均值明显更差。
#   旧洗盘判据（MBL_WASH_* / mbl_rules.wash_signal / setup_evidence / mbl_wash_pool）
#   已退出生产观察区，仅保留给研究脚本与旧测试。
#
# ⚠ 2026-12-24 起生产观察区改用单一「启动画像池」，四源与洗盘判据已停用（见上）。
#
# 纯展示观察层：不进信号/推荐/飞书，不读 next_day_pct。

import os

MBL_ENABLED = os.environ.get("RTS_MB_LAUNCH", "1") != "0"
MBL_TOP_N = 5
MBL_RULE_VERSION = "2026-12-24.1"

# ── 形态识别（互斥标签；形态决定准入，字母仅展示）──
# 阈值来自实证形态分布（见报告 §三）。改动前请先跑 scripts/mbl_features_full.py 复核。
MBL_KLINE_DAYS = 30  # 需覆盖 MA20 与近 10 日高点
MBL_FORM_ZT_PCT = 9.8  # 「涨停」判定阈值（主板 10%；雪球/THS pct≥9.8）
MBL_LIMIT_PCT = 9.8  # 盘中阶段判定「今日涨停」阈值（首板/连板）
MBL_FORM_HIGH_DIST = -12.0  # 距 10 日收盘高点 ≤ 此值 ⇒ 「深度调整后启动」
MBL_FORM_MA20 = -8.0  # 收盘价相对 MA20 ≤ 此值 ⇒ 「均线下方蓄势」
MBL_FORM_PULLBACK_DIST = -5.0  # 距 10 日高点 ≤ 此值 ⇒ 「高位回调后启动」
MBL_FORM_PIERCE_RATIO = 0.97  # 假破位：低点破前收后，收盘须回到前收×此值以上
MBL_FORM_ZT_LOOKBACK = 10  # 统计近 N 日涨停次数（间隔式涨停判定）
MBL_FORM_ZT_COUNT = 2  # 近 N 日涨停 ≥ 此值 ⇒ 「间隔式启动」

# ── 启动画像（T-1 收盘计算；2026-12-24 实证替换旧洗盘判据）──
MBL_PROFILE_RET20_MIN = 0.0  # 前 20 日涨幅须 > 此值
MBL_PROFILE_MA20_DEV_MIN = 0.0  # 收盘相对 MA20 偏离须 > 此值
MBL_PROFILE_FORMS = ("A", "B", "E")  # 间隔式 / 涨停后整理 / 假破位反包
MBL_PROFILE_MIN_BARS = 21  # 需覆盖 close[-21] 与 MA20
MBL_PROFILE_ZT_LOOKBACK = 10  # 近 N 日涨停计数（画像标签）
MBL_ACTIVE_PER_LIST = 250  # 活跃截断：T-1 量比前 N ∪ 前20日涨幅前 N（并集 ≤ 2N；0=不截断）

# ── 展示硬过滤（2026-12-25 用户确认；只挡展示位，不改画像池/f62 注册域）──
MBL_DISPLAY_MAX_PCT = 8.5  # 展示涨幅须 < 此值（避开贴板追高）
MBL_DISPLAY_MAX_RET20 = 0.30  # 前20日涨幅须 ≤ 此值（避开已走高的票）
MBL_DISPLAY_MAX_MA20_DEV = 0.10  # MA20 偏离须 ≤ 此值
MBL_DISPLAY_MIN_MAIN_NET = 0.0  # 主力净额须 > 此值
MBL_DISPLAY_MAX_ZT20 = 2  # 近20日涨停次数须 ≤ 此值（避开已多板加速）
MBL_DISPLAY_MAX_RET5 = 0.10  # 近5日涨幅须 ≤ 此值（避开短期急涨）
MBL_DISPLAY_MAX_PREV_LIANBAN = 0  # T-1 连板数须 ≤ 此值（0=昨日未涨停，剔除昨日涨停今日未延续）
MBL_DISPLAY_MAX_VOL_RATIO = 10.0  # 量比须 ≤ 此值（缺值 fail-open）
MBL_DISPLAY_MAX_TURNOVER = 20.0  # 换手须 ≤ 此值（缺值 fail-open）
MBL_LIVE_QUOTE_MAX = 80  # 单轮实时报价覆盖上限（快照涨幅≥5% 的池内票按涨幅截断）

# ── 旧洗盘判据（已停用；仅研究脚本 / tests/test_mbl_wash_pool.py 保留）──
# ── 启动判据①：洗盘后企稳（唯一保留判据；只用历史 bar，无前视）──
MBL_WASH_T2_MAX_PCT = -7.0  # T-2 涨幅 ≤ 此值（先杀后拉）
MBL_WASH_T1_MIN_PCT = -8.0  # T-1 跌幅 > 此值（排除连续杀跌，非跌停级）
MBL_WASH_T1_MAX_PCT = 5.0  # T-1 涨幅 ≤ 此值（排除昨日已拉升：T-1≥+5% 晋级率 25%≈基准）
# 判据①适用形态（2026-12-03 实盘复盘后收窄 → 2026-12-15 改为准入域）：
#   B 涨停后回调 47.8% / C 深度调整 41.5%（分支基准 23.1%）；A 30.2%、E 0%。
MBL_WASH_FORMS = ("B", "C")

# ── 洗盘池候选 ──
MBL_WASH_POOL_MAX = 160  # 旧洗盘池单轮上限（已停用；研究脚本保留）

# ── 旧多源观察参数（2026-12-16；2026-12-24 四源停用，仅研究脚本保留）──
MBL_CROSSSECTION_MAX = 160  # 旧横截面源截断上限（已停用）

# 主力净额（东财 f62）只作画像展示：2026-12-16 用户决策移除准入资金门槛，
# 画像池候选不再因净额不足或快照缺失被剔除。

# ── 人气画像（2026-12-17 用户决策：只展示，不设准入闸）──
# 启动画像池找的是「T-1 结构成立、今日阶段待判定」。下列字段只补画像，
# 供人工/AI 自行判断热度；先积累分布，之后再决定是否设阈值。
MBL_HEAT_DAYS = 5  # 上榜/涨停回看交易日数
MBL_HEAT_LIMIT_UP_PCT = 9.8  # 主板日线涨幅达到该值记为一次涨停（ST 已被判据剔除）

# ── 资金异动（2026-12-17 用户决策：相邻 f62 快照增量）──
# 当日累计净额按轮刷新（f62 TTL 约 300s）；本轮增量 ≥ 阈值即报异动。
# 3000 万沿用此前资金门槛的量级，此处是**告警阈值**，不剔除候选。
MBL_FLOW_SURGE_MIN = 30_000_000.0
MBL_FLOW_SURGE_FRESH_SEC = 300  # 近 N 秒内触发的异动才占展示前排/异动段（历史异动留在画像文本）

# ── 观察存档（m033）──
# 面板每轮整份覆盖；AI（`--source mbl`）按 `last_seen` 取存档最近一轮，
# 字段与终端相同。只服务观察（AI 读 + 离线回看），不进 recommendations / 飞书 / 排序。
MBL_PERSIST = os.environ.get("RTS_MB_PERSIST", "1") != "0"  # 观察存档开关（0=不写库）
MBL_KEEP_DAYS = 60  # 存档按天保留最近 N 天

# ── 阶段划分（展示层）：首板/连板/拉升/待启动 ──
MBL_STARTED_MIN_PCT = 5.0  # 今日涨幅 ≥ 此值且未涨停 ⇒ 拉升
MBL_STAGE_PENDING = "待启动"
MBL_STAGE_STARTED = "已启动"  # 旧常量（兼容旧测试/脚本）
MBL_STAGE_FIRST_BOARD = "首板"
MBL_STAGE_LIANBAN = "连板"
MBL_STAGE_RISING = "拉升"
MBL_STAGE_UNREADY = "行情未就绪"

# ── 旧涨停池候选源（`mbl_universe.py`，四源之一，2026-12-24 已退出生产路径）──
MBL_UNIVERSE_DAYS = int(os.environ.get("RTS_MB_UNIVERSE_DAYS", "5"))
MBL_UNIVERSE_MAX_LIANBAN = 1  # >1（连板）已启动，无「启动点」意义
MBL_UNIVERSE_RETRY_SEC = 600  # 池取数失败后的重试间隔

__all__ = [
    "MBL_ENABLED",
    "MBL_TOP_N",
    "MBL_RULE_VERSION",
    "MBL_KLINE_DAYS",
    "MBL_FORM_ZT_PCT",
    "MBL_LIMIT_PCT",
    "MBL_FORM_HIGH_DIST",
    "MBL_FORM_MA20",
    "MBL_FORM_PULLBACK_DIST",
    "MBL_FORM_PIERCE_RATIO",
    "MBL_FORM_ZT_LOOKBACK",
    "MBL_FORM_ZT_COUNT",
    "MBL_PROFILE_RET20_MIN",
    "MBL_PROFILE_MA20_DEV_MIN",
    "MBL_PROFILE_FORMS",
    "MBL_PROFILE_MIN_BARS",
    "MBL_PROFILE_ZT_LOOKBACK",
    "MBL_ACTIVE_PER_LIST",
    "MBL_DISPLAY_MAX_PCT",
    "MBL_DISPLAY_MAX_RET20",
    "MBL_DISPLAY_MAX_MA20_DEV",
    "MBL_DISPLAY_MIN_MAIN_NET",
    "MBL_DISPLAY_MAX_ZT20",
    "MBL_DISPLAY_MAX_RET5",
    "MBL_DISPLAY_MAX_PREV_LIANBAN",
    "MBL_DISPLAY_MAX_VOL_RATIO",
    "MBL_DISPLAY_MAX_TURNOVER",
    "MBL_LIVE_QUOTE_MAX",
    "MBL_WASH_T2_MAX_PCT",
    "MBL_WASH_T1_MIN_PCT",
    "MBL_WASH_T1_MAX_PCT",
    "MBL_WASH_FORMS",
    "MBL_WASH_POOL_MAX",
    "MBL_CROSSSECTION_MAX",
    "MBL_HEAT_DAYS",
    "MBL_HEAT_LIMIT_UP_PCT",
    "MBL_FLOW_SURGE_MIN",
    "MBL_FLOW_SURGE_FRESH_SEC",
    "MBL_PERSIST",
    "MBL_KEEP_DAYS",
    "MBL_STARTED_MIN_PCT",
    "MBL_STAGE_PENDING",
    "MBL_STAGE_STARTED",
    "MBL_STAGE_FIRST_BOARD",
    "MBL_STAGE_LIANBAN",
    "MBL_STAGE_RISING",
    "MBL_STAGE_UNREADY",
    "MBL_UNIVERSE_DAYS",
    "MBL_UNIVERSE_MAX_LIANBAN",
    "MBL_UNIVERSE_RETRY_SEC",
]
