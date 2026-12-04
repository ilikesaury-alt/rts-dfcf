# scanner/config_scoring.py — 评分/打分阈值与交叉验证权重（原 config.py 的一部分）
# 2026-09-13 从 config.py 拆出。定义集中在此，由 scanner/config.py 统一 re-export，
# 保持 `from scanner.config import ...` 导入路径不变。

# Vol-rank combo scoring thresholds
VOL_RANK_VOL_THRESHOLD = 1.5
VOL_RANK_STRONG_RC = 2000
VOL_RANK_MEDIUM_RC = 1000
VOL_RANK_WEAK_RC = 500
VOL_RANK_STRONG_PTS = 15
VOL_RANK_MEDIUM_PTS = 12
VOL_RANK_WEAK_PTS = 8

# Peak volume ratio thresholds (current / max volume in lookback window)
VOL_PEAK_LOOKBACK = 20
VOL_PEAK_MOMENTUM_WARN = 0.5  # volume < 50% of peak → momentum exhaustion
VOL_PEAK_NEW_FACE_MIN = 0.3  # volume < 30% of peak → insufficient reversal volume

# Peak volume ratio scoring (analysis.py hardcoded values migrated)
VOL_PEAK_NEW_FACE_PENALTY = -5  # new_face vol_peak < threshold → penalty
VOL_PEAK_MOMENTUM_PENALTY = -8  # momentum vol_peak < threshold → penalty

# Analysis.py thresholds — previously hardcoded in analysis.py, centralized for tuning
# Weak-form filter thresholds
WEAK_FORM_MIN_DOWN_DAYS = 3
WEAK_FORM_MAX_ACCUM = 5
WEAK_FORM_MIN_ACCUM = -5
WEAK_FORM_MAX_TODAY_PCT = 3
WEAK_FORM_CRASH_THRESHOLD = -10

# Gap-up thresholds
GAP_UP_STRONG = 2.0
GAP_UP_MEDIUM = 1.0
GAP_UP_WEAK = 0.5
GAP_UP_STRONG_PTS = 8
GAP_UP_MEDIUM_PTS = 5
GAP_UP_WEAK_PTS = 3

# Bottom confirmation thresholds
BOTTOM_MAX_LOSS = -3.0
BOTTOM_VOL_SURGE = 1.5
BOTTOM_NEAR_LOW_PCT = 0.08

# Crash detection thresholds
CRASH_THRESHOLD = -12.0
RECENT_2_RETURN_THRESHOLD = -3.0
NO_CRASH_SAFE_BONUS = 8  # 拆分自 no_crash：无 crash day 基础安全分
RECENT_2D_BONUS = 5  # 拆分自 no_crash：近2日不差附加分
MOMENTUM_VOL_HEALTHY_MIN = 0.7
MOMENTUM_VOL_HEALTHY_MAX = 2.0

# MA alignment scoring
# 2026-08-29：这三个常量此前在 features.py 里被复制成一份私有副本（注释写"避免循环
# 导入"，实测不成立——holidays/weights/indicators 均无任何 scanner 内部导入，
# features → config 无环）。现改回单一来源：features.py 从此处 import。
MA_BULL_3_TIER_SCORE = 6  # MA5 > MA10 > MA20（完全多头排列）
MA_BULL_2_TIER_SCORE = 3  # MA5 > MA10（部分多头）
MA_BEAR_SCORE = -3  # MA5 <= MA10（空头排列）

# List momentum scoring (consecutive surge list appearances + rank trajectory)
LIST_STREAK_BONUS_2 = 3
LIST_STREAK_BONUS_3 = 5
LIST_STREAK_BONUS_5 = 6
TOP40_THRESHOLD = 40
TOP40_BONUS = 3
TOP40_ADVANCE_PER_10 = 2
TOP20_EXTRA = 2

# ── momentum "首次启动" 子模式 ──
# 目标：今日 4-6%（下限3.5%）放量启动 + 累计涨幅尚低（0~7%）的票，
# 提前 1-2 天进 momentum 池，不必等涨到 6-10% 才上榜。
# 数据：momentum 4-6% 带 cum2d +6.56% / cum3d +9.46%, 胜率 49%；2-4% 全策略负收益为噪音。
MOMENTUM_LAUNCH_ACCUM_MIN = 0.0
MOMENTUM_LAUNCH_ACCUM_MAX = 7.0
MOMENTUM_LAUNCH_TODAY_MIN = 3.5
MOMENTUM_LAUNCH_TODAY_MAX = 8.0
MOMENTUM_LAUNCH_VOL = 1.5  # 放量启动门槛（压掉缩量假阳）
MOMENTUM_LAUNCH_WORD = "启动首日"

# 超短末周期（鱼尾段）超买防护：validator 单点判断阈值。
# 20日涨幅阈值复用 PULLBACK_20D_GAIN_EXTREME（超买判定常量，与 pullback 策略本身无关）。
# 惩罚已移除：超买时仅靠 validator passed 门禁否决 + enhancer 标记，不再做 score 压制。
# 2026-07-28 收紧：原 BOLL=1.0 / KDJ=105 在强势股主升浪中几乎必中（健康强趋势 J 常 90~115，
# 单日大涨即破上轨），导致"超买"标签沦为废话、短炒票全民告警。改为仅"极端超买"才触发：
#   - BOLL %B > 1.10：明显脱离上轨（而非刚触碰）
#   - KDJ J > 115：超过健康强趋势上限（90~115）
# 20日涨幅>60% 维持（genuinely 过热），三项仍任一即判（否决用，宁可漏放不可误杀主升浪）。
ST_OVERBOUGHT_BOLL = 1.10  # BOLL %B > 此值 = 明显破上轨（极端高位）
ST_OVERBOUGHT_KDJ = 115  # KDJ J > 此值 = 极端超买（健康强趋势 J 常 90~115，旧 105 误伤）

