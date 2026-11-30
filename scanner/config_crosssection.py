# scanner/config_crosssection.py — 创业板全集横截面异动观察层配置
# 2026-11-13 从「与雪球飙升榜解耦的横截面扫描」需求新增。定义集中在此，由
# scanner/config.py 统一 re-export，保持 `from scanner.config import ...` 路径不变。
#
# ⚠ 本层是**并列观察层**：不写 B 段冻结表（offboard_*）、不进 recommendations、
# 不改任何回测口径。它的唯一产物是 crosssection_signal 表与终端 `≡` 段。

import os

from scanner.config_core import REFRESH_INTERVAL, _env_float
from scanner.config_hot_watch import OFFBOARD_MIN_AMOUNT

# 总开关（RTS_CROSSSECTION=0 一键关；关掉后主循环不取数、不打印、不写库）。
CS_ENABLED = os.environ.get("RTS_CROSSSECTION", "1") != "0"

# 同一交易日内两次快照的最小间隔（秒）。主循环 60s 一轮，取 55 让每轮都刷新；
# 若把 interval 调到更短，这个值就是「最多多久取一次东财」的节流阀。
CS_TTL_SEC = _env_float("RTS_CROSSSECTION_TTL_SEC", 55.0)

# 名义单轮秒数：只用于把「N 轮窗口的累计涨跌幅」折算成 N 分钟窗口的等效值。
# **不假定每轮真的 60s** —— 实际经过秒数由相邻快照的墙钟差逐轮累加，见
# crosssection._speed_pct；这里仅定义 1/3/5 轮 = 1/3/5 分钟的展示口径。
CS_NOMINAL_ROUND_SEC = float(REFRESH_INTERVAL)

# 环形缓冲深度：8 轮足够算 5 轮差分（speed_5 / amount_surge 的历史需求）并留余量。
CS_BUFFER_ROUNDS = 8

# 预热轮数：不满 6 轮不出信号。speed_5 需要「当前 + 5 轮前」共 6 份快照；
# 60s 一轮 ⇒ 开盘后约 6 分钟开始产出。
CS_WARMUP_ROUNDS = 6

# 复合分横截面分位阈值：只保留当轮前 5% 的榜外票。分位按「严格低于本票的
# 有效行占比」算（并列取保守侧），n=2287 时约 115 只/轮。
CS_P95 = 0.95

# 终端展示条数（落库仍是全部 p95+ 信号，不受此限）。
# 2026-11-23：10→13（持续 5→8 + 新进 5），持续组扩容装下更多低位启动票。
CS_TOP_N = 13

# 展示分组（2026-11-17 用户决策：「≡ 区变化太快，眼花缭乱不知道咋选」）。
#
# 实测依据（2026-11-17 当日 50 轮 / 756 只票）：展示行相邻两轮重疰**中位数只有 1/8**
# （几乎整屏换新）；当日只出现 1 轮的票占 34%（261/756），但反复出现 ≥5 轮的有
# 180 只、≥10 轮 52 只 —— 稳定子集确实存在，只是旧排序把「质量层」放在「轮次」
# 之前，而 1 轮窗口里「全正·配合」噪声极易达成 ⇒ 稳定票被噪声顶下去了。
#
# ⇒ 终端按**出现轮次**分两组展示（同一份信号，只分组、不增删票、不给方向）：
#   「持续」当日累计 >=CS_PERSIST_MIN 轮（最多 CS_TOP_PERSIST 条）
#   「新进」当日首次出现（persist==1，最多 CS_TOP_NEW 条）
#   中间 2~CS_PERSIST_MIN-1 轮**不展示**：实测这一带是换屏主贡献者，且还没证明持续性。
# 两个上限之和 == CS_TOP_N，改总数时三处一起改（守卫 test_config_caps_sum_to_top_n）。
# 2026-11-19（用户决策「方案二」）：持续组 5→3 条、组内按**画像分节**归堆、新进组压成
# 一行摘要 —— 「更少更精」，盘中瞄一眼 10 秒内可定位候选（见 crosssection.profile_text）。
# 2026-11-19 方案 B（同日改）：3→5 条 + CS_TOP_N 8→10 —— 用户实测痛点「强票被总帽
# 截断（尤其是满足前两节条件的票）」；新进仍是**一行摘要**，5 只名字不占额外行。
# 2026-11-23：持续组 5→8（CS_TOP_N 10→13）—— 低位启动票持续性弱、名额不足。
# 无分节保底、节内质量优先（均为用户显式确认的偏好）。
CS_PERSIST_MIN = 5
CS_TOP_PERSIST = 8
CS_TOP_NEW = CS_TOP_N - CS_TOP_PERSIST

