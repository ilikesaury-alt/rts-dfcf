# scanner/config_main_force.py — 主力异动追踪配置（2026-12-23 重设计）
#
# 目标口径（用户决策）：当日盘中买 → 次日看走势强度卖，快进快出。
# 股票池：沪深主板 + 创业板（SH60/SZ00/SZ30）；科创板/北交所/ETF/港股不入池。
#
# 信号定义：盘中触发与当日判断统一用腾讯批量行情的 (外盘−内盘)×100×均价 累计差分
# （flow_net，约 1 分钟级，避开东财 push2 限频与 5 分钟 TTL）；东财 f62 每 5 分钟
# 快照只作画像标注与跨日先验（不参与当日硬门）。腾讯整批不可用时回落东财 f62
# main_net 差分（事件标 delta_source=f62，统计按来源分批）。
#   · 阈值按腾讯口径重标（2026-12-23 截面 |腾讯|/|东财| 中位 1.42 ⇒ 原阈值 ×1.4）：
#     绝对下限 MF_SURGE_MIN + 两个相对下限（占流通市值 / 占成交额）共同约束：
#     同样 4200 万，30 亿流通票是主力进场，1000 亿流通票是噪声；
#   · 累计净主动买（腾讯 flow_net）必须 > MF_MIN_CUM_FLOW_NET（排除大额流出中的单笔反抽）；
#     量比 ≥ MF_FAKE_VOL_RATIO 只在行尾标 ⚠ 不剔除：样本内证据仅 25 日，作为硬门
#     会把当日候选清零（无法积累前瞻样本），留作后续标定；
#   · 触发时涨幅 ≥ 板块涨停幅度 × MF_LIMIT_UP_NEAR 不记事件：2026-12-23 实测
#     东方海洋 +9.22%、九阳股份 +9.33% 在 0.95 线下仍触发，随后双双封板，买点已消失，
#     故收紧到 0.90（主板 9% / 创业板 18%）。
#   · 第二版（2026-12-23 GitHub 调研 + 本地对账，单日脉冲信号全部负收益后补）：
#     ① 日级连续流入先验（东财口径·跨日维度）：信号日前 MF_PRIOR_DAYS 个交易日
#        超大单净额均 > 0（含当日共 3 日；golden-triple 11,127 交易日样本：单日流入
#        T+3 +0.04%，连续 3 日 +1.29%）；历史缺失按不满足处理，0 关闭；
#     ② 连续 MF_CONFIRM_ROUNDS 档正增量确认（filter 噪声；1 关闭）；
#     ③ 触发时日内位置 ≥ MF_MAX_INTRADAY_POS 不记（高位追入；缺高低价 fail-open）；
#     ④ 触发时涨幅 < MF_MIN_TRIGGER_PCT 不记（「强势」的明确价格门槛，主板/创业板统一）。
#   · 东财 main_net / super_net 仅做行内标注（超大单占比等），不再作当日硬门。
#
# 次日处置：每轮读上一交易日信号 + 当日行情；按用户交易习惯在次日 MF_NEXT_DECISION_TIME
# （默认 10:00）判定：仍在涨停价 → 持有，否则 → 离场；判定后当日固定。
# 结果回填：`main_force_surge` 由 m038 增补次日 OHLC / 离场规则 / 收益字段，
# 次日 bar 定稿后回填次日 OHLC；10:00 判定由盘中实时写入 exit_* 字段。

import os

MF_ENABLED = os.environ.get("RTS_MAIN_FORCE", "1") != "0"
MF_SURGE_MIN = 42_000_000.0
MF_MIN_DELTA_RATIO_CAP = 0.0014  # Δflow_net / 流通市值 ≥ 0.14%
MF_MIN_DELTA_RATIO_AMOUNT = 0.014  # Δflow_net / 当日成交额 ≥ 1.4%
MF_MIN_CUM_FLOW_NET = 0.0  # 累计净主动买（腾讯 flow_net）必须严格大于 0
MF_MAX_DELTA_GAP_SEC = 900.0
MF_TOP_N = 5
MF_PERSIST = os.environ.get("RTS_MF_PERSIST", "1") != "0"
MF_KEEP_DAYS = 60
MF_FAKE_VOL_RATIO = 2.0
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
    "MF_MIN_CUM_FLOW_NET",
    "MF_MAX_DELTA_GAP_SEC",
    "MF_TOP_N",
    "MF_PERSIST",
    "MF_KEEP_DAYS",
    "MF_FAKE_VOL_RATIO",
    "MF_PRIOR_DAYS",
    "MF_CONFIRM_ROUNDS",
    "MF_MAX_INTRADAY_POS",
    "MF_MIN_TRIGGER_PCT",
    "MF_MID_CAP_MIN",
    "MF_MID_CAP_MAX",
    "MF_SUPER_SUM_LOW",
    "MF_SUPER_SUM_HIGH",
    "MF_LIMIT_UP_NEAR",
    "MF_PRE_MIN_PCT",
    "MF_PRE_MAX_PCT",
    "MF_PRE_MIN_RANK_CHANGE",
    "MF_SHOW_PREWATCH",
    "MF_NEXT_DECISION_TIME",
    "MF_NEXT_STRONG_PCT",
]