# ── rebound 交叉验证常量 ──
V_RB_OVERSOLD_STRONG = 8  # RSI<30 + KDJ J<0 / MACD翻红 ≥2 命中
V_RB_OVERSOLD_PARTIAL = 4  # 仅1命中
V_RB_VOL_SURGE = 6  # 量比≥2.0 放量企稳
V_RB_VOL_HEALTHY = 4  # 量比1.0~2.0 正常企稳
V_RB_VOL_LOW = -3  # 量比<1.0 缩量企稳不可信
V_RB_SECTOR_ACTIVE = 4  # 同板块≥3只 板块共振
V_RB_SECTOR_MOD = 2  # 同板块=2只 板块温和共振
V_RB_PATTERN_STRONG = 6  # 暴跌后阳包阴（强反转信号）
V_RB_PATTERN_HAMMER = 4  # 锤子线（低位承接）
V_RB_PATTERN_3BULL = 3  # 3连阳企稳

# Bonus constants
FIRST_TODAY_BONUS = 3
FIRST_BREAKOUT_BONUS = 8
FIRST_BREAKOUT_RANK_CHANGE = 500
FIRST_BREAKOUT_VOL_RATIO = 1.15

LIVE_VOL_BONUS = 3
LIVE_VOL_RATIO_THRESHOLD = 1.3

TURNOVER_BONUS_MODERATE = 3
TURNOVER_BONUS_HEALTHY = 5
TURNOVER_BONUS_PENALTY = -3
TURNOVER_HIGH = 20
TURNOVER_MEDIUM = 10
TURNOVER_LOW = 5

SECTOR_CLUSTER_BONUS_5 = 8
SECTOR_CLUSTER_BONUS_4 = 6
SECTOR_CLUSTER_BONUS_3 = 4
SECTOR_CLUSTER_BONUS_2 = 2

MARKET_ENV_STRONG = 2
MARKET_ENV_WEAK = -2
MARKET_STRONG_THRESHOLD = 0.5
MARKET_WEAK_THRESHOLD = -1.0

# Sentiment cycle thresholds
SENTIMENT_BOILING = 5
SENTIMENT_WARM = 2
SENTIMENT_COOL = -2
SENTIMENT_FROZEN = -5
SENTIMENT_AVG_TOP10_BOILING = 6.5
SENTIMENT_PCT_GT5_BOILING = 0.30
SENTIMENT_AVG_TOP10_WARM = 4.0
SENTIMENT_PCT_GT5_WARM = 0.15
SENTIMENT_AVG_TOP10_COOL = 1.0
SENTIMENT_PCT_GT5_COOL = 0.05

# Market cap bonus (enhancer)
MCAP_BONUS_SMALL = 3
MCAP_BONUS_MID = 1
MCAP_SMALL_THRESHOLD = 100  # 亿，≤此值 → 小市值加分
MCAP_MID_THRESHOLD = 300  # 亿，≤此值且 > 小市值 → 中等市值加分

# RPS bonus
RPS_BONUS_HIGH = 4
RPS_BONUS_MEDIUM = 2
RPS_BONUS_LOW = -3
RPS_PCTILE_HIGH = 80
RPS_PCTILE_MEDIUM = 60
RPS_PCTILE_LOW = 30

# K-line fetch configuration
KLINE_FETCH_DAYS = 45  # Number of days to fetch from API
KLINE_MIN_LENGTH = 32  # Minimum kline bars required for analysis

# ── 长跑健壮性：内存缓存上限 ──
# 按 symbol 累积的进程内缓存超过该条数时淘汰最旧条目，防止数周运行后内存缓慢膨胀。
# 2000 条远超 A 股活跃标的数量（飙升榜 100 只 + 候选池），正常不会触发淘汰。
CACHE_MAX_ENTRIES = 2000

# Fatigue detection for multi-day list appearances
FATIGUE_PRICE_WARN_ACCUM = 8  # 5-day accum below this after 3+ days → price fatigue
FATIGUE_VOL_WARN_RATIO = 1.0  # vol_ratio below this → volume fatigue
FATIGUE_STREAK_MIN = 3  # minimum streak before fatigue applies
FATIGUE_PENALTY_PER_DAY = -3  # penalty per streak day when fatigued
FATIGUE_PENALTY_CAP = -15  # max fatigue penalty
FATIGUE_ACCELERATE_PCT = 3  # today pct above this + healthy vol → acceleration bonus
FATIGUE_ACCELERATE_BONUS_PER_DAY = 2  # bonus per streak day when accelerating
FATIGUE_ACCELERATE_BONUS_CAP = 15  # max acceleration bonus（与 FATIGUE_PENALTY_CAP 对称）

# 辨识度标签 — 反复上榜
PROMINENCE_LOOKBACK_DAYS = 5  # 回溯 N 个交易日
PROMINENCE_REPEAT_THRESHOLD = 3  # 出现 ≥ N 天 → "↻"
PROMINENCE_MAX_AVG_RANK = 70  # 近 N 日平均排名 ≤ 此值

# == Cross-validation weights ==
# New face
V_NF_CONVERGE_STRONG = 13
V_NF_CONVERGE_PARTIAL = 8
V_NF_SECTOR_STRONG = 8
V_NF_SECTOR_MOD = 5
V_NF_SECTOR_WEAK = 0

# Momentum
V_MO_MA_FULL = 6
V_MO_MA_PARTIAL = 3
V_MO_MA_NONE = -5
V_MO_DIVERGENCE_NONE = 0
V_MO_DIVERGENCE_BEAR = -10
V_MO_VOL_UP = 8
V_MO_VOL_STABLE = 5
V_MO_VOL_SPIKE = -5

# New face — added in P0
V_NF_DIVERGENCE_BULL = 8
V_NF_VOLUME_CONFIRM = 5

# Short term
V_ST_VOL_HEALTHY = 8
V_ST_VOL_SURGE = 12
V_ST_SECTOR_HOT = 10
V_ST_SECTOR_WARM = 5
V_ST_SECTOR_COLD = 0
V_ST_RANK_TOP10 = 8
V_ST_RANK_TOP20 = 5
V_ST_RANK_TOP30 = 2
# rank>30（后排/边际上榜）惩罚。2026-08-14 校准：short_term 去重 218 条中
# rank>30 桶 141 条 next_day -0.71%/胜率43% vs rank≤30 77 条 +1.06%/胜率57%
# （cum_3d +0.67% vs +2.65%）——65% 的 short_term 都在后排，不能硬砍只能降分。
V_ST_RANK_LOW = -8
V_ST_MA_SUPPORT = 5
V_ST_MA_BROKEN = -5