# ── 持续 × 分位 双维度档位（2026-11-26 实测定稿）──
# 离线 5370 个 (date,symbol) 对、5 个交易日（去最强日验证）：
#   persist≥13 × pct≥0.99 ⇒ 次日 hit≥7% 7.97%（基准 1.85%）；
#   persist<5  × pct<0.97 ⇒ 0.61%。persist 是准入维度（早盘首现 hit 是尾盘 5.6 倍），
#   pct 是**持续组内的质量维度**（低 persist 时高 pct 无区分度）。
# 只进展示分组/排序（`crosssection_view._pct_band` / `_quality_rank`），不改落库、
# 不改信号集合、不给方向 —— 与资金闸/涨幅闸同纪律。
CS_STRONG_PERSIST = 13
CS_PCT_BAND_TOP = 0.99
CS_PCT_BAND_MID = 0.97

# ── 早盘低位加速（2026-11-30 用户体感驱动 + 实测确认）──
# 用户原话：「虽然进入展示的[涨幅低]的很少，尤其是早上。但是只要能进入的，感觉后续
# 走势都还不错」。实测（9 个交易日 / 7349 个 (date,symbol) 首进快照）：
#   早盘(09:30-10:00) × 首进涨幅 0-3% ⇒ n=476, hit≥7% **25.8%**, 平均次日 **+2.13%**
#   早盘 × 3-7%  ⇒ 10.2% / -1.58%；早盘 × ≥7% ⇒ 7.1% / -4.37%
#   午后 × 0-3%  ⇒ 21.0% / +0.97%；尾盘 × 0-3% ⇒ 12.2% / -0.28%
# 即「早盘 + 低位」是本层唯一显著正向的组合，且**首进涨幅比 persist 更有预测力**
# （早盘低位里 persist<5 的 hit 30.0% > persist≥5 的 25.1%，n 少但方向一致）。
#
# 语义：**加速位**（排在质量层之后、当日轮次之前），不是新的准入闸 —— 不增删任何票、
# 不改落库/展示闸/信号集合，只把「早盘低位首进」的票在展示序里提前。
#
# ⚠ 样本警示：9 个交易日里 11-26（全市场暴涨日）贡献了不成比例的正收益；剔除该日
#   早盘低位 hit ≈15%（仍高于基准 14.1%，但远不到 25.8%）。**待积累到 20+ 交易日后
#   必须用 `scripts/cs_feature_research.py` 复核**，在此之前按「有依据的偏置」而非
#   「已验证结论」对待。回退：设 `CS_EARLY_LOW_ENABLED=0`。
CS_EARLY_LOW_ENABLED = os.environ.get("RTS_CS_EARLY_LOW", "1").strip() != "0"
# 早盘截止时刻（HHMMSS 整数比较）：09:30 开盘 ~ 10:00 收早盘。取 100000 即「10:00 前」。
CS_EARLY_LOW_BEFORE = 100000
# 首进涨幅上限（%）：严格小于才加速（`percent < 3.0`）。
CS_EARLY_LOW_MAX_PCT = 3.0

# 展示层资金闸（2026-11-20 用户决策，11-24 下调至 300 万）：主力净流入 <=300 万的票
# 不再占终端/面板展示位，「当日跌但主力净流入」的票保留 —— 只看资金、不看涨跌。
# 严格大于才放行：正好 300 万不算「超过」。只过滤展示，不改信号、落库或排序
# （`crosssection.signal_sort_key` 不变）。快照没给 main_net 时无法判资金，
# fail-open 照常展示（东财回退路径可能缺该字段）。
CS_DISPLAY_MIN_MAIN_NET = 3_000_000.0

# 资金持续性（2026-11-25）：画像追加「近 N 轮新增主力净额」= 当日累计 f62 的快照差分。
# 窗口 5 轮与 speed_5 / CS_PERSIST_MIN 对齐；基准轮缺值时向前回退到最近有值的轮次，
# 实际轮距在画像里如实标注（不谎称「近5轮」）。设 0 关闭该段。
# 只进画像（终端/面板同源），不进排序、不改落库口径、不给方向。
CS_FLOW_DELTA_ROUNDS = 5

# 展示层涨幅上限（2026-11-23 用户决策，同日 12% 上调）：当日涨幅 > 12% 的票不占
# 终端/面板展示位。与位置档 CS_POS_HIGH（≥12% 判「高位」）对齐 —— 旧值 10% 会让
# `_section` 的「高位加速」节永远为空（≥12% 的票先被涨幅闸挡掉），且今日 48 只
# ≥12%（含 20 只涨停）全被藏掉。只过滤展示，不改信号、落库或排序键；缺值 fail-open。
CS_DISPLAY_MAX_PERCENT = 12.0

