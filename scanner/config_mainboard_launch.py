# scanner/config_mainboard_launch.py — 主板连扳「启动点」观察区配置
#
# 样本域：**主板涨停池**里的近 N 日首板票（`mbl_universe.py`；池未就绪才退回飙升榜主板票）。
# ⚠ 2026-12-14 换代理由：飙升榜按「排名跃升」上榜，而判据①要「洗盘后企稳·今日未拉升」的票
#   ⇒ 那种票排名没动、永远上不了榜，滞后是结构性的（详见 scanner/mbl_universe.py docstring）。
#   仍不扩全市场取数域（不做主板全量横截面扫描）。
# 纯展示观察层：不进信号/推荐/飞书，不读 next_day_pct。
#
# ── 口径演进（2026-12，实证依据 docs/research/mbl-launch-startup-2026-12.md）──
# 初版规则按**常山北明一只票**总结（强启动日 → 高位分歧 → 假破位不破强日收盘 →
# 当日反包站回）。全市场 2920 样本（605 正 / 2315 对照，雪球日线收盘价自算涨停）
# 实测：该形态只覆盖 **4.8%** 的连板启动点，命中区晋级率 27.6% ≈ 基准 20.7%
# ⇒ 几乎无区分力；且命中的 29 只全落在「平淡突破」类，连自己的形态都没抓到。
#
# 实证结论（全样本 Mann-Whitney 检验中**唯一显著**的特征，p=0.0001）：
#   **T-2 涨幅 ≤ -7%**（先杀后拉/洗盘）—— 后续由 MBL_WASH_T2_MAX_PCT 承担。
# 配套 MBL_WASH_T1_MIN_PCT 排除「连续杀跌」（大盘暴跌日普跌会被误判成个股洗盘）。
# 全样本提升 1.89x，样本外 1.73x，bootstrap 95% CI [1.60x, 2.21x]。
#
# ⚠ 已知限制（写在这里以免被当成「次日会涨」的信号）：
#   该判据**依赖「洗盘后反包」市场生态**。剔除 11 月后提升度只剩 0.87x；
#   常态市场（首板池里 T-2 大跌占比 <5%）命中率约 12%，低于基准。
#   它衡量的是**晋级概率**（次日继续涨停），不是次日涨幅 —— 命中样本里
#   约 61% 的票次日**不**晋级。

import os

MBL_ENABLED = os.environ.get("RTS_MB_LAUNCH", "1") != "0"
MBL_TOP_N = 5

# ── 形态识别（互斥标签，纯展示，不过滤）──
# 阈值来自实证形态分布（见报告 §三）。改动前请先跑 scripts/mbl_features_full.py
# 复核分布是否漂移。
MBL_KLINE_DAYS = 30        # 需覆盖 MA20 与近 10 日高点（初版 14 不够）
MBL_FORM_ZT_PCT = 9.8      # 「涨停」判定阈值（主板 10%；实证报告 §八.1：雪球 pct≥ 9.8）
MBL_KLINE_WORKERS = 6      # 首轮 K 线并发上限（与 market_extra 同量级）；缓存命中后零请求

# ── 观察存档（m033）──
# 为什么需要落库（2026-12-12）：面板每轮整份覆盖 ⇒「今日进入过启动点」的票收盘后
# 不可得；AI 分析（`python -m scanner.ai_digest --source mbl`）要的正是**今日累计**。
# 边界不变：只服务观察（AI 读 + 离线回看），不进 recommendations / 飞书 / 排序 / 过门。
MBL_PERSIST = os.environ.get("RTS_MB_PERSIST", "1") != "0"  # 观察存档开关（0=不写库）
MBL_KEEP_DAYS = 60        # 存档按天保留最近 N 天（与 CS_KEEP_DAYS 同款淘汰语义）