# 超买判定 20 日涨幅阈值（validator._is_overbought 使用；pullback 下线后仅此一处消费）
PULLBACK_20D_GAIN_EXTREME = 60  # 20-day gain > 60% → extreme (overbought)

# ── 次日大涨候选独立区（display-only，2026-08-10）──
# 依据 scanner.nextday_attribution（去重 1006 条，next_day≥7% hit 10.2%）：
#   - 涨幅带甜蜜区：推荐时刻盘中涨幅 <2%（低吸潜伏 hit 11.7%/13.2%）与 4~8%
#     （中段启动 hit 11.8%）；2~4% 是死区（6.2%）、8~10% 是陷阱（7.5%，平均 -1.42%）。
#   - score 低分反指（<30 桶 hit 16.7% vs 70-90 桶 7.4%）。
#   - short_term 超买是死亡信号（hit 5% vs 非超买 10.5%）。
# 本区只筛出"形态符合次日大涨画像"的票：综合排序行尾 🎯 标记 + 档位置顶（display._sort_tier 档0，
# 2026-08-12 与辨识度一起置顶），不改 score / 不落库。
NEXTDAY_SPIKE_SWEET_MIN = 0.0  # 低吸潜伏带下限（推荐时刻盘中涨幅）
NEXTDAY_SPIKE_SWEET_LOW = 2.0  # 低吸潜伏带上限（<2%）
NEXTDAY_SPIKE_MID_MIN = 4.0  # 中段启动带下限
NEXTDAY_SPIKE_MID_MAX = 8.0  # 中段启动带上限（<8%，排除 8-10% 陷阱）
# ⚠ 原 NEXTDAY_ACCUM_MIN = 6.0（🎯 画像的 5 日累计门槛）随 🎯 画像于 2026-09-16 删除。
# 该门槛的实测结论仍具参考价值，留档：推荐前 5 日累计 10~15% 档 hit 21.2%（最好）、
# 0~3 平档仅 5.4%（全场最差）——「5 日累计低=安全」是反指。现行系统里 5 日累计只服务
# 过热门槛（OVERHEAT_ACCUM_MAX，见下方 ranking.entry_tier 第一优先级）。
# 次日大涨口径阈值（%）：2026-08-18 起唯一决策口径（hit = next_day ≥ 7%）。
# 原散落于 nextday_attribution.DEFAULT_THRESHOLD 与 scripts/*.py 各抄一份，
# 2026-08-20 收敛到 config 单源（见 AGENTS.md「次日大涨归因」）。
NEXTDAY_HIT_THRESHOLD = 7.0

# walk-forward embargo（2026-09-05 M1.3）：train/test 窗间强制空出的交易日数。
# next_day 标签 horizon=1（T 日推荐的标签依赖 T+1 行情）——不空窗时 test 首日
# 样本的答案已被 train 窗「见过」，样本外 hit 被系统性高估。升级到多日持有
# 标签（三重屏障）时应同步调大。
WF_EMBARGO_DAYS = 1

# ── 三重屏障标签（2026-09-05 M2，López de Prado Triple Barrier）──
# 现有 next_day>=7% 是单一固定水平二元标签，不建模「先止损」路径。三重屏障
# 输出 (label, touch_date, touch_pct, ret_at_horizon)：更贴近实盘交易决策
# （止盈/止损/到期），供模型桶训练与持有期优化消费。旧标签链路全部不动。
# 上屏障复用 NEXTDAY_HIT_THRESHOLD（与 next_day 靶点同源防漂移）。
TB_STOP_LOSS_PCT = -5.0  # 下屏障：买入价（信号日收盘）下方止损线（%）
TB_HORIZON_DAYS = 3  # 时间屏障：最多持有的交易日数（对齐 cum_3d 校准口径）
# 小板块共振劣后的板块规模门槛（2026-08-17，档位4级）：板块共振整体 cum_3d -2.22 全场最差，
# 但按规模分档差异大——cnt<5 hit 5.9%/均次日 -2.14%（最差，局部抱团次日兑现）、
# cnt 5-14 hit 6.7%/-0.74、cnt>=15 hit 11.0%/+0.18（接近无共振 11.2%，大板块有持续资金）。
# 只对 cnt<15 的小板块共振档位劣后（ranking.entry_tier 档3）；⚠板块普涨 文本已按用户
# 反馈下线（太扎眼），此配置仅用于排序，不渲染任何行尾文本。
SECTOR_RESONANCE_WARN_MAX = 15
# 过热妖股档位阈值（ranking.entry_tier 第一优先级）：5日累计（含推荐日口径，
# _nextday_entry_accum 回退链）≥50% 一律劣后档3（精选区校准 hit 最低区）。
# 资金流出档位阈值复用上方 FUND_OUTFLOW_NET_PCT（与「资金流出」标签同源防漂移）。
OVERHEAT_ACCUM_MAX = 50.0

