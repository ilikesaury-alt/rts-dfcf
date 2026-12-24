"""列式快照与 B 段向量化门槛和标量实现逐项等价守卫。"""

from __future__ import annotations

import scanner.offboard_core as oc
import scanner.offboard_watch as ow


def _payload(**kw):
    base = {
        "name": "测试",
        "price": 10.0,
        "percent": 2.5,
        "volume": 1.0e6,
        "amount": 8.0e7,
        "vol_ratio": 2.0,
        "main_pct": 1.0,
        "total_cap": 3.0e9,
        "float_cap": 3.0e9,
        "turnover": 2.0,
    }
    base.update(kw)
    return base


def test_vectorized_candidates_match_scalar_gate():
    snap = {
        "SZ300001": _payload(name="ok"),
        "SZ300002": _payload(name="ST样本"),
        "SZ300003": _payload(price=0.0),
        "SZ300004": _payload(volume=0.0),
        "SZ300005": _payload(price=250.0),
        "SZ300006": _payload(total_cap=4.0e10),
        "SZ300007": _payload(main_pct=-9.0),
        "SZ300008": _payload(percent=-1.0),
        "SZ300009": _payload(percent=8.0),
        "SZ300010": _payload(vol_ratio=1.0),
        "SZ300011": _payload(amount=1.0e7),
        "SZ300012": _payload(float_cap=1.0e9),
        "SH600001": _payload(name="主板"),
        "SZ300013": None,
    }
    scalar_out = []
    scalar_rej = []
    for sym, payload in snap.items():
        if not payload:
            continue
        code = oc.code_of(sym)
        if not code.startswith(("300", "301")):
            continue
        c = oc._snapshot_row_to_candidate(sym, payload, {})
        r = oc.offboard_gate(c)
        if r:
            scalar_rej.append((sym, r))
        else:
            scalar_out.append(c)
    scalar_out.sort(key=lambda x: -x.volume_ratio)

    new_out, new_rej = ow.build_candidates(snap, [], {}, None, conn=None)
    assert [x.symbol for x in scalar_out] == [x.symbol for x in new_out]
    assert scalar_rej == new_rej
