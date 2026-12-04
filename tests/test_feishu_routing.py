"""飞书卡片数据源路由：默认 ≡ 横截面，`RTS_FEISHU_SOURCE=view` 才回旧四区。"""

from __future__ import annotations

import unified_scanner as us


def test_default_source_is_crosssection():
    from scanner.config import FEISHU_SOURCE

    assert FEISHU_SOURCE == "crosssection"


def test_crosssection_source_uses_snapshot_and_keeps_no_push_on_disabled_layer(monkeypatch):
    payload = {"enabled": True, "groups": {"persist": [{"symbol": "SZ300001"}], "new": []}}
    calls: list[bool] = []

    def _fake_snapshot():
        calls.append(True)
        return payload

    monkeypatch.setattr(us, "FEISHU_SOURCE", "crosssection")
    monkeypatch.setattr(us.crosssection, "snapshot_payload", _fake_snapshot)

    assert us._feishu_payload(True) is payload
    assert us._feishu_payload(False) == {"enabled": False}
    assert calls == [True], "横截面关闭时不得取快照（保持旧行为：整体静默）"


def test_view_source_does_not_even_touch_crosssection_state(monkeypatch):
    def _boom():
        raise AssertionError("view 路由不得读横截面状态")

    monkeypatch.setattr(us, "FEISHU_SOURCE", "view")
    monkeypatch.setattr(us.crosssection, "snapshot_payload", _boom)
    assert us._feishu_payload(True) is None