# ── 画像位置档（2026-11-19 方案二）：按当日涨幅划分「涨幅位置」──
# 用户选票看重「低位启动 vs 已冲高」，而本层快照本就带当日涨幅 percent ⇒ 零新增数据。
# 档位只进**画像/分节**（描述性归类，不构成建议/档位推荐）；阈值改动只影响展示。
#   蓄势 < CS_POS_LAUNCH ≤ 启动 < CS_POS_ACCEL ≤ 加速 < CS_POS_HIGH ≤ 高位
CS_POS_LAUNCH = 3.0
CS_POS_ACCEL = 7.0
CS_POS_HIGH = 12.0

# 落库保留：按**天**保留最近 CS_KEEP_DAYS 个交易日的**整日全部轮次**（2026-11-19 从
# 「50 轮」改：50 轮 ≈ 一个交易日，跨日历史为零 ⇒ 这层永远无法回溯、无法验证）。
# 按天保留整日轮次的收益：① persist 可离线从行数派生（重启不丢）；② 首现时刻可查；
# ③ 次日标签可回填（`backfill_next_day`），画像分节未来可做样本外检验。
# 重启/跨日首轮 `persist` 直接从当日行数恢复（`_hydrate_persist`）—— 不恢复则
# 每次重启「持续」组都空、要重新攒满 CS_PERSIST_MIN 轮（2026-11-19 实测修）。
# 体量实测：p95+ 信号 ≈44 行/轮 × 240 轮 ≈ 1 万行/天 ≈ 1MB/天量级，90 天 ≈ 100MB 内。
CS_KEEP_DAYS = 90

# 跨源价差容忍度（%）：榜内票的雪球现价/涨幅与本层东财快照的中位偏差超过它
# 即告警（只告警不阻断——两源本就可能有秒级时差）。
CS_DIVERGENCE_TOL = 1.0

# 有效成交额下限（元）：**派生**自 B 段 OFFBOARD_MIN_AMOUNT（3000 万），不写字面量。
# 与 B 段同因：成交额过低的票少量资金即可操纵分时，指标无参考价值。
CS_MIN_AMOUNT = OFFBOARD_MIN_AMOUNT

# 陈旧判定：本轮 ≥95% 有效行的 (price, volume) 与上一轮完全相同 ⇒ 上游快照
# 未更新（东财 f124 也未变的重复快照），该轮不产出信号。
CS_STALE_RATIO = 0.95
# 陈旧告警限频（秒）：长跑时上游卡住会每轮都陈旧，不能每 60s 刷一条 warning。
CS_STALE_WARN_INTERVAL_SEC = 300.0

# 复合分权重（合计 1.0）。方向：短线异动 = 最近 1 轮即时性 + 3 轮趋势 +
# 成交额增量 + 量比。speed_5 不直接进分（与 speed_3 高度共线，只作展示）。
CS_SPEED_1_WEIGHT = 0.35
CS_SPEED_3_WEIGHT = 0.30
CS_AMOUNT_SURGE_WEIGHT = 0.20
CS_VOL_RATIO_WEIGHT = 0.15

# ── 数据源选择（2026-11-16）：东财 ulist 全量 → 雪球 screener 服务端排序 ──
# 背景：东财 `ulist.np/get` 是**无参全量**接口（必须显式列 3000 个 secid 批量查），
# 本层要 p95 就必须自己拉全集再算 z-score/分位 ⇒ 6 请求/轮 × 240 轮/天 = ~1440 请求，
# 且**每次 force=True 强制新取数**（CS_TTL_SEC=55 < 60s 轮距）。
# 代价：计入东财 push2 家族**IP 级限频**（AGENTS.md 已记：连续调试会把整个家族打成
# TLS 断连 >10 分钟）。2026-11-16 实测 10:58 起全 000，本层整天哑掉。
#
# 雪球 screener 提供**服务端排序分页**（`order_by=percent5m`），正是本层所需：
#   · `percent5m`（5 分钟涨速）是**原生字段** —— 东财 ulist 没有这个字段
#     （f11/f22 实测恒为 0），旧路径只能靠本地环形缓冲差分 + 6 轮预热估算
#   · 单页上限 100（size>100 会静默降为 30），创业板 count=1412 ⇒ 15 页取全量
#   · 实测 15 页 2.26s（东财 6 请求拉 3000 码 ~1.2s，但雪球多了原生涨速这个真收益）
#   · ⚠ 该接口是**公开排序接口**，不再是「无参全量」，故可精确控制取数域
#
# ⚠ 保留东财路径：`RTS_CROSSSECTION_SOURCE=eastmoney` 可回退（东财恢复后可对比）。
CS_SOURCE = os.environ.get("RTS_CROSSSECTION_SOURCE", "xueqiu").strip().lower()

