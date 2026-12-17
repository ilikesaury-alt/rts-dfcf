# scanner/config_mainboard_launch.py — 主板连扳「启动点」观察区配置
#
# 候选：四源并列（2026-12-16 用户决策）—— 洗盘池 / 飙升榜 / 涨停池 / 横截面，
# 各过同一套判据（mbl_rules.setup_evidence）后合并去重、互不排名、行尾标来源。
# 洗盘池（`mbl_wash_pool`）：本地 `daily_kline` 全主板筛「T-2 大跌 + T-1 企稳未拉升
# + 形态 B/C」，盘前可得、盘中零网络；其余三源（飙升榜当轮传入 / THS 首板池预热 /
# 本地 `crosssection_signal`）未就绪各自 stale 留痕，不换口径。见 docs/research/mbl-launch-startup-2026-12.md。
# 纯展示观察层：不进信号/推荐/飞书，不读 next_day_pct。
#
# ── 口径演进（2026-12，实证依据 docs/research/mbl-launch-startup-2026-12.md）──
# 初版规则按常山北明一只票总结（强启动日 → 高位分歧 → 假破位不破强日收盘 → 当日反包），
# 全市场 2920 样本实测覆盖率 4.8%、命中区晋级率 27.6% ≈ 基准 20.7% ⇒ 已删除（判据②）。
# 实证唯一显著特征（Mann-Whitney p=0.0001）：T-2 涨幅 ≤ -7%（先杀后拉/洗盘）。
# 判据①：T-2 ≤ -7% 且 -8% < T-1 ≤ +5%（排除连续杀跌与昨日已拉升）；形态仅 B/C。
# 全样本提升 1.89x，B/C 收窄后 2.10x、样本外 2.00x，bootstrap CI [1.65, 2.37]。
# 2026-12-15 本地 40 样本日复核：洗盘池 B/C 44 只/天，当日涨停率 8.42%（全主板基准 2.08%），
# 涨停后次日晋级率 40.94%（基准 24.42%）。
# 2026-12-15 曾收敛为洗盘池单源（飙升榜结构滞后、涨停池晋级≈基准）；2026-12-16
# 用户决策恢复四源并列（扩大召回，互不排名），洗盘池仍为唯一本地零网络源。
#
# ⚠ 已知限制：判据依赖「洗盘后反包」市场生态（剔除 11 月后提升度 0.87x）；
#   衡量的是晋级概率（命中样本约 61% 次日不晋级）；盘中执行口径未验证。

import os

MBL_ENABLED = os.environ.get("RTS_MB_LAUNCH", "1") != "0"
MBL_TOP_N = 5
MBL_RULE_VERSION = "2026-12-15.1"

# ── 形态识别（互斥标签；形态决定准入，字母仅展示）──
# 阈值来自实证形态分布（见报告 §三）。改动前请先跑 scripts/mbl_features_full.py 复核。
MBL_KLINE_DAYS = 30  # 需覆盖 MA20 与近 10 日高点
MBL_FORM_ZT_PCT = 9.8  # 「涨停」判定阈值（主板 10%；雪球/THS pct≥9.8）
MBL_FORM_HIGH_DIST = -12.0  # 距 10 日收盘高点 ≤ 此值 ⇒ 「深度调整后启动」
MBL_FORM_MA20 = -8.0  # 收盘价相对 MA20 ≤ 此值 ⇒ 「均线下方蓄势」
MBL_FORM_PULLBACK_DIST = -5.0  # 距 10 日高点 ≤ 此值 ⇒ 「高位回调后启动」
MBL_FORM_PIERCE_RATIO = 0.97  # 假破位：低点破前收后，收盘须回到前收×此值以上
MBL_FORM_ZT_LOOKBACK = 10  # 统计近 N 日涨停次数（间隔式涨停判定）
MBL_FORM_ZT_COUNT = 2  # 近 N 日涨停 ≥ 此值 ⇒ 「间隔式启动」

# ── 启动判据①：洗盘后企稳（唯一保留判据；只用历史 bar，无前视）──
MBL_WASH_T2_MAX_PCT = -7.0  # T-2 涨幅 ≤ 此值（先杀后拉）
MBL_WASH_T1_MIN_PCT = -8.0  # T-1 跌幅 > 此值（排除连续杀跌，非跌停级）
MBL_WASH_T1_MAX_PCT = 5.0  # T-1 涨幅 ≤ 此值（排除昨日已拉升：T-1≥+5% 晋级率 25%≈基准）
# 判据①适用形态（2026-12-03 实盘复盘后收窄 → 2026-12-15 改为准入域）：
#   B 涨停后回调 47.8% / C 深度调整 41.5%（分支基准 23.1%）；A 30.2%、E 0%。
MBL_WASH_FORMS = ("B", "C")