# ── 类别先验单一事实源（2026-09-14：目标函数统一为「次日≥7% hit 率」）──
# 为什么要有这张表：此前「类别先验」在系统里存在三份手抄副本，且**口径不一**——
#   nextday_prob.BASE_RATE_BY_CAT       → hit 率（排序列）
#   config_scoring.COMPOSITE_CAT_BASE   → hit 率线性映射（但取自更早的快照）
#   decision.DECISION_CATEGORY_SPECS    → **平均超额收益**（准入 + 顺序）
# 第三张与另两张方向相反，导致同一类别在系统内既是最好又是最差：
#   core_dip  平均超额 +1.69%（旧表第一优先级） vs hit 率 6.5%（**低于**全体基准）
#   momentum  平均超额 −0.70%（旧表「永禁」）   vs hit 率 10.0%（**高于**全体基准）
# 2026-09-14 用户拍板：**hit 率是唯一类别先验口径**。本表即唯一手抄源，
# 下游（ranking 的 COMPOSITE_CAT_BASE / push_gate 分档 / view.model 先验列）一律派生，
# 不得再抄第二份。
# 2026-09-14 同日：第三份副本（decision.DECISION_CATEGORY_SPECS）随决策层整体删除，
# 故上面那张「三份副本」的对照表现在只剩两行 —— 保留它是因为**口径冲突的教训**
# 比当前副本数量更有价值。
# 2026-11-04：离线概率/校准子系统（nextday_prob / nextday_calib / rule_validate）
# 已归档到 legacy/（见 legacy/README.md）——它们的常数没有任何生产读取方。
# 本表**仍活着**：终端「类别·先验」列（view.model.category_prior_pct）、
# push_gate 分档、prior_flow_conflict 都从它派生。
# ⚠ 改本表属**行为变更**：先跑 pytest tests/test_category_priors.py（结构/派生守护），
# 再按 AGENTS.md 确认受影响类别集合；当前没有自动化样本外门。
# 保鲜元数据（只描述来源，不参与派生）：`scripts/audit_category_priors.py` 据此标出
# 「距校准日已多久」并把滚动窗口实测与本表并列，供人工决定是否该版本化重校准。
CATEGORY_HIT_RATE_AS_OF = "2026-09-14"
CATEGORY_HIT_RATE: dict[str, float] = {
    "rebound": 0.179,
    "known_new_face": 0.127,
    "momentum": 0.100,
    "new_face": 0.097,
    "core_dip": 0.065,
    "short_term": 0.062,
    "pullback": 0.056,  # 已下线，保留供回测
}
# 2026-09-28：pool_pick（0.021，全场最差）随 v2 池管道一并退池。理由与上条 comeback 同款，
# 且更强一档：pool_pick 的定义是**补集**（build_pool 无条件收下榜上每个过市值准入的
# GEM，唯一筛选是 ¬danger），不是策略桶——给一个补集配类别先验本身是范畴错误。
# 事实依据（scanner.db 近 10 交易日）：日产 27~76 行、占 recommendations 全部行
# 47~65%，而 sym-day 去重口径 hit≥7% 仅 3.0%（n=986），低于 _DEFAULT 0.078。
# 该类别自 2026-09-14 展示区隐藏、2026-09-21 合池消费方删除后已无任何终端/飞书呈现，
# 仅污染归因样本与组合回测（PORTFOLIO_CATEGORIES 曾把它当可交易类别）。
# ⚠ 删键只影响 pool_pick 自身：_CAT_BASE_SPREAD 取 max，恒为 rebound 0.179，
# 故其余类别 COMPOSITE_CAT_BASE 取值逐位不变（已用前后快照核对）。
# 2026-09-16：comeback（0.028，全场最差）随回马枪桶删除。注意本表是**先验单一事实
# 源**，删键只影响 comeback 自身（_CAT_BASE_SPREAD 取 max，恒为 rebound 0.179），
# 其余类别的 COMPOSITE_CAT_BASE 取值逐位不变。
# 全体兜底 hit 率（未知类别；亦作 composite 线性映射的基准点）
CATEGORY_HIT_RATE_DEFAULT = 0.078

# ── 统一复合评分（2026-09-08，v1+v2 合一）──
# composite_score = cat_base + tech_norm + rank_norm + fund_norm + dip_bonus
# 类别基值由 CATEGORY_HIT_RATE **派生**（不再手抄）：
#   cat_base = (hit − 基准) / (最高 hit − 基准) × 10，负值表示低于基准。
_CAT_BASE_SPREAD = max(CATEGORY_HIT_RATE.values()) - CATEGORY_HIT_RATE_DEFAULT
COMPOSITE_CAT_BASE: dict[str, float] = {
    cat: round((rate - CATEGORY_HIT_RATE_DEFAULT) / _CAT_BASE_SPREAD * 10.0, 1)
    for cat, rate in CATEGORY_HIT_RATE.items()
}
# 档位阈值：composite_score 推导，取代原 entry_tier 的 if/elif 级联。
COMPOSITE_TIER_THRESHOLDS: dict[int, float] = {
    0: 6.0,  # 档0：最高分档（原「次日大涨画像区」，🎯 删除后为纯 composite 分档）
    1: 4.0,  # 档1：强信号
    2: 2.0,  # 档2：普通
    # tier 3 = composite < 2.0 或过热硬门
}

# ── 持有期口径分化（2026-09-05 M1.1，学术对照校准）──
# 依据：Chen/Gao/He/Jiang/Xiong《Daily Price Limits and Destructive Market Behavior》
# （深交所账户级数据，Princeton）：涨停类信号次日高开（集中在次日开盘价）、随后长期反转。
# 推论：next_day 靶点类 1 日持有最优（次日兑现）；回测默认 hold 3 会把「次日兑现 +
# 后续回吐」混进同一 P&L，与 next_day 校准的排序结论系统性背离。
# 映射只收「信号校准于 cum_3d 语义」的类别：core_dip（低吸，非次日靶点）。
# （comeback 原在映射内——回踩买点是 3 日修复语义——随回马枪桶于 2026-09-16 删除。）
# next_day 靶点类（new_face/known_new_face/momentum/short_term/rebound/pool_pick）
# 不在映射中，沿用 base。portfolio_backtest --hold-days-auto 消费；不开该开关时
# 回测行为与历史完全一致（回归安全）。
HOLD_DAYS_BY_CATEGORY: dict[str, int] = {"core_dip": 3}


def hold_days_for(category: str, base: int) -> int:
    """类别级持有期覆盖：next_day 靶点类用 base，cum_3d 语义类用映射值。"""
    return HOLD_DAYS_BY_CATEGORY.get(category, base)


# ── 复权漂移指纹监控（2026-09-05 M1.2）──
# daily_kline 存雪球前复权（qfq）价，除权事件会静默重算全部历史 → 回测/rescore
# 跨期不可复现、accumulated_pct 与档位门槛失真。收盘定稿后对锚定历史窗口做 SHA256
# 指纹比对，漂移即告警（scanner/kline_drift.py，unified_scanner 非交易分支调用）。
KLINE_DRIFT_FINGERPRINT_BARS = 250  # 指纹窗口覆盖的交易日数（约一年，上限）
KLINE_DRIFT_MIN_BARS = 30  # 初始化最低历史：不足则不锚定；可用历史在 [30,250) 时取全量锚定
KLINE_DRIFT_ROUND_DP = 4  # 价格哈希保留小数位（防浮点噪声误报）