# ── 候选来源：主板涨停池（2026-12-14，替代飙升榜为主源）──
# 为什么换：飙升榜按「排名跃升」上榜，而判据①要的是「洗盘后企稳、今日**未拉升**」——
# 那种票排名还没动，**不可能上榜**；等它上飙升榜通常已拉升 1~2 天（滞后是结构性的）。
# 而本模块的实证样本本来就取「首板池」（见上方洗盘判据注释）⇒ 口径本就错配。
# 新口径：近 N 日涨停池里的**主板首板**票 = 「近期有涨停基因且尚未连板」，
# 再叠判据①（这两天被洗 + 今日企稳）= 拉升前的启动点。数据源 THS 涨停池（日频，
# 1 次/日 ≈ 1.8s，**后台预热**，盘中不阻塞首屏），日线走本地 `daily_kline`（离线补）。
MBL_UNIVERSE_DAYS = int(os.environ.get("RTS_MB_UNIVERSE_DAYS", "5"))
MBL_UNIVERSE_MAX_LIANBAN = 1   # >1（连板）已启动，无「启动点」意义
MBL_UNIVERSE_RETRY_SEC = 600   # 池取数失败后的重试间隔（别每轮重拉 5 次历史池）
MBL_POOL_CHECK_MAX = 160       # 单轮最多核对的池内票数（按最近涨停日新→旧、封单额降序）

# ── 候选源：洗盘池（2026-12-15，替代涨停池为首选）──
# 为什么换：判据①（洗盘后企稳）的实证样本里，命中日（T-1 企稳日）当日涨幅中位 -1.06%、
#   97% <5%、0% 涨停，涨停发生在**次日 T0** —— 它本就是「涨停前一日」的信号。
#   而涨停池只收「已经涨停过」的票，判据①的目标票在涨停前从未涨停、进不了池 ⇒ 结构性排除，
#   「待启动」档因此长期为 0。洗盘池直接从本地 `daily_kline` 筛 T-2/T-1 满足判据①的主板票，
#   盘中只查这批票的实时快照（零新增网络请求）。
# 数据源：本地库需先由 `scripts/mbl_backfill_pool.py --all` 盘后/启动补数（THS，全主板 ~3193 只）。
MBL_WASH_POOL = os.environ.get("RTS_MB_WASH_POOL", "1") != "0"  # 洗盘池首选开关（0=退回涨停池）
MBL_WASH_POOL_MAX = 160        # 洗盘池单轮最多核对的票数（与涨停池上限同量级）
MBL_WASH_POOL_MAX_AGE = 1      # 只允许最近 N 个交易日内的洗盘信号（防陈旧信号）
MBL_LOCAL_KLINE_FIRST = 1      # 本地 `daily_kline` 优先（离线补过就零网络）
MBL_NET_KLINE_MAX = 20         # 本地缺 K 线时单轮允许联网补的只数（防 160 票打爆雪球）
MBL_FORM_HIGH_DIST = -12.0  # 距 10 日收盘高点 ≤ 此值 ⇒ 「深度调整后启动」
MBL_FORM_MA20 = -8.0        # 收盘价相对 MA20 ≤ 此值 ⇒ 「均线下方蓄势」
MBL_FORM_PULLBACK_DIST = -5.0  # 距 10 日高点 ≤ 此值 ⇒ 「高位回调后启动」
MBL_FORM_PIERCE_RATIO = 0.97   # 假破位：低点破前收后，收盘须回到前收×此值以上
MBL_FORM_ZT_LOOKBACK = 10   # 统计近 N 日涨停次数（间隔式涨停判定）
MBL_FORM_ZT_COUNT = 2       # 近 N 日涨停 ≥ 此值 ⇒ 「间隔式启动」

# ── 启动判据：洗盘后企稳（实证唯一稳健特征）──
MBL_WASH_T2_MAX_PCT = -7.0   # T-2 涨幅 ≤ 此值（先杀后拉）
MBL_WASH_T1_MIN_PCT = -8.0   # T-1 跌幅 > 此值（排除连续杀跌，非跌停级）
MBL_WASH_LOOKBACK = 3        # 需要 T-1/T-2 两根 bar

