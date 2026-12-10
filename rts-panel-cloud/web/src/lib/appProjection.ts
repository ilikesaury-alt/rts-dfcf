/**
 * 面板展示投影：从 App.tsx 抽离的纯读函数（零 hooks / 零副作用）。
 *
 * 为什么只抽这三个：Python 守卫 tests/test_panel_web_cols.py 按文件读取 App.tsx，
 * 逐字检查段标题模板 / cs.* 载荷字段 / TITLES 文案——那些必须留原地，
 * 否则守卫与实现分离。本文件只放无守卫绑定的投影。
 */

import type { ColSpec, RegionsResponse, Row } from "../api/types";
import type { Profile } from "./cols";

export function colsOf(snapshot: RegionsResponse, key: string): ColSpec[] {
  return snapshot.regions.cols?.[key] ?? [];
}

/**
 * 横截面层的分段（终端 `≡` 块的同构投影；段序与终端一致）。
 *
 * ⚠ 单独抽成函数而不是内联在 JSX 里：内联的 `...(cond ? [{profile: "crosssection"}] : [])`
 * 会把 `profile` 拓宽成 `string`（TS 报 TS2322），故此处显式标注 `Profile`。
 */
export function csSegments(cs: NonNullable<RegionsResponse["regions"]["crosssection"]>): {
  title: string;
  note?: string;
  rows: Row[];
  profile: Profile;
}[] {
  const segs: { title: string; note?: string; rows: Row[]; profile: Profile }[] = [
    {
      title: `— 持续（当日 ≥${cs.persist_min ?? 0} 轮 · 先看这组）`,
      rows: cs.groups?.persist ?? [],
      profile: "crosssection",
    },
    {
      title: "— 新进（本轮首现 · 单轮噪声高发，只看动静）",
      rows: cs.groups?.new ?? [],
      profile: "crosssection",
    },
  ];
  if (cs.pick_enabled) {
    segs.push({
      title: "— 今日优选（在榜≥30轮·涨幅<8% · 按在榜降序 · 不足不硬凑）",
      rows: cs.groups?.pick ?? [],
      profile: "crosssection",
    });
  }
  return segs;
}

/** 个股名称：从本轮快照的行集合里读展示名（纯展示读，不新增请求/不重算口径）。 */
export function nameFor(snapshot: RegionsResponse | null, symbol: string): string {
  if (!snapshot) return "";
  const r = snapshot.regions;
  const all = [
    ...r.main,
    ...r.hist,
    ...r.hot,
    ...(r.onboard ?? []),
    ...r.offboard,
    ...r.gate.main,
    ...r.gate.hist,
    ...r.gate.hot,
    ...r.gate.offboard,
  ];
  for (const row of all) {
    const sym = (typeof row.symbol === "string" ? row.symbol : typeof row.code === "string" ? row.code : "") as string;
    if (sym === symbol && typeof row.name === "string") return row.name;
  }
  return "";
}