# 雪球取数页数（每页 100）。默认 15 页 = 全量创业板（实测 1412 只 / 2.26s）。
#
# ⚠ **必须取全量，不能只取头部**：本层的复合分要对「当轮全部有效行」做 z-score，
# 分位分母也是全市场。只取前 200 只会让分位退化成「前 200 名内位次」，
# 且 z-score 的均值/标准差被头部样本系统性抬高 ⇒ 信号集合整体失真。
# 实测全量 15 页仅 2.26s（比东财 6 请求拉 3000 码还快），没必要省这个。
CS_XQ_PAGES = int(_env_float("RTS_CS_XQ_PAGES", 15))

# 雪球单页条数（上限 100：实测 size>100 静默降为 30，故硬限在这一层）
CS_XQ_PAGE_SIZE = 100

# 雪球取数上限（防止异常页数配置把请求打爆）：页数 × 每页。
# 取全量时该值 ≈1412，分位分母与东财路径同为全市场口径。
CS_XQ_RANK_WINDOW = CS_XQ_PAGES * CS_XQ_PAGE_SIZE

# ── 封板剔除（2026-11-16）：涨停后不再算「异动」──
# 用户实测反馈：涨停票在封板后仍会持续占据本区域（领湃 +20.01%、北鼎 +19.94%）。
# 封板后价格不再变动（`percent5m=0`），但量比极高（实测 62.78 / 34.52）仍能把
# 复合分顶到 p95 以上 ⇒ 纯噪音：**买不进的东西不该占观察位**。
#
# 阈值语义对齐 `config_hot_watch.HOT_LIMIT_UP_NEAR`（0.985，
# 「现价 ≥ 涨停价 × 该系数 视为已封涨停」），但**本层独立定义**：
# 本层 Q4 的契约是「与榜单解耦」，不 import 那个常量（跨区引用会把两层的
# 口径绑在一起，改一边影响另一边）。数值相同是巧合，不是耦合。
#
# ⚠ 只对创业板：本层取数域 = 创业板（`type=cyb`，300/301），一律 20% 涨停幅度
# （含 ST —— 创业板 ST 也是 20%，与主板 ST 的 5% 不同；实测 ST创意 +12.39% 仍在涨，
# 证明不是 5% 档）。故这里不需要按板块分支。
CS_LIMIT_UP_PCT = 20.0        # 创业板涨停幅度（%）
CS_LIMIT_UP_NEAR = 0.985      # 现价 ≥ 涨停价 × 该系数 ⇒ 视为已封板

__all__ = [
    "CS_LIMIT_UP_PCT",
    "CS_LIMIT_UP_NEAR",
    "CS_POS_LAUNCH",
    "CS_POS_ACCEL",
    "CS_POS_HIGH",
    "CS_SOURCE",
    "CS_XQ_PAGES",
    "CS_XQ_PAGE_SIZE",
    "CS_XQ_RANK_WINDOW",
    "CS_ENABLED",
    "CS_TTL_SEC",
    "CS_NOMINAL_ROUND_SEC",
    "CS_BUFFER_ROUNDS",
    "CS_WARMUP_ROUNDS",
    "CS_P95",
    "CS_TOP_N",
    "CS_PERSIST_MIN",
    "CS_STRONG_PERSIST",
    "CS_EARLY_LOW_ENABLED",
    "CS_EARLY_LOW_BEFORE",
    "CS_EARLY_LOW_MAX_PCT",
    "CS_PCT_BAND_TOP",
    "CS_PCT_BAND_MID",
    "CS_DISPLAY_MIN_MAIN_NET",
    "CS_FLOW_DELTA_ROUNDS",
    "CS_DISPLAY_MAX_PERCENT",
    "CS_TOP_PERSIST",
    "CS_TOP_NEW",
    "CS_KEEP_DAYS",
    "CS_DIVERGENCE_TOL",
    "CS_MIN_AMOUNT",
    "CS_STALE_RATIO",
    "CS_STALE_WARN_INTERVAL_SEC",
    "CS_SPEED_1_WEIGHT",
    "CS_SPEED_3_WEIGHT",
    "CS_AMOUNT_SURGE_WEIGHT",
    "CS_VOL_RATIO_WEIGHT",
]