# ── 动量加速观察画像（2026-08-21 建，2026-09-29 整体重设计；纯展示层 ⚡ 标记，不参与排序/评分/落库）──
# ⚠️ 2026-09-29 重设计：口径从「缩量蓄势突破」翻转为「动量加速」，因为旧口径经
# 样本外检验**方向相反**（详见下方「为什么翻转」）。
#
# 现行规则（唯一结构门）：**截至 T-1 收盘的前 5 日累计涨幅 > +20%**。
# 证据（scripts/prelaunch_probe.py 同款方法：daily_kline 全量 37866 个 T-1 事件，
# 按 2026-08-01 时间切分，按日配对 + MDE=2.8×SE 门）：
#   TEST 窗 n=914 ｜ 次日≥7%（项目唯一目标函数）9.52% vs 基准 5.55%
#                Δ=+4.45pp ≥ MDE=3.14pp ✓ ｜ 当日封板 3.17% vs 基准 0.68%
#   TRAIN 窗 n=940 ｜ 次日≥7% 9.52%→2.47% vs 1.02%，方向一致。
# 阈值敏感性：10% 不足（Δ< MDE）｜**18%~25% 为支撑区间**｜30% 以上 n 掉到 280
# 以下、MDE 爆炸反而不显著 → 20% 取支撑区间中部，n=914、Δ 4.45 vs MDE 3.14。
#
# 为什么翻转（旧口径为什么作废）：
#   旧门 = 前5日累计≤5% + T-1缩量≤0.9 + 回撤至20日高下8~18% + MA多头，即
#   「横盘蓄势 → 缩量回调 → 突破」，校准自 2026-08-21 的 20 只涨停复盘。
#   2026-09-29 复测 341 只真实涨停票的 T-1 形态，三门与实际**全部反向**：
#     前5日累计   涨停组中位 +2.3% vs 对照 −0.4%（>20% 档提升 3.23x）
#     T-1 量比    涨停组中位 1.05 vs 对照 0.93（是**放量**不是缩量）
#     距20日高    涨停组 14.1% 处于**新高**，对照 4.9%（提升 2.86x）
#   旧口径三门全过的票，TEST 窗封板率 0.50% vs 基准 0.68%（Δ=−0.28pp，方向为负）；
#   上线后 142 次命中 0 次封板。**不是阈值偏了，是前提与数据相悖，无可调方向。**
#
# ⚠️ 风险必须随标签一起披露：该门把「次日亏超 5%」的比例从基准 4.9% 抬到 10.3%
# （约 2.1x），标准差 4.1→6.1。**它是漏斗不是信号**：把 19403 只缩到 914 只，
# 其中 9.52% 次日涨超 7%，其余绝大多数是小亏或平盘。base rate 低 + 尾部翻倍。
BREAKOUT_ACCUM_MIN = 20.0  # 截至 T-1 的前5日累计涨幅下限（%）：已连涨加速，而非横盘
BREAKOUT_MIN_BARS = 6  # 结构门最少 K 线根数：只需 T-1 与 5 根之前两个收盘