# ── 洗盘池候选 ──
MBL_WASH_POOL_MAX = 160  # 单轮最多核对票数（按洗盘深度排序截断，块头报截断数）

# ── 多源观察（2026-12-16 用户决策）──
# 四个候选源各过同一套判据（mbl_rules），按源分节展示、互不排名。
MBL_CROSSSECTION_MAX = 160  # 横截面源单轮最多核对票数（按 persist 降序截断）

# 主力净额（东财 f62）只作画像展示：2026-12-16 用户决策移除准入资金门槛，
# 洗盘池候选不再因净额不足或快照缺失被剔除。

# ── 人气画像（2026-12-17 用户决策：只展示，不设准入闸）──
# 洗盘判据找的是「启动前、今日未拉升」，天然低人气。下列字段只补画像，
# 供人工/AI 自行判断热度；先积累分布，之后再决定是否设阈值。
MBL_HEAT_DAYS = 5  # 上榜/涨停回看交易日数
MBL_HEAT_LIMIT_UP_PCT = 9.8  # 主板日线涨幅达到该值记为一次涨停（ST 已被判据剔除）

# ── 资金异动（2026-12-17 用户决策：相邻 f62 快照增量）──
# 当日累计净额按轮刷新（f62 TTL 约 300s）；本轮增量 ≥ 阈值即报异动。
# 3000 万沿用此前资金门槛的量级，此处是**告警阈值**，不剔除候选。
MBL_FLOW_SURGE_MIN = 30_000_000.0

# ── 观察存档（m033）──
# 面板每轮整份覆盖；AI（`--source mbl`）按 `last_seen` 取存档最近一轮，
# 字段与终端相同。只服务观察（AI 读 + 离线回看），不进 recommendations / 飞书 / 排序。
MBL_PERSIST = os.environ.get("RTS_MB_PERSIST", "1") != "0"  # 观察存档开关（0=不写库）
MBL_KEEP_DAYS = 60  # 存档按天保留最近 N 天

# ── 阶段划分（展示层）：待启动=今日涨幅 < 阈值；已启动=≥ 阈值 ──
MBL_STARTED_MIN_PCT = 5.0
MBL_STAGE_PENDING = "待启动"
MBL_STAGE_STARTED = "已启动"

# ── 涨停池候选源（`mbl_universe.py`，四源之一；后台预热 THS 近 N 日首板池）──
MBL_UNIVERSE_DAYS = int(os.environ.get("RTS_MB_UNIVERSE_DAYS", "5"))
MBL_UNIVERSE_MAX_LIANBAN = 1  # >1（连板）已启动，无「启动点」意义
MBL_UNIVERSE_RETRY_SEC = 600  # 池取数失败后的重试间隔

__all__ = [
    "MBL_ENABLED",
    "MBL_TOP_N",
    "MBL_RULE_VERSION",
    "MBL_KLINE_DAYS",
    "MBL_FORM_ZT_PCT",
    "MBL_FORM_HIGH_DIST",
    "MBL_FORM_MA20",
    "MBL_FORM_PULLBACK_DIST",
    "MBL_FORM_PIERCE_RATIO",
    "MBL_FORM_ZT_LOOKBACK",
    "MBL_FORM_ZT_COUNT",
    "MBL_WASH_T2_MAX_PCT",
    "MBL_WASH_T1_MIN_PCT",
    "MBL_WASH_T1_MAX_PCT",
    "MBL_WASH_FORMS",
    "MBL_WASH_POOL_MAX",
    "MBL_CROSSSECTION_MAX",
    "MBL_HEAT_DAYS",
    "MBL_HEAT_LIMIT_UP_PCT",
    "MBL_FLOW_SURGE_MIN",
    "MBL_PERSIST",
    "MBL_KEEP_DAYS",
    "MBL_STARTED_MIN_PCT",
    "MBL_STAGE_PENDING",
    "MBL_STAGE_STARTED",
    "MBL_UNIVERSE_DAYS",
    "MBL_UNIVERSE_MAX_LIANBAN",
    "MBL_UNIVERSE_RETRY_SEC",
]
