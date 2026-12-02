# scanner/config_mainboard_launch.py — 主板连扳「启动点」观察区配置
#
# 样本域：**飙升榜里的主板票**（000/001/002/003/600/601/603/605），不扩全市场取数域。
# 启动点 = 常山北明式反包结构：强启动日 → 高位分歧换手 → 假破位不破强日收盘 → 当日反包站回。
# 纯展示观察层：不进信号/推荐/飞书，不读 next_day_pct，不写新表。

import os

MBL_ENABLED = os.environ.get("RTS_MB_LAUNCH", "1") != "0"
MBL_TOP_N = 5
MBL_KLINE_DAYS = 14
MBL_STRONG_MIN_PCT = 9.5
MBL_SHAKEOUT_MAX_PCT = -5.0
MBL_HOLD_RATIO = 0.95
MBL_CURRENT_MIN_PCT = 5.0
MBL_CURRENT_MIN_MAIN_NET = 0.0

__all__ = [
    "MBL_ENABLED",
    "MBL_TOP_N",
    "MBL_KLINE_DAYS",
    "MBL_STRONG_MIN_PCT",
    "MBL_SHAKEOUT_MAX_PCT",
    "MBL_HOLD_RATIO",
    "MBL_CURRENT_MIN_PCT",
    "MBL_CURRENT_MIN_MAIN_NET",
]