# 判据①的**适用形态**（2026-12-03 实盘复盘后收窄）。
# 实测分形态的命中晋级率（全样本 2920）：
#   B 涨停后回调 46 命中 / 47.8%（分支基准 23.1%）⇒ 2.07x
#   C 深度调整  106 命中 / 41.5%（分支基准 23.1%）⇒ 1.80x
#   A 间隔式     43 命中 / 30.2%（分支基准 20.4%）⇒ 1.48x
#   E 假破位反包  5 命中 /  0.0%（分支基准 20.2%）⇒ 0.00x  ← 基本不适用
# 只留 B/C：全样本 2.10x（原 1.89x），样本外 2.00x（原 1.88x），
# bootstrap CI [1.65, 2.37]（原 [1.59, 2.20]）⇒ 样本外仍成立，不是过拟合。
# ⚠ 代价：丢掉 A 类的 13 个晋级样本（召回 13.1% → 10.9%）。
# ⚠ 实证口径为「T0 首板日收盘 → 次日晋级」，生产是盘中实时跑 ⇒ 盘中口径
#   **未验证**（见 docs/research/mbl-launch-startup-2026-12.md §八）。
MBL_WASH_FORMS = ("B", "C")

# ── 阶段划分：待启动（结构成立·今日未拉升） vs 已启动（今日已拉升·确认）──
# 判据①（洗盘后企稳）**不看当日涨跌幅** ⇒ 今日拉升前就能命中 ⇒ 属「待启动」。
# 判据②（反包启动）要求当日涨幅≥MBL_CURRENT_MIN_PCT ⇒ 当日已拉升 ⇒ 属「已启动」。
# 两者语义不同、用途不同（进场时机 vs 结果确认），终端与面板必须分开显示。
MBL_STARTED_MIN_PCT = 5.0   # 当日涨幅 ≥ 此值 ⇒ 已启动（确认）
MBL_STAGE_PENDING = "待启动"
MBL_STAGE_STARTED = "已启动"

# ── 常山北明式反包（初版规则，保留为「假破位反包」类的子形态）──
MBL_STRONG_MIN_PCT = 9.5
MBL_SHAKEOUT_MAX_PCT = -5.0
MBL_HOLD_RATIO = 0.95
MBL_CURRENT_MIN_PCT = 5.0
MBL_CURRENT_MIN_MAIN_NET = 0.0

__all__ = [
    "MBL_ENABLED",
    "MBL_TOP_N",
    "MBL_KLINE_DAYS",
    "MBL_FORM_ZT_PCT",
    "MBL_KLINE_WORKERS",
    "MBL_PERSIST",
    "MBL_KEEP_DAYS",
    "MBL_UNIVERSE_DAYS",
    "MBL_UNIVERSE_MAX_LIANBAN",
    "MBL_UNIVERSE_RETRY_SEC",
    "MBL_POOL_CHECK_MAX",
    "MBL_WASH_POOL",
    "MBL_WASH_POOL_MAX",
    "MBL_WASH_POOL_MAX_AGE",
    "MBL_LOCAL_KLINE_FIRST",
    "MBL_NET_KLINE_MAX",
    "MBL_FORM_HIGH_DIST",
    "MBL_FORM_MA20",
    "MBL_FORM_PULLBACK_DIST",
    "MBL_FORM_PIERCE_RATIO",
    "MBL_FORM_ZT_LOOKBACK",
    "MBL_FORM_ZT_COUNT",
    "MBL_WASH_T2_MAX_PCT",
    "MBL_WASH_T1_MIN_PCT",
    "MBL_WASH_LOOKBACK",
    "MBL_WASH_FORMS",
    "MBL_STARTED_MIN_PCT",
    "MBL_STAGE_PENDING",
    "MBL_STAGE_STARTED",
    "MBL_STRONG_MIN_PCT",
    "MBL_SHAKEOUT_MAX_PCT",
    "MBL_HOLD_RATIO",
    "MBL_CURRENT_MIN_PCT",
    "MBL_CURRENT_MIN_MAIN_NET",
]
