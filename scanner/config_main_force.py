# scanner/config_main_force.py — 异动追踪观察层配置（飙升榜前置 + f62 资金确认）
#
# 两阶段同区展示、同票一行：
#   · 前置（60 秒级，纯展示不落库）：雪球飙升榜当日首次入榜的沪深主板/创业板 A 股，
#     涨幅落在 [MF_PRE_MIN_PCT, MF_PRE_MAX_PCT) 且排名跃升 ≥ MF_PRE_MIN_RANK_CHANGE；
#   · 资金（约 5 分钟级，落 `main_force_surge` m036）：`market_extra_cache` 当日
#     `fund_flow` 快照相邻两次 `main_net` 差额 ≥ `MF_SURGE_MIN`，剔近涨停与同票重复；
#     同票先出前置、资金达标后同一行升级为资金确认（附前置时刻与涨幅）。
# 观察层，不给买卖结论、不进飞书、不写推荐。
#
# 阈值 3000 万与主板启动点资金异动告警（`MBL_FLOW_SURGE_MIN`）同量级；
# 快照写库间隔超过 `MF_MAX_DELTA_GAP_SEC`（东财限频/取数失败恢复）时不判异动，
# 只重设基准，避免把跨时段累计差额读成 5 分钟增量。
#
# 「真假流入」观察字段（2026-12-22）：只做事实标注，不剔除事件、不参与排序。
# 依据（样本内、样本量有限）：横截面 25 日主力净额增量事件中量比 ≥2 组后续走弱
# （收盘均 -0.68% vs 量比 1~2 组 +1.19%~+1.67%）；日频 77 日面板中超大单净额/
# 主力净额 <0.5 组次日偏弱、≥0.9 组偏强。

import os

MF_ENABLED = os.environ.get("RTS_MAIN_FORCE", "1") != "0"
MF_SURGE_MIN = 30_000_000.0
MF_MAX_DELTA_GAP_SEC = 900.0
MF_TOP_N = 10
MF_PERSIST = os.environ.get("RTS_MF_PERSIST", "1") != "0"
MF_KEEP_DAYS = 60
MF_FAKE_VOL_RATIO = 2.0
MF_FAKE_SUPER_RATIO = 0.5

# 近涨停剔除线（2026-12-23 收紧 0.985→0.95）：f62 相邻快照约 5 分钟一轮，
# 等 3000 万增量累积出来时价格常已接近封板，买不进。按板块涨停幅度缩放，
# 主板 9.5% / 创业板 19%；与 hot_watch / crosssection 的封板线独立定义。
MF_LIMIT_UP_NEAR = 0.95

# 终端展示窗口（分钟，环境变量 RTS_MF_DISPLAY_MIN 可调）：只展示最近窗口内触发的异动，
# 过期自动移出展示位、实时滚动刷新；main_force_surge 存档保留当日全量事件。
MF_DISPLAY_WINDOW_SEC = float(os.environ.get("RTS_MF_DISPLAY_MIN", "10")) * 60.0

# 飙升榜前置提示阈值（2026-12-23 实测：东方海洋 09:32:59 以 +2.38% / 跃升 2229
# 首次入榜，11 分 16 秒后封板；f62 增量到 09:43:31 才触发）。
MF_PRE_MIN_PCT = 1.0
MF_PRE_MAX_PCT = 7.0
MF_PRE_MIN_RANK_CHANGE = 2000.0

__all__ = [
    "MF_ENABLED",
    "MF_SURGE_MIN",
    "MF_MAX_DELTA_GAP_SEC",
    "MF_TOP_N",
    "MF_PERSIST",
    "MF_KEEP_DAYS",
    "MF_FAKE_VOL_RATIO",
    "MF_FAKE_SUPER_RATIO",
    "MF_LIMIT_UP_NEAR",
    "MF_DISPLAY_WINDOW_SEC",
    "MF_PRE_MIN_PCT",
    "MF_PRE_MAX_PCT",
    "MF_PRE_MIN_RANK_CHANGE",
]
