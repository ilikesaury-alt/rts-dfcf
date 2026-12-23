"""腾讯行情批量快照（主力异动盘中触发源）。

盘中每轮批量取主/创业板快照：`qt.gtimg.cn/q=sz300033,sh600000,...`。
返回价格/涨跌幅/高/低/成交额/换手/量比/流通市值/外盘/内盘，并计算：

    flow_net = (外盘 − 内盘) × 100股 × 均价

外盘（主动买）−内盘（主动卖）是当日累计净主动买额；相邻快照相减即区间净主动买增量。
口径是主动买卖差代理，不区分大单/超大单；东财 f62 主力净额/超大单仍由
`market_extra_cache` 每 5 分钟快照提供，仅用于累计门与超大单标注。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import requests

from scanner.config import BEIJING_TZ
from scanner.utils import EXTERNAL_FAILURES, to_float

logger = logging.getLogger(__name__)

_URL = "https://qt.gtimg.cn/q="
_BATCH_SIZE = 120
_TIMEOUT = 10
_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}


def _xq_to_tx(symbol: str) -> str:
    s = str(symbol or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")):
        return s
    if len(s) == 6:
        if s.startswith("6"):
            return "sh" + s
        if s.startswith(("0", "3")):
            return "sz" + s
        return "bj" + s
    return s


def _parse_ts(raw: str) -> float | None:
    try:
        dt = datetime.strptime(str(raw).strip(), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=BEIJING_TZ).timestamp()


def _parse_line(line: str) -> tuple[str, dict[str, Any]] | None:
    """`v_sz300033="51~同花顺~300033~..."` → `(SZ300033, 字段字典)`。"""
    if "=" not in line:
        return None
    left, _, right = line.partition("=")
    raw = right.strip().strip(";").strip('"')
    if not raw:
        return None
    f = raw.split("~")
    if len(f) < 52:
        return None
    prefix = left.strip().split("_")[-1][:2].lower()
    code = f[2].strip()
    if prefix not in ("sh", "sz", "bj") or len(code) != 6:
        return None
    price = to_float(f[3], None)
    if price is None or price <= 0:
        return None
    avg_price = to_float(f[51], None)
    if avg_price is None or avg_price <= 0:
        avg_price = price
    outer = to_float(f[7], 0.0) or 0.0
    inner = to_float(f[8], 0.0) or 0.0
    flow_net = (outer - inner) * 100.0 * avg_price
    return f"{prefix.upper()}{code}", {
        "name": f[1].strip(),
        "price": price,
        "percent": to_float(f[32], None),
        "high": to_float(f[33], None),
        "low": to_float(f[34], None),
        "open": to_float(f[5], None),
        "prev_close": to_float(f[4], None),
        "amount": (to_float(f[37], 0.0) or 0.0) * 1e4,
        "float_cap": (to_float(f[44], 0.0) or 0.0) * 1e8,
        "turnover": to_float(f[38], None),
        "vol_ratio": to_float(f[49], None),
        "flow_net": flow_net,
        "ts": _parse_ts(f[30]),
    }


def _fetch_batch(batch: list[str]) -> dict[str, dict[str, Any]]:
    try:
        resp = requests.get(_URL + ",".join(batch), headers=_HEADERS, timeout=_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("腾讯行情批次返回 HTTP %s", resp.status_code)
            return {}
        resp.encoding = "gbk"
        text = resp.text
    except EXTERNAL_FAILURES as e:
        logger.warning("腾讯行情批次失败: %s: %s", type(e).__name__, e)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for line in text.split(";"):
        parsed = _parse_line(line)
        if parsed is not None:
            out[parsed[0]] = parsed[1]
    return out


def fetch_tencent_quotes(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """批量取腾讯快照；返回 `{SZ300033: {price, percent, high, low, flow_net, ts, ...}}`。

    批次并发（上限 6），单批失败只影响该批；全失败返回 {} 由调用方回落东财快照。
    """
    codes = [_xq_to_tx(s) for s in symbols if s]
    batches = [codes[i : i + _BATCH_SIZE] for i in range(0, len(codes), _BATCH_SIZE)]
    if not batches:
        return {}
    if len(batches) == 1:
        return _fetch_batch(batches[0])
    result: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(6, len(batches))) as pool:
        for part in pool.map(_fetch_batch, batches):
            result.update(part)
    return result
