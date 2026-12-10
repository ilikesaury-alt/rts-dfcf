"""research 输入单源（`__main__._prepare_research_inputs`）测试。

守 2026-12-08 修掉的两个漂移：
  1. cs-* 源 origin 经 agent 白名单被静默改写成「终端面板最近一次打印的原文」；
  2. `@materials` 与正式运行 features 一处 backfill、一处不 backfill。
"""

from __future__ import annotations

import argparse
from datetime import datetime

import pytest

from scanner.ai_digest.__main__ import _prepare_research_inputs, _research_origin
from scanner.ai_digest.agent import build_research_prompt
from scanner.ai_digest.cs_source import _snapshot_caveat
from scanner.ai_digest.panel import PanelRegion, PanelSnapshot


@pytest.mark.parametrize(
    "source, expected",
    [
        ("cs-terminal", "横截面终端持续组投影"),
        ("cs-pick", "横截面今日优选回放"),
    ],
)
def test_cs_origin_survives_prompt_builder(source: str, expected: str) -> None:
    """origin 必须与 agent 的 `_cs_origins` 白名单逐字一致，否则被静默改写。"""
    snap = PanelSnapshot(
        date="2026-12-08",
        time="14:57",
        regions=(
            PanelRegion(
                title="横截面异动",
                columns=("代码", "现价"),
                rows=({"symbol": "SZ300001", "name": "票A", "现价": "10.00"},),
                note="只读 v_cs_intraday（无次日标签）",
            ),
        ),
    )
    prompt = build_research_prompt([], _research_origin(source), panel=snap)
    assert prompt.splitlines()[0].startswith(f"以下是{expected}（")
    assert "终端面板最近一次打印的原文" not in prompt


def test_panel_origin_mapping() -> None:
    """非横截面源保持原有映射，不因本次重构改变。"""
    assert _research_origin("panel") == "终端面板原文"
    assert _research_origin("demo") == "内置样例"
    assert _research_origin("未知源") == "终端面板原文"


def test_features_use_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    """预加载必须 backfill=True —— 陈旧票联网补取真值，自检与正式同源。"""
    calls: list[dict[str, object]] = []

    def fake_build_features(conn: object, symbols: list[str], **kwargs: object) -> dict[str, object]:
        calls.append({"symbols": symbols, "kwargs": kwargs})
        return {}

    monkeypatch.setattr("scanner.ai_digest.features.build_features", fake_build_features)
    args = argparse.Namespace(prefetch_features=True, brief=False)
    info = {"source": "cs-terminal", "rows": [{"symbol": "SZ300001"}], "panel": None}
    panel, rows, feats, prompt = _prepare_research_inputs(object(), info, args)
    assert panel is None
    assert rows == [{"symbol": "SZ300001"}]
    assert feats == {}
    assert calls == [{"symbols": ["SZ300001"], "kwargs": {"backfill": True, "as_of": None}}]
    assert "SZ300001" in prompt


def test_snapshot_caveat_carries_age_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """③④：note 原样进提示词，必须带数据龄期 + 「快照当时值」声明。"""
    monkeypatch.setattr(
        "scanner.ai_digest.source.now_beijing", lambda: datetime(2026, 12, 9, 15, 0)
    )
    same_day = _snapshot_caveat("2026-12-09", "14:57")
    assert "数据 3 分钟前" in same_day
    assert "非实时报价" in same_day
    assert "未必是最新轮" not in same_day

    stale = _snapshot_caveat("2026-12-08", "14:57", last_entry=True)
    assert "1 天前，非实时" in stale
    assert "未必是最新轮" in stale


def test_cs_origin_uses_projection_note_label() -> None:
    """横截面投影区的 note 标签不许再写「面板原文」（上一 bug 的同源残留）。"""
    snap = PanelSnapshot(
        date="2026-12-09",
        time="14:57",
        regions=(
            PanelRegion(
                title="横截面异动",
                columns=("代码", "现价"),
                rows=({"symbol": "SZ300001", "name": "票A", "现价": "10.00"},),
                note="只读 v_cs_intraday（无次日标签）",
            ),
        ),
    )
    cs_prompt = build_research_prompt([], "横截面终端持续组投影", panel=snap)
    assert "本区口径（投影快照）" in cs_prompt
    assert "本区口径（面板原文）" not in cs_prompt

    panel_prompt = build_research_prompt([], "终端面板原文", panel=snap)
    assert "本区口径（面板原文）" in panel_prompt


def test_b_segment_origins_are_not_labeled_as_panel() -> None:
    """print/view/log 是 B 段快照，不得标成「终端面板原文」。

    标错会让模型把「榜外几行」当成人看到的整份面板，进而用错排序口径
    （面板是 v1 池选/飙升三段的口径，B 段没有任何排名量）。
    """
    for src in ("print", "view", "log"):
        origin = _research_origin(src)
        assert "面板原文" not in origin, origin
        assert "榜外异动段" in origin, origin
