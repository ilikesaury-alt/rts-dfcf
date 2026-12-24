"""全市场行情快照的列式内存视图。

统一从 `market_extra_cache` / 消费方 payload 字典构建一次 NumPy 数组与静态掩码，
供多道数值门槛做整列布尔运算；候选对象只在通过门槛后按幸存者逐个构造。
本模块只做视图转换，不改变任何口径或持久化格式。
"""

from __future__ import annotations

import importlib
from typing import Any, Mapping

from scanner.display_gates import code_of
from scanner.utils import is_gem, is_st, to_float

_np: Any = None
try:
    _np = importlib.import_module("numpy")
except ImportError:  # pragma: no cover - 极简环境无 numpy 时调用方走标量路径
    _np = None


def available() -> bool:
    return _np is not None


class MarketSnapshot:
    """不可变列式快照；`symbols` 保持输入插入顺序，索引与各列一一对应。"""

    __slots__ = (
        "symbols",
        "codes",
        "names",
        "n",
        "price",
        "percent",
        "volume",
        "amount",
        "vol_ratio",
        "vol_ratio_raw",
        "main_net",
        "main_pct",
        "total_cap",
        "float_cap",
        "turnover",
        "st_mask",
        "gem_mask",
        "active_prefix_mask",
    )

    def __init__(self, symbols: tuple[str, ...], codes: tuple[str, ...], names: tuple[str, ...], payloads: list[Mapping[str, Any]]):
        np = _np
        self.symbols = symbols
        self.codes = codes
        self.names = names
        self.n = len(symbols)
        n = self.n

        def _col(key: str, default_zero: bool = True) -> Any:
            if default_zero:
                vals: list[float] = [to_float(p.get(key), 0.0) or 0.0 for p in payloads]
            else:
                raw_vals = [to_float(p.get(key), None) for p in payloads]
                vals = [float("nan") if v is None else v for v in raw_vals]
            return np.asarray(vals, dtype=float)

        self.price = _col("price")
        self.percent = _col("percent")
        self.volume = _col("volume")
        self.amount = _col("amount")
        self.vol_ratio = _col("vol_ratio")
        self.vol_ratio_raw = _col("vol_ratio_raw")
        self.main_net = _col("main_net", default_zero=False)
        self.main_pct = _col("main_pct", default_zero=False)
        self.total_cap = _col("total_cap")
        self.float_cap = _col("float_cap")
        self.turnover = _col("turnover")
        self.st_mask = np.fromiter((is_st(name) for name in names), dtype=bool, count=n)
        self.gem_mask = np.fromiter((is_gem(code) for code in codes), dtype=bool, count=n)
        self.active_prefix_mask = np.fromiter((code.startswith(("300", "301")) for code in codes), dtype=bool, count=n)

    @classmethod
    def from_payloads(cls, payloads: Mapping[str, Mapping[str, Any]], names: Mapping[str, str] | None = None) -> "MarketSnapshot":
        if _np is None:
            raise RuntimeError("numpy is unavailable")
        pairs = [(str(sym), p) for sym, p in payloads.items() if p]
        symbols = tuple(sym for sym, _ in pairs)
        codes = tuple(code_of(sym) for sym in symbols)
        fallback = names or {}
        resolved = tuple(
            str(p.get("name") or fallback.get(sym) or code) for (sym, p), code in zip(pairs, codes, strict=True)
        )
        return cls(symbols, codes, resolved, [p for _, p in pairs])