# ── 妖股名单匹配展示标记（2026-09-30 新增；「妖」纯展示，**不是**信号）─────
# 需求来源（用户 2026-09-30 明确决策）：不做动态统计，改为**静态名单匹配**——
# 票在名单内（按代码或名称）就打「妖」，不在就不打。本模块只管名单与匹配。
#
# ⚠⚠ 名单的来源与它**不是**什么（必须随代码一起留存）：
#   · 本名单 = 本仓 daily_kline 内「反复异动」的创业板票（异动日 = 当日涨幅 ≥5%，
#     出现次数最多的前 30 只），代码↔名称双键录入，可人工维护。
#   · **不是**预测器。实测：异动次数排名靠前的票，次日≥7% 命中率只有 4%~32%
#     （中位 ~15%），基准 9.01% —— 名单内 ≠ 更容易涨；名单外也有大量妖股。
#   · 4 折 walk-forward 实测（训练段建名单 → 验证段应用）：17 次异动**命中 0 次**。
#     即名单**没有**样本外预测力。展示它是为了标「这票股性活跃」这一事实。
#   · 幸存者偏差结构性存在：名单只能收录仍在监控池的票。已跌透/退市的妖股
#     永远进不来（历史上 2019 妖股与 2022 妖股零重合，名单随情绪周期整体换血）。
#   · 因此本标记**不得**进 push_gate / 不参与排序 / 评分 / 落库 / 过滤门。
#
# 匹配口径：代码优先，名称兼底（代码形如 SZ300685；名称走去空格全等匹配）。
# 名单未收录 ≠ 不是妖股；收录 ≠ 会涨。用户自行判断。
GUXING_ENABLED = True  # 展示层总开关；关掉后「妖」整体不渲染，其余标记不受影响
GUXING_TICKER = "妖"  # 纯文本单字，跟「稳」/「稳★」同一风格（不用 emoji：行尾已 ⚠▼🔴⚡）
GUXING_MATCH_BY_NAME = True  # 代码未命中时，允许按名称匹配（票名变更/代码前缀差异兜底）
# 妖股名单（代码 → 名称）。**来源：外部调研名单**，非本仓统计推导。
# ⚠ 2026-09-30 用户决策：以调研名单为准。清单演进：
#   v1 本仓 daily_kline「异动次数 Top-30」推导名单（无出处，walk-forward 0/17）→ 已弃用
#   v2 F:\downloads\yaogu_list.json（56 只全市场，2022~2024）→ 已弃用（含 43 只主板，本系统永不显示）
#   v3 F:\downloads\chinext_yaogu_list.json（33 只，**全创业板 300/301**）← 现行
# 代码已归一为 Xueqiu 风格（3 开头 → SZ），源文件为裸 6 位。
# 覆盖年份：2022(2) / 2022-2023(1) / 2022-2024(1) / 2023(12) / 2023-2024(6) / 2024(11)。
# 板块口径与系统一致：v1 池选只监控创业板 300/301，本名单 33 只**全部**可能被标到。
#
# ⚠ 清洗记录（源文件的数据问题，勿静默回退）：
#   · 300776 原名「腾讯用户(帝尔激光)」格式被污染 → 归一为「帝尔激光」
#   · 300188 原名「美亚柏科」已更名为「国投智能」（库内 recommendations 已核对）
#   · 301550 原名「斯菱股份」已更名为「斯菱智驱」（库内 recommendations 已核对）
#     ↑ 更名后按旧名做名称兜底会匹配不到，故名单统一存**现名**；代码始终是主键。
#   · 301114「中航电测」疑似重复录入 —— 中航电测真实代码为 300114，且库内 301 段代码
#     在 301111→301116 处断裂（301112~301115 整段缺失）。**待人工确认后删除**。
#
# ⚠ 静态快照：名单止于 2024 年。妖股随情绪周期整体换血（公开研究按周期统计，
#   2019 妖股 ∩ 2022 妖股 = ∅），新妖进不来、掉队的不出去 —— 需定期人工复核。
GUXING_WATCHLIST: dict[str, str] = {
    "SZ300045": "华力创通",
    "SZ300059": "东方财富",
    "SZ300085": "银之杰",
    "SZ300098": "高新兴",
    "SZ300102": "乾照光电",
    "SZ300114": "中航电测",  # 中航电测真实代码；清单里另有一条 301114 同名条目，见下方告警
    "SZ300131": "英唐智控",
    "SZ300150": "世纪鼎利",
    "SZ300188": "国投智能",  # 原名美亚柏科，已更名国投智能
    "SZ300223": "北京君正",
    "SZ300229": "拓尔思",
    "SZ300274": "阳光电源",
    "SZ300308": "中际旭创",
    "SZ300339": "润和软件",
    "SZ300379": "东方通",
    "SZ300394": "天孚通信",
    "SZ300418": "昆仑万维",
    "SZ300459": "汤姆猫",
    "SZ300474": "景嘉微",
    "SZ300502": "新易盛",
    "SZ300520": "科大国创",
    "SZ300604": "长川科技",
    "SZ300641": "正丹股份",
    "SZ300688": "创业黑马",
    "SZ300750": "宁德时代",
    "SZ300776": "帝尔激光",  # 原名被污染为「腾讯用户(帝尔激光)」，已归一
    "SZ301114": "中航电测",  # ⚠ 疑似重复录入：中航电测真实代码是 300114；库内 301 段在 301111→301116 断裂，301112~301115 整段缺失。待人工确认
    "SZ301171": "易点天下",
    "SZ301236": "软通动力",
    "SZ301262": "海看股份",
    "SZ301302": "华如科技",
    "SZ301371": "敷尔佳",
    "SZ301550": "斯菱智驱",  # 原名斯菱股份，已更名斯菱智驱
}
# 入选年份（代码 → 年份），与 GUXING_WATCHLIST 严格同键。
GUXING_YEARS: dict[str, str] = {
    "SZ300045": "2023",
    "SZ300059": "2024",
    "SZ300085": "2024",
    "SZ300098": "2024",
    "SZ300102": "2024",
    "SZ300114": "2023",  # 中航电测真实代码；清单里另有一条 301114 同名条目，见下方告警
    "SZ300131": "2024",
    "SZ300150": "2023/2024",
    "SZ300188": "2023",  # 原名美亚柏科，已更名国投智能
    "SZ300223": "2023",
    "SZ300229": "2023",
    "SZ300274": "2022",
    "SZ300308": "2023/2024",
    "SZ300339": "2024",
    "SZ300379": "2022",
    "SZ300394": "2023/2024",
    "SZ300418": "2023",
    "SZ300459": "2023",
    "SZ300474": "2023",
    "SZ300502": "2023/2024",
    "SZ300520": "2024",
    "SZ300604": "2024",
    "SZ300641": "2024",
    "SZ300688": "2023",
    "SZ300750": "2022/2024",
    "SZ300776": "2022/2023",  # 原名被污染为「腾讯用户(帝尔激光)」，已归一
    "SZ301114": "2023",  # ⚠ 疑似重复录入：中航电测真实代码是 300114；库内 301 段在 301111→301116 断裂，301112~301115 整段缺失。待人工确认
    "SZ301171": "2024",
    "SZ301236": "2023/2024",
    "SZ301262": "2023/2024",
    "SZ301302": "2023",
    "SZ301371": "2023",
    "SZ301550": "2024",  # 原名斯菱股份，已更名斯菱智驱
}
# 题材/异动描述（代码 → 描述），与 GUXING_WATCHLIST 严格同键。供人工查阅与复核，
# **不参与**任何判定或渲染（行尾只打「妖」单字，不显示题材 —— 用户 2026-09-30 要求简洁）。
GUXING_THEMES: dict[str, str] = {
    "SZ300045": "华为卫星导航直连手机爆点，几天内实现股价两倍暴涨的20cm人气风向标",
    "SZ300059": "牛市旗手，爆发期凭借巨量流动性创下创业板单日暴涨及超千亿成交奇迹",
    "SZ300085": "金融科技超级人气标的，牛市风口中短时间内实现数倍暴涨的弹性先锋",
    "SZ300098": "车路云一体化与无人驾驶核心，政策异动刺激后走出20cm连板潮",
    "SZ300102": "低价微显示、MiniLED爆点叠加股权变更，短线爆发力极强",
    "SZ300114": "成飞集团借壳上市重组绝对人气风向标，开辟创业板重组暴涨先河",  # 中航电测真实代码；清单里另有一条 301114 同名条目，见下方告警
    "SZ300131": "车载芯片与先进制程风口，低位量能急剧放大，资金短线极度青睐",
    "SZ300150": "华为海思概念、低空经济概念多重交织，低位低价异动迅速两倍空间",
    "SZ300188": "数据要素及国资云概念，在科技热点时期短期被游资极速拔高行情",  # 原名美亚柏科，已更名国投智能
    "SZ300223": "芯片国产替代及存储芯片周期反转预期，缩量横盘后一箭穿心大阳拉升",
    "SZ300229": "NLP与人工智能早起龙头，连续异动引发资金对20cm强弹性的追捧",
    "SZ300274": "光伏与储能板块绝对龙头，低位量能修复后，快速拉动创业板指的典范",
    "SZ300308": "AI爆点CPO绝对核心龙头，大市值走出数倍的超级趋势妖王",
    "SZ300339": "华为鸿蒙概念核心软件标的，资金情绪共振下短期走出凌厉拉升",
    "SZ300379": "信创与国产软件大风口，长久缩量后盘中异动资金迅速锁仓暴涨",
    "SZ300394": "光器件龙头，受益于全球AI算力基础设施建设，走出数倍的长牛趋势",
    "SZ300418": "AI大模型与AIGC热潮风口，短线成交量连续冠绝全市场的大催化妖股",
    "SZ300459": "接入ChatGPT大模型概念，海外用户优势引发资金疯狂抱团拉升",
    "SZ300474": "国产GPU突破预期异动，高位缩量后资金再度强行拉升出超级主升浪",
    "SZ300502": "AI算力高爆发，高速率光模块核心业绩支撑，震荡异动后无死角暴力主升",
    "SZ300520": "量子通信、智能网联汽车核心，长期横盘突发政策刺激导致连续拔高",
    "SZ300604": "半导体测试设备异动，业绩暴增叠加先进封装，走出强趋势暴增",
    "SZ300641": "TMA新材料严重缺货爆发，两三个月内暴涨近10倍，20cm弹性之王",
    "SZ300688": "AI生产力及垂直大模型培训，极高辨识度的老牌高股性活跃标的",
    "SZ300750": "创业板定海神针，锂电池巨头在政策见底异动时，带领创业板走出超级反弹",
    "SZ300776": "光伏新技术BC电池爆发异动，作为技术龙头被短线机构和游资共振拉升",  # 原名被污染为「腾讯用户(帝尔激光)」，已归一
    "SZ301114": "成飞集团借壳上市，复牌后走出连续20%一字涨停，月内大涨近400%",  # ⚠ 疑似重复录入：中航电测真实代码是 300114；库内 301 段在 301111→301116 断裂，301112~301115 整段缺失。待人工确认
    "SZ301171": "AI应用营销、出海经济叠加中特估概念，低位巨量异动后迅速走出大涨",
    "SZ301236": "华为开源鸿蒙、算力核心服务商，借壳及收购传闻异动，短期成交剧烈放大拉升",
    "SZ301262": "短剧游戏概念大爆发，盘小高换手，游资快速接力走出连板行情",
    "SZ301302": "军事仿真、特种软件概念，在情绪冰点期由于极度缩量后突然反弹暴涨",
    "SZ301371": "国货美妆上市引发异动炒作，短线游资疯狂涌入的次新高弹性品种",
    "SZ301550": "机器人减速器新股高弹性，配合出海逻辑异动爆发趋势大妖",  # 原名斯菱股份，已更名斯菱智驱
}

