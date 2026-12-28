# scanner/config_main_force.py — 主力异动追踪配置（2026-12-23 重设计）
#
# 目标口径（用户决策）：当日盘中买 → 次日看走势强度卖，快进快出。
# 股票池：沪深主板，且 T-1 `launch_profile.matched`（启动画像准入门槛；创业板不入池）。
# 2026-12-27 用户决策：只看主板启动画像区域，画像从展示标签改为前置准入，展示上限 2。
#
# 信号定义：东财 f62 主力净额的相邻快照增量（约 5 分钟一笔）。
#   · 绝对下限 MF_SURGE_MIN + 两个相对下限（占流通市值 / 占成交额）共同约束：
#     同样 3000 万，30 亿流通票是主力进场，1000 亿流通票是噪声；
#   · 累计主力净额必须 > MF_MIN_CUM_MAIN_NET（排除大额流出中的单笔反抽）；
#   · 超大单/主力 < MF_FAKE_SUPER_RATIO 排除（真假流入门，缺值 fail-open）；
#     量比 ≥ MF_FAKE_VOL_RATIO 只在行尾标 ⚠ 不剔除：样本内证据仅 25 日，作为硬门
#     会把当日候选清零（无法积累前瞻样本），留作后续标定；
#   · 触发时涨幅 ≥ 板块涨停幅度 × MF_LIMIT_UP_NEAR 不记事件：2026-12-23 实测
#     东方海洋 +9.22%、九阳股份 +9.33% 在 0.95 线下仍触发，随后双双封板，买点已消失，
#     故收紧到 0.90（主板 9% / 创业板 18%）。
#   · 第二版（2026-12-23 GitHub 调研 + 本地对账，单日脉冲信号全部负收益后补）：
#     ① 日级连续流入先验：信号日前 MF_PRIOR_DAYS 个交易日超大单净额均 > 0
#        （含当日共 3 日；golden-triple 11,127 交易日样本：单日流入 T+3 +0.04%，
#        连续 3 日 +1.29%）；历史缺失按不满足处理，0 关闭；
#     ② 连续 MF_CONFIRM_ROUNDS 档正增量确认（filter 噪声；1 关闭）；
#     ③ 触发时日内位置 ≥ MF_MAX_INTRADAY_POS 不记（高位追入；缺高低价 fail-open）；
#     ④ 触发时涨幅 < MF_MIN_TRIGGER_PCT 不记（「强势」的明确价格门槛，主板/创业板统一）。
#
# 次日处置：每轮读上一交易日信号 + 当日行情；按用户交易习惯在次日 MF_NEXT_DECISION_TIME
# （默认 10:00）判定：仍在涨停价 → 持有，否则 → 离场；判定后当日固定。
# 结果回填：`main_force_surge` 由 m038 增补次日 OHLC / 离场规则 / 收益字段，
# 次日 bar 定稿后回填次日 OHLC；10:00 判定由盘中实时写入 exit_* 字段。

import os

MF_ENABLED = os.environ.get("RTS_MAIN_FORCE", "1") != "0"
MF_SURGE_MIN = 30_000_000.0
MF_MIN_DELTA_RATIO_CAP = 0.001  # Δmain_net / 流通市值 ≥ 0.10%
MF_MIN_DELTA_RATIO_AMOUNT = 0.01  # Δmain_net / 当日成交额 ≥ 1.0%
MF_MIN_CUM_MAIN_NET = 0.0  # 累计主力净额必须严格大于 0
MF_MAX_DELTA_GAP_SEC = 900.0
MF_TOP_N = 2  # 终端展示上限（2026-12-27：少而精）
MF_PERSIST = os.environ.get("RTS_MF_PERSIST", "1") != "0"
MF_KEEP_DAYS = 60
MF_FAKE_VOL_RATIO = 2.0
MF_FAKE_SUPER_RATIO = 0.5
MF_PRIOR_DAYS = int(os.environ.get("RTS_MF_PRIOR_DAYS", "2"))
MF_CONFIRM_ROUNDS = int(os.environ.get("RTS_MF_CONFIRM_ROUNDS", "2"))
MF_MAX_INTRADAY_POS = float(os.environ.get("RTS_MF_MAX_INTRADAY_POS", "80"))
MF_MIN_TRIGGER_PCT = float(os.environ.get("RTS_MF_MIN_TRIGGER_PCT", "3.0"))

# 体量分层标注区间（只展示，不参与准入；来源 golden-triple 样本内统计）。
MF_MID_CAP_MIN = 50e8
MF_MID_CAP_MAX = 120e8
MF_SUPER_SUM_LOW = 0.5e8
MF_SUPER_SUM_HIGH = 2e8

MF_LIMIT_UP_NEAR = 0.90

# f62 取数域（2026-12-25）：主板注册近 MF_ACTIVE_LOOKBACK_DAYS 个完整交易日成交额前 N 的
# 并集（默认 3 日 × 500，实测约 617 只；单日池会漏掉先验所需的历史快照）+ 当日榜单注册码；
# 2026-12-27 起额外注册启动画像池码（约 380 只），再经 `launch_profile.matched` 准入。
MF_ACTIVE_TOP_N = int(os.environ.get("RTS_MF_ACTIVE_TOP_N", "500"))
MF_ACTIVE_LOOKBACK_DAYS = int(os.environ.get("RTS_MF_ACTIVE_LOOKBACK_DAYS", "3"))

# 飙升榜前置提示（60 秒级）：默认只作为资金确认同票行的附注，不单独占展示位。
MF_PRE_MIN_PCT = 1.0
MF_PRE_MAX_PCT = 7.0
MF_PRE_MIN_RANK_CHANGE = 2000.0
MF_SHOW_PREWATCH = os.environ.get("RTS_MF_SHOW_PREWATCH", "0") == "1"

# 次日处置：10:00 判定，仍封涨停 → 持有，否则 → 离场。
MF_NEXT_DECISION_TIME = os.environ.get("RTS_MF_NEXT_DECISION", "10:00")
# 次日处置强度分档（当日涨幅 %）。
MF_NEXT_STRONG_PCT = 2.0

__all__ = [
    "MF_ENABLED",
    "MF_SURGE_MIN",
    "MF_MIN_DELTA_RATIO_CAP",
    "MF_MIN_DELTA_RATIO_AMOUNT",
    "MF_MIN_CUM_MAIN_NET",
    "MF_MAX_DELTA_GAP_SEC",
    "MF_TOP_N",
    "MF_PERSIST",
    "MF_KEEP_DAYS",
    "MF_FAKE_VOL_RATIO",
    "MF_FAKE_SUPER_RATIO",
    "MF_PRIOR_DAYS",
    "MF_CONFIRM_ROUNDS",
    "MF_MAX_INTRADAY_POS",
    "MF_MIN_TRIGGER_PCT",
    "MF_MID_CAP_MIN",
    "MF_MID_CAP_MAX",
    "MF_SUPER_SUM_LOW",
    "MF_SUPER_SUM_HIGH",
    "MF_LIMIT_UP_NEAR",
    "MF_ACTIVE_TOP_N",
    "MF_ACTIVE_LOOKBACK_DAYS",
    "MF_PRE_MIN_PCT",
    "MF_PRE_MAX_PCT",
    "MF_PRE_MIN_RANK_CHANGE",
    "MF_SHOW_PREWATCH",
    "MF_NEXT_DECISION_TIME",
    "MF_NEXT_STRONG_PCT",
]
