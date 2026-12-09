"""分析 round_profile.jsonl：按阶段聚合每轮耗时，定位瓶颈。

配合 RTS_ROUND_PROFILE=1 运行扫描器产生的埋点文件使用。
纯只读，不碰生产实例。

用法：
    python scripts/analyze_round_profile.py             # 全部轮次
    python scripts/analyze_round_profile.py --last 10   # 最近 10 轮
    python scripts/analyze_round_profile.py --skip 3    # 跳过前 3 轮（预热）
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from scanner.config import LOG_DIR  # noqa: E402

PROFILE_FILE = Path(LOG_DIR) / "round_profile.jsonl"


def main() -> int:
    ap = argparse.ArgumentParser(description="分析扫描器分阶段耗时")
    ap.add_argument("--last", type=int, help="只看最近 N 轮")
    ap.add_argument("--skip", type=int, default=0, help="跳过前 N 轮（预热）")
    args = ap.parse_args()

    if not PROFILE_FILE.exists():
        print(f"  无埋点文件 {PROFILE_FILE}（确认 RTS_ROUND_PROFILE=1 且扫描器已跑过几轮）")
        return 1

    rows = []
    for line in PROFILE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    rows = rows[args.skip :]
    if args.last:
        rows = rows[-args.last :]
    if not rows:
        print("  无有效轮次")
        return 1

    # 每阶段的样本（只对真正执行了该阶段的轮次取平均）
    stage_vals: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        for k, v in r.get("stages", {}).items():
            if isinstance(v, (int, float)):
                stage_vals[k].append(float(v))
    totals = [float(r.get("total_ms", 0)) for r in rows]

    print(f"  分阶段耗时  |  {len(rows)} 轮  |  来源 {PROFILE_FILE}")
    print(f"  {'─' * 70}")
    print(f"  {'阶段':<20} {'出现轮':>6} {'均值ms':>9} {'中位ms':>9} {'最大ms':>9} {'占比':>7}")
    print(f"  {'─' * 70}")
    total_mean = statistics.mean(totals) if totals else 1.0
    # 按均值降序，先看大头
    ranked = sorted(stage_vals.items(), key=lambda kv: -statistics.mean(kv[1]))
    for name, vals in ranked:
        m = statistics.mean(vals)
        print(
            f"  {name:<20} {len(vals):>6} {m:>9.0f} "
            f"{statistics.median(vals):>9.0f} {max(vals):>9.0f} {m / total_mean * 100:>6.1f}%"
        )
    print(f"  {'─' * 70}")
    print(f"  轮总耗时: 均值 {statistics.mean(totals):.0f}ms  中位 {statistics.median(totals):.0f}ms  "
          f"max {max(totals):.0f}ms")
    print("  ⚠ 阶段为相邻 mark 的链式差值；占比按出现该阶段的轮次均值 / 轮总均值，仅供定位大头。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