# ⚠ NEXTDAY_CAT_PRIORITY（🎯 可标记类别集合）随 🎯 画像于 2026-09-16 删除
# （原由 scanner/categories 派生并 re-export）。

# ── 次日大涨高概率规则（display-only，2026-08-30）──
# 实证：ma5r ≥ 5% & atrpct ≥ 8% & ret20 ≤ 40% → H2 盲测 LIFT 1.53x，
# 均值 +1.59%（扣 0.30% 成本净 +1.29%），跌超7% 仅 7.5%（基准 11.6%）。
# 全部只用 T-1 及之前已完成 bar，盘中任意时刻可算，全天不漂移。
# 阈值在 H1（2026-05-28..07-14）拟合、H2（2026-07-15..08-28）盲测确认。
NEXTDAY_RULE_MA5R_MIN = 5.0  # 收盘距5日均线最小距离（%）
NEXTDAY_RULE_ATRPCT_MIN = 7.0  # 21日平均真实波幅下限（%）
NEXTDAY_RULE_RET20_MAX = 40.0  # 21日涨幅上限（排除长期过热）
NEXTDAY_RULE_BARS = 21  # 回看 bar 数（ATP / ret20 计算窗口）

__all__ = [
    "VOL_RANK_VOL_THRESHOLD",
    "VOL_RANK_STRONG_RC",
    "VOL_RANK_MEDIUM_RC",
    "VOL_RANK_WEAK_RC",
    "VOL_RANK_STRONG_PTS",
    "VOL_RANK_MEDIUM_PTS",
    "VOL_RANK_WEAK_PTS",
    "VOL_PEAK_LOOKBACK",
    "VOL_PEAK_MOMENTUM_WARN",
    "VOL_PEAK_NEW_FACE_MIN",
    "VOL_PEAK_NEW_FACE_PENALTY",
    "VOL_PEAK_MOMENTUM_PENALTY",
    "WEAK_FORM_MIN_DOWN_DAYS",
    "WEAK_FORM_MAX_ACCUM",
    "WEAK_FORM_MIN_ACCUM",
    "WEAK_FORM_MAX_TODAY_PCT",
    "WEAK_FORM_CRASH_THRESHOLD",
    "GAP_UP_STRONG",
    "GAP_UP_MEDIUM",
    "GAP_UP_WEAK",
    "GAP_UP_STRONG_PTS",
    "GAP_UP_MEDIUM_PTS",
    "GAP_UP_WEAK_PTS",
    "BOTTOM_MAX_LOSS",
    "BOTTOM_VOL_SURGE",
    "BOTTOM_NEAR_LOW_PCT",
    "CRASH_THRESHOLD",
    "RECENT_2_RETURN_THRESHOLD",
    "NO_CRASH_SAFE_BONUS",
    "RECENT_2D_BONUS",
    "MOMENTUM_VOL_HEALTHY_MIN",
    "MOMENTUM_VOL_HEALTHY_MAX",
    "MA_BULL_3_TIER_SCORE",
    "MA_BULL_2_TIER_SCORE",
    "MA_BEAR_SCORE",
    "LIST_STREAK_BONUS_2",
    "LIST_STREAK_BONUS_3",
    "LIST_STREAK_BONUS_5",
    "TOP40_THRESHOLD",
    "TOP40_BONUS",
    "TOP40_ADVANCE_PER_10",
    "TOP20_EXTRA",
    "MOMENTUM_LAUNCH_ACCUM_MIN",
    "MOMENTUM_LAUNCH_ACCUM_MAX",
    "MOMENTUM_LAUNCH_TODAY_MIN",
    "MOMENTUM_LAUNCH_TODAY_MAX",
    "MOMENTUM_LAUNCH_VOL",
    "MOMENTUM_LAUNCH_WORD",
    "ST_OVERBOUGHT_BOLL",
    "ST_OVERBOUGHT_KDJ",
    "V_RB_OVERSOLD_STRONG",
    "V_RB_OVERSOLD_PARTIAL",
    "V_RB_VOL_SURGE",
    "V_RB_VOL_HEALTHY",
    "V_RB_VOL_LOW",
    "V_RB_SECTOR_ACTIVE",
    "V_RB_SECTOR_MOD",
    "V_RB_PATTERN_STRONG",
    "V_RB_PATTERN_HAMMER",
    "V_RB_PATTERN_3BULL",
    "FIRST_TODAY_BONUS",
    "FIRST_BREAKOUT_BONUS",
    "FIRST_BREAKOUT_RANK_CHANGE",
    "FIRST_BREAKOUT_VOL_RATIO",
    "LIVE_VOL_BONUS",
    "LIVE_VOL_RATIO_THRESHOLD",
    "TURNOVER_BONUS_MODERATE",
    "TURNOVER_BONUS_HEALTHY",
    "TURNOVER_BONUS_PENALTY",
    "TURNOVER_HIGH",
    "TURNOVER_MEDIUM",
    "TURNOVER_LOW",
    "SECTOR_CLUSTER_BONUS_5",
    "SECTOR_CLUSTER_BONUS_4",
    "SECTOR_CLUSTER_BONUS_3",
    "SECTOR_CLUSTER_BONUS_2",
    "MARKET_ENV_STRONG",
    "MARKET_ENV_WEAK",
    "MARKET_STRONG_THRESHOLD",
    "MARKET_WEAK_THRESHOLD",
    "SENTIMENT_BOILING",
    "SENTIMENT_WARM",
    "SENTIMENT_COOL",
    "SENTIMENT_FROZEN",
    "SENTIMENT_AVG_TOP10_BOILING",
    "SENTIMENT_PCT_GT5_BOILING",
    "SENTIMENT_AVG_TOP10_WARM",
    "SENTIMENT_PCT_GT5_WARM",
    "SENTIMENT_AVG_TOP10_COOL",
    "SENTIMENT_PCT_GT5_COOL",
    "MCAP_BONUS_SMALL",
    "MCAP_BONUS_MID",
    "MCAP_SMALL_THRESHOLD",
    "MCAP_MID_THRESHOLD",
    "RPS_BONUS_HIGH",
    "RPS_BONUS_MEDIUM",
    "RPS_BONUS_LOW",
    "RPS_PCTILE_HIGH",
    "RPS_PCTILE_MEDIUM",
    "RPS_PCTILE_LOW",
    "KLINE_FETCH_DAYS",
    "KLINE_MIN_LENGTH",
    "CACHE_MAX_ENTRIES",
    "FATIGUE_PRICE_WARN_ACCUM",
    "FATIGUE_VOL_WARN_RATIO",
    "FATIGUE_STREAK_MIN",
    "FATIGUE_PENALTY_PER_DAY",
    "FATIGUE_PENALTY_CAP",
    "FATIGUE_ACCELERATE_PCT",
    "FATIGUE_ACCELERATE_BONUS_PER_DAY",
    "FATIGUE_ACCELERATE_BONUS_CAP",
    "PROMINENCE_LOOKBACK_DAYS",
    "PROMINENCE_REPEAT_THRESHOLD",
    "PROMINENCE_MAX_AVG_RANK",
    "V_NF_CONVERGE_STRONG",
    "V_NF_CONVERGE_PARTIAL",
    "V_NF_SECTOR_STRONG",
    "V_NF_SECTOR_MOD",
    "V_NF_SECTOR_WEAK",
    "V_MO_MA_FULL",
    "V_MO_MA_PARTIAL",
    "V_MO_MA_NONE",
    "V_MO_DIVERGENCE_NONE",
    "V_MO_DIVERGENCE_BEAR",
    "V_MO_VOL_UP",
    "V_MO_VOL_STABLE",
    "V_MO_VOL_SPIKE",
    "V_NF_DIVERGENCE_BULL",
    "V_NF_VOLUME_CONFIRM",
    "V_ST_VOL_HEALTHY",
    "V_ST_VOL_SURGE",
    "V_ST_SECTOR_HOT",
    "V_ST_SECTOR_WARM",
    "V_ST_SECTOR_COLD",
    "V_ST_RANK_TOP10",
    "V_ST_RANK_TOP20",
    "V_ST_RANK_TOP30",
    "V_ST_RANK_LOW",
    "V_ST_MA_SUPPORT",
    "V_ST_MA_BROKEN",
    "PULLBACK_20D_GAIN_EXTREME",
    "NEXTDAY_SPIKE_SWEET_MIN",
    "NEXTDAY_SPIKE_SWEET_LOW",
    "NEXTDAY_SPIKE_MID_MIN",
    "NEXTDAY_SPIKE_MID_MAX",
    "NEXTDAY_HIT_THRESHOLD",
    "WF_EMBARGO_DAYS",
    "TB_STOP_LOSS_PCT",
    "TB_HORIZON_DAYS",
    "SECTOR_RESONANCE_WARN_MAX",
    "OVERHEAT_ACCUM_MAX",
    "COMPOSITE_CAT_BASE",
    "CATEGORY_HIT_RATE",
    "CATEGORY_HIT_RATE_AS_OF",
    "CATEGORY_HIT_RATE_DEFAULT",
    "COMPOSITE_TIER_THRESHOLDS",
    "HOLD_DAYS_BY_CATEGORY",
    "hold_days_for",
    "KLINE_DRIFT_FINGERPRINT_BARS",
    "KLINE_DRIFT_MIN_BARS",
    "KLINE_DRIFT_ROUND_DP",
    "BREAKOUT_ACCUM_MIN",
    "GUXING_ENABLED",
    "GUXING_TICKER",
    "GUXING_MATCH_BY_NAME",
    "GUXING_WATCHLIST",
    "GUXING_YEARS",
    "GUXING_THEMES",
    "BREAKOUT_MIN_BARS",
    "NEXTDAY_RULE_MA5R_MIN",
    "NEXTDAY_RULE_ATRPCT_MIN",
    "NEXTDAY_RULE_RET20_MAX",
    "NEXTDAY_RULE_BARS",
]
