/**
 * 面板主体（v2「有温度的精致」）：标题栏 / 本轮读数带 / 侧边导航 / 可拖拽分栏 /
 * 四区块卡片 / 过门区 / 产品语言页脚 / 个股详情。
 *
 * 版面纪律（与终端同意图，纯只读镜像）：
 * - 区块**顺序与终端一致**，前端**不另行排序**（排序已在 `assemble.build_scan_view`
 *   完成，面板只渲染）。列头只吃服务端下发 `colSpec`。
 * - 面板**不新增**任何结论：没有短名单、没有综合判断、没有持仓建议。
 * - 路由只有「列表 / 个股详情」两页（`lib/router.ts` 的 hash 路由）；侧栏是锚点滚动，
 *   **不是**第二个路由器。
 * - `TITLES.*.full` 三串与 `hotSubtitle` / `offboardSubtitle` 模板逐字守卫
 *   （`test_panel_web_cols.py`），Python `scanner/view/model.py` 是逐字真源，不动。
 *
 * v2 落地的交互（全部是视图层，零新增请求、零新增业务字段、零新增依赖）：
 * - 侧栏图标化 + 折叠态 tooltip + 强选中色条，复用 `scrollMainTo` / `useActiveSection`；
 * - 卡片折叠 / 侧栏折叠 / 分段位置写 `lib/uiState.ts` 的单一 localStorage 键；
 * - 表格整行 hover + 「查看 →」+ Enter/Space 进详情；返回按钮 / Esc 返回并归还焦点；
 * - 过门区滑动分段（← → / Home / End）；状态胶囊多态 + 一句解释弹层；
 * - 空态用纯 CSS 图形 + 口径说明 + `—（本轮无数据）`；删掉右栏遗留空卡片。
 *
 * v3（契约 2→3）：载荷 `regions` 补齐了终端的两块 —— `onboard`（榜内异动段）与
 * `crosssection`（`≡` 横截面观察层）。故本区现在是**三段并列**（与终端一致）。
 * ⚠ 两个新键都是**可选**：重启回放会灌入旧的 schema=2 快照，缺键一律按空处理。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Group as PanelGroup, Panel, Separator as PanelResizeHandle, useDefaultLayout } from "react-resizable-panels";

import type { ColSpec, RegionsResponse, Row } from "./api/types";
import GatePanel from "./components/GatePanel";
import EmptyState from "./components/EmptyState";
import RegionCard from "./components/RegionCard";
import Sidebar, { NAV_ITEMS, type NavCounts } from "./components/Sidebar";
import StatusBar, { deriveStatus } from "./components/StatusBar";
import { useSnapshot } from "./lib/useSnapshot";
import { consumeOpener, goToList, useRoute } from "./lib/router";
import type { Profile } from "./lib/cols";
import { useUiState } from "./lib/uiState";
import Stock from "./pages/Stock";
import Tasks from "./pages/Tasks";

/**
 * 区块标题（设计规定文案，逐字守卫：`test_panel_web_cols.py::test_region_titles_match_terminal_wording`）。
 * 卡片头两级化 —— `short` 作视觉锚点、`full` 逐字渲染在弱化副行（守卫 grep 完整串，
 * 必须原样在此出现，不重措辞；`RegionCard` 会剥去 `◆ ` 前缀）。
 */
const TITLES = {
  pool: { short: "v1 池选", full: "◆ v1 池选 — 新票优先·类别优先·排名升序·资金流降序" },
  hist: { short: "v1 回捞", full: "◆ v1 回捞" },
  hot: { short: "沪深飙升", full: "◆ 沪深飙升 · 极有可能大涨" },
  mb: { short: "主板连扳启动点", full: "◆ 主板连扳启动点" },
} as const;

/** 段标题的括号正文：与 `scanner/view/model.py` 的 `hot_subtitle` / `offboard_subtitle` 逐字一致。 */
export const hotSubtitle = (n: number): string =>
  `（榜内创业板·当日动能+热度跃升（已涨）·排序=评分↓(排名上升35/涨幅25/价格15/量能25)·同分比排名上升·量比=上报原值·${n} 只）`;

export const offboardSubtitle = (n: number): string =>
  `（榜外创业板·非榜单来源·层级 T1=量先动·价未动 / T2=启动首日·排序=T2 启动首日→T1 量先动→量比→主力净占比·开盘 5 分内不产出·量比按市场前置系数去偏·${n} 只·观察段·未回测）`;

/** 榜内异动段（v3 补齐）：逐字 = `view.model.onboard_subtitle`。
 *  本段与榜外段**同门同层**，唯一差别是样本域从榜外换成榜内；只有 T1 一层
 *  （`T2=启动首日` 要求当日已涨，与本段「价未动」的前提互斥）。 */
export const onboardSubtitle = (n: number): string =>
  `（榜内创业板·榜单来源·层级 仅T1=量先动·价未动（T2=启动首日需已涨，与本段互斥）·排序=量比→主力净占比·开盘 5 分内不产出·量比按市场前置系数去偏·${n} 只·观察段·未回测·与榜外段同门同层）`;

const EMPTY_MARKS = { breakout: {}, beauty: {} };

/** 横截面层的**健康读数**（纯事实回显，不含任何评价）。
 *  数据来自 Python `crosssection.snapshot_payload()`，前端不重算任何阈值。 */
function csSummary(cs: NonNullable<RegionsResponse["regions"]["crosssection"]>): string {
  const parts: string[] = [];
  parts.push(`有效 ${cs.valid_rows ?? 0} 只`);
  parts.push(`缓冲 ${cs.buffer_depth ?? 0}/${cs.buffer_rounds ?? 0}`);
  if (typeof cs.p95 === "number") parts.push(`p95 ${cs.p95.toFixed(3)}`);
  parts.push(`信号 ${cs.signals ?? 0}`);
  // 隐藏数来自 Python 真源；终端不展示中间带/资金闸票时也会如实交代，网页版同步。
  if (typeof cs.hidden_mid === "number" && cs.hidden_mid > 0) {
    // hidden_mid 是「未进展示组」的补数（含轮次不足、组帽溢出、资金闸），不把它误说成单一原因。
    parts.push(`未进展示组 ${cs.hidden_mid}`);
  }
  if (typeof cs.hidden_flow === "number" && cs.hidden_flow > 0) {
    parts.push(`资金闸未展示 ${cs.hidden_flow}`);
  }
  if (typeof cs.hidden_pct === "number" && cs.hidden_pct > 0) {
    parts.push(`涨幅闸未展示 ${cs.hidden_pct}`);
  }
  if (typeof cs.hidden_noise === "number" && cs.hidden_noise > 0) {
    parts.push(`噪音闸未展示 ${cs.hidden_noise}`);
  }
  if (typeof cs.mkt_breadth === "number") {
    parts.push(`市场宽度 ${(cs.mkt_breadth * 100).toFixed(0)}%`);
  }
  if (typeof cs.divergence === "number") {
    parts.push(`跨源价差 ${cs.divergence.toFixed(2)}%${cs.divergence_ok === false ? " ⚠超容忍" : ""}`);
  } else {
    parts.push("跨源价差 未校验");
  }
  if (cs.sealed_skipped) parts.push(`已剔封板 ${cs.sealed_skipped}`);
  if (cs.state === "throttled") parts.push("本轮节流（沿用上轮）");
  if (cs.state === "stale") parts.push(`陈旧轮 ×${cs.stale_rounds ?? 0}`);
  if (cs.warmup) parts.push(`预热中 ${cs.buffer_depth ?? 0}/${cs.buffer_rounds ?? 0}`);
  return `（${parts.join(" · ")}）`;
}

/** 横截面层的口径正文（收进「口径 ▾」）：分组/判据/排序与终端 `≡` 块同源。 */
function csMouth(cs: NonNullable<RegionsResponse["regions"]["crosssection"]>): string {
  const pm = cs.persist_min ?? 0;
  return [
    `持续 = 当日累计 ≥${pm} 轮（先看这组）· 新进 = 本轮首现（单轮噪声高发，只看动静）· 中间 2~${Math.max(pm - 1, 0)} 轮不展示`,
    `判据：一致性（1m/3m/5m 是否同号）· 量价（放量是否伴随价格）· 轮次（当日出现过几轮）· 相对强度（该票涨幅 − 当轮 p95+ 全体涨幅中位）`,
    "排序：组内质量（全正·配合 > 全正·— > 其余）→ 分位档 → 轮次（升序：待得久反而更差）→ 分位 → 额涌 → 量比",
    // 阈值/语义由 Python 单源拼好后下发，不在这个文件里重拼（重拼即第二份口径）。
    ...(cs.display_flow_note ? [cs.display_flow_note] : []),
    ...(cs.display_pct_note ? [cs.display_pct_note] : []),
    ...(cs.display_noise_note ? [cs.display_noise_note] : []),
    ...(cs.pick_note ? [cs.pick_note] : []),
    "本层为并列观察层，与上升榜/主线/飞书口径解耦，不进任何回测口径",
  ].join(" · ");
}

function colsOf(snapshot: RegionsResponse, key: string): ColSpec[] {
  return snapshot.regions.cols?.[key] ?? [];
}

/**
 * 横截面层的分段（终端 `≡` 块的同构投影；段序与终端一致）。
 *
 * ⚠ 单独抽成函数而不是内联在 JSX 里：内联的 `...(cond ? [{profile: "crosssection"}] : [])`
 * 会把 `profile` 拓宽成 `string`（TS 报 TS2322），故此处显式标注 `Profile`。
 */
function csSegments(cs: NonNullable<RegionsResponse["regions"]["crosssection"]>): {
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
function nameFor(snapshot: RegionsResponse | null, symbol: string): string {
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

type RegionListProps = {
  snapshot: RegionsResponse;
  activeKey: string | null;
  collapsed: Record<string, boolean>;
  onToggle: (key: string) => void;
};

function RegionList({ snapshot, activeKey, collapsed, onToggle }: RegionListProps) {
  const marks = snapshot.regions.marks ?? EMPTY_MARKS;
  // ⚠ `onboard` / `crosssection` 是 v3 新键，**旧快照（schema=2）回放时缺省** ——
  // 缺省按空处理，绝不因此整页空白（重启回放正是这条路径）。
  const { main, hist, hot, offboard, crosssection, mainboard_launch } = snapshot.regions;
  const onboard = snapshot.regions.onboard ?? [];
  const flowFiltered = snapshot.ctx?.flowFiltered ?? 0;
  const warnings = snapshot.ctx?.warnings ?? [];

  return (
    <div className="flex flex-col gap-[22px]">
      {warnings.length > 0 ? (
        <div className="ctx-note" role="status">
          {warnings.map((w) => (
            <div key={w}>{w}</div>
          ))}
        </div>
      ) : null}
      {flowFiltered > 0 ? (
        <p className="ctx-note">资金流出已剔除 {flowFiltered} 只 · 全区域统一口径</p>
      ) : null}

      <RegionCard
        anchorId={NAV_ITEMS[0].key}
        title={TITLES.pool.short}
        fullTitle={TITLES.pool.full}
        tag="主线"
        specs={colsOf(snapshot, "pool")}
        rows={main}
        profile="pool"
        marks={marks}
        count={main.length}
        active={activeKey === NAV_ITEMS[0].key}
        collapsed={Boolean(collapsed[NAV_ITEMS[0].key])}
        onToggleCollapse={() => onToggle(NAV_ITEMS[0].key)}
      />

      <RegionCard
        anchorId={NAV_ITEMS[1].key}
        title={TITLES.hist.short}
        fullTitle={TITLES.hist.full}
        sub="（前若干交易日进过 v1 · 今日回调到位 · 与上方口径独立）"
        specs={colsOf(snapshot, "hist")}
        rows={hist}
        profile="hist"
        marks={marks}
        count={hist.length}
        foldWhenEmpty
        active={activeKey === NAV_ITEMS[1].key}
        collapsed={Boolean(collapsed[NAV_ITEMS[1].key])}
        onToggleCollapse={() => onToggle(NAV_ITEMS[1].key)}
      />

      <RegionCard
        anchorId={NAV_ITEMS[2].key}
        title={TITLES.hot.short}
        fullTitle={TITLES.hot.full}
        sub="（创业板 · 三段并列·互不排名 · 与上方主线口径独立）"
        tag="分段并列"
        specs={colsOf(snapshot, "hot")}
        rows={hot}
        profile="hot"
        marks={marks}
        count={hot.length + onboard.length + offboard.length}
        segments={[
          { title: "— 榜内飙升", note: hotSubtitle(hot.length), rows: hot, profile: "hot" },
          { title: "— 榜内异动", note: onboardSubtitle(onboard.length), rows: onboard, profile: "onboard" },
          { title: "— 榜外异动", note: offboardSubtitle(offboard.length), rows: offboard, profile: "offboard" },
        ]}
        active={activeKey === NAV_ITEMS[2].key}
        collapsed={Boolean(collapsed[NAV_ITEMS[2].key])}
        onToggleCollapse={() => onToggle(NAV_ITEMS[2].key)}
      />

      {/* 横截面观察层（v3）：并列层，与上面各区口径解耦；未启用/非交易时段整块不画。 */}
      {crosssection?.enabled ? (
        <RegionCard
          anchorId={NAV_ITEMS[3].key}
          title="≡ 横截面异动"
          sub={csSummary(crosssection)}
          mouth={csMouth(crosssection)}
          tag="并列观察层"
          specs={colsOf(snapshot, "crosssection")}
          rows={[]}
          profile="crosssection"
          marks={marks}
          count={(crosssection.groups?.persist?.length ?? 0) + (crosssection.groups?.new?.length ?? 0)
            + (crosssection.groups?.pick?.length ?? 0)}
          foldWhenEmpty
          segments={csSegments(crosssection)}
          active={activeKey === NAV_ITEMS[3].key}
          collapsed={Boolean(collapsed[NAV_ITEMS[3].key])}
          onToggleCollapse={() => onToggle(NAV_ITEMS[3].key)}
        />
      ) : null}

      {mainboard_launch?.enabled ? (
        <RegionCard
          anchorId={NAV_ITEMS[4].key}
          title={TITLES.mb.full}
          sub={`检查 ${mainboard_launch.checked ?? 0} 只主板榜票 · ${mainboard_launch.time ?? ""}`}
          mouth={mainboard_launch.note ?? ""}
          tag="观察段"
          specs={colsOf(snapshot, "crosssection")}
          rows={[]}
          profile="crosssection"
          marks={marks}
          count={mainboard_launch.rows?.length ?? 0}
          foldWhenEmpty
          segments={[
            {
              title: "— 待启动（结构成立·今日未拉升）",
              rows: mainboard_launch.pending ?? [],
              profile: "crosssection",
            },
            {
              title: "— 已启动（今日已拉升·确认）",
              rows: mainboard_launch.started ?? [],
              profile: "crosssection",
            },
          ]}
          active={activeKey === NAV_ITEMS[4].key}
          collapsed={Boolean(collapsed[NAV_ITEMS[4].key])}
          onToggleCollapse={() => onToggle(NAV_ITEMS[4].key)}
        />
      ) : null}
    </div>
  );
}

const MAIN_SCROLL_SELECTOR = "[data-scroll-root='main']";
const SIDE_SCROLL_SELECTOR = "[data-scroll-root='side']";

function scrollMainTo(key: string) {
  const el = document.getElementById(`anchor-${key}`);
  if (!el) return;
  const box = document.querySelector<HTMLElement>(MAIN_SCROLL_SELECTOR);
  if (!box) return;
  // ⚠ 四个坑（2026-10-19 实测，Electron 44 / Chromium；沿革见 git）：
  // 1. **不要**用 `box.scrollTo({behavior:"smooth"})`：这个环境里平滑滚动会被静默
  //    丢弃（`scrollTop` 一动不动、无报错）。瞬移赋值才可靠。
  // 2. **不要**用 rect 差值：点击那一刻容器可能还没布局完（右栏懒加载会改变
  //    高度），测出来的 delta 偏小，滚到半路就停。
  //    改用 `offsetTop` 沿 offsetParent 链累加到容器 —— 这是**布局坐标**，
  //    不受「当前滚到哪」影响，也不需要容器已滚动稳定。
  // 3. **不要**再叠 `scrollIntoView`：它会盖掉上面算好的 `scrollTop`。
  // 4. 8px 呼吸间距：区块标题不紧贴容器顶边。
  let top = 0;
  for (let n: HTMLElement | null = el; n && n !== box; n = n.offsetParent as HTMLElement | null) {
    top += n.offsetTop;
  }
  box.scrollTop = Math.max(0, top - 8);
}

/** 侧栏高亮：当前「正在看」的区块 = 主区里最后一个顶部已滚过容器 1/4 线的区块。
 *
 *  ⚠ 为什么**不用** IntersectionObserver（2026-10-19 实测否掉）：
 *  1. 主区与右栏是两个滚动容器、各有一套观察器，而右栏那个高容器里的
 *     `anchor-gate` 长期处于 intersecting ⇒ 它会把主区滚到哪都盖掉。
 *  2. `rootMargin` 负边距那条「带」在高容器里很难调。
 *  直接按滚动位置算「最后一个越过阈值线的区块」是确定性的，易验、易解释。
 *
 *  ⚠ 另两个必须配对的条件（少一个就静默失效，而这是纯交互退化、无测试会红）：
 *  - 首轮 `snapshot` 还是 null ⇒ 锚点**尚不存在**，用 `MutationObserver` 等它们挂上来；
 *  - 只监听**主区**容器的 scroll（`gate` 在右栏，由点击导航时直接置高亮）。
 */
function useActiveSection(keys: string[], viewKey: string): string | null {
  const [active, setActive] = useState<string | null>(null);
  const keysKey = keys.join(",");

  // ⚠ viewKey（列表 / 详情）必须进依赖：切到详情时主区滚动容器会**整体卸载**，
  //   切回列表时又是一个全新的 DOM 节点。若不在切换时重挂监听，滚动高亮会在
  //   第一次「详情 → 返回」之后永久停在旧值（纯交互退化，无测试会红）。
  useEffect(() => {
    // 详情视图里锚点会整体卸载：此时不挂 MutationObserver，否则它会随着 K 线
    // Canvas / 解读区的每次 DOM 变化反复唤醒，却永远等不到主区锚点出现。
    if (keys.length === 0 || viewKey === "stock") return;
    let mo: MutationObserver | null = null;
    let detach: (() => void) | null = null;

    const attach = (): boolean => {
      const box = document.querySelector<HTMLElement>(MAIN_SCROLL_SELECTOR);
      if (!box) return false;
      const anchors = keys
        .map((k) => ({ key: k, el: document.getElementById(`anchor-${k}`) }))
        .filter((a): a is { key: string; el: HTMLElement } => a.el !== null && box.contains(a.el));
      if (anchors.length === 0) return false;

      const recompute = () => {
        // 阈值线：容器顶部往下 1/4 处。区块顶部越过它即「已开始看这个区块」。
        const line = box.getBoundingClientRect().top + box.clientHeight * 0.25;
        let current: string | null = anchors[0].key;
        for (const a of anchors) {
          if (a.el.getBoundingClientRect().top <= line) current = a.key;
        }
        setActive(current);
      };

      recompute();
      box.addEventListener("scroll", recompute, { passive: true });
      window.addEventListener("resize", recompute);
      detach = () => {
        box.removeEventListener("scroll", recompute);
        window.removeEventListener("resize", recompute);
      };
      return true;
    };

    if (!attach()) {
      // 锚点还没渲染出来（首轮快照未到）：等 DOM 长出它们再挂监听，挂上即断开。
      mo = new MutationObserver(() => {
        if (attach()) {
          mo?.disconnect();
          mo = null;
        }
      });
      mo.observe(document.body, { childList: true, subtree: true });
    }

    return () => {
      detach?.();
      mo?.disconnect();
    };
  }, [keys, keysKey, viewKey]);

  return active;
}

/** 主区分栏的 id：`useDefaultLayout` 用它把「用户拖出来的宽度」存进 localStorage。 */
const PANEL_GROUP_ID = "rts-panel-main";
/** 窄屏阈值：与原型 `@media (max-width:1180px)` 同值。
 *  低于它时**不再**用可拖拽分栏（右栏会被挤到 200px 左右，标题竖排成一行一个字，
 *  实测 1032px 下「飞书过门 — 下一张卡会推什么」被折成 6 行且被裁断）——
 *  改为单列：主区在上、过门整块落到主区下方同一条滚动流里。 */
const NARROW_QUERY = "(max-width: 1180px)";

function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== "undefined" ? window.matchMedia(NARROW_QUERY).matches : false,
  );
  useEffect(() => {
    const mq = window.matchMedia(NARROW_QUERY);
    const onChange = (e: MediaQueryListEvent) => setNarrow(e.matches);
    mq.addEventListener("change", onChange);
    setNarrow(mq.matches);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return narrow;
}

/**
 * 右侧「过门」侧栏。
 * **删掉了 `StatsCharts`**（Recharts 懒加载那块）：它把 `gate.stats` 的同一组七个
 * 数字用「条形图 + 饼图 + 明细表」画了三遍，右栏本来就窄，三重冗余只是消耗纵向
 * 空间；且它为了占位饼图把 bundle 拖大 330KB。同一组数字在 `GatePanel` 的紧凑账目区
 * 一处展示，不再重复；右栏顶部的空占位容器也一并移除。
 */
export default function App() {
  const route = useRoute();
  const { snapshot, error } = useSnapshot();
  const [now, setNow] = useState(() => Date.now());
  const { ui, update, toggleCard } = useUiState();
  const [statusOpen, setStatusOpen] = useState(false);
  const pillRef = useRef<HTMLButtonElement | null>(null);

  // 分栏宽度持久化（react-resizable-panels v4：`defaultLayout` + `onLayoutChanged`）。
  // 只存 layout，不存任何业务状态。
  const { defaultLayout, onLayoutChanged } = useDefaultLayout({ id: PANEL_GROUP_ID });
  const narrow = useNarrow();

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const configured = snapshot?.ctx?.config?.refreshInterval;
  const intervalMs = (typeof configured === "number" && configured > 0 ? configured : 60) * 1000;
  const status = deriveStatus(snapshot, error, intervalMs, now);

  const navKeys = useMemo(() => NAV_ITEMS.map((i) => i.key), []);
  const active = useActiveSection(navKeys, route.name);
  // `gate` 锚点在右栏（不在主滚动容器里），主区的 scroll 监听算不到它 ⇒ 点导航
  // 进 gate 时直接置高亮，避免「滚到了却不高亮」。
  const [gateActive, setGateActive] = useState(false);

  // 导航计数徽章 / 读数带区块计数：四个区块的行数（纯计数事实，来自载荷本身，零重算）。
  const counts = useMemo<NavCounts>(() => {
    const r = snapshot?.regions;
    return {
      pool: r?.main.length ?? 0,
      hist: r?.hist.length ?? 0,
      hot: (r?.hot.length ?? 0) + (r?.onboard?.length ?? 0) + (r?.offboard.length ?? 0),
      cs: (r?.crosssection?.groups?.persist?.length ?? 0) + (r?.crosssection?.groups?.new?.length ?? 0),
      mb: r?.mainboard_launch?.rows?.length ?? 0,
      gate: r?.gate.stats.passed ?? 0,
    };
  }, [snapshot]);

  const scrollToSection = useCallback((key: string) => {
    if (key === "gate") {
      setGateActive(true);
      // `飞书过门` 对应右栏卡片，滚右栏到顶（不在主区滚动容器里）。
      const side = document.querySelector<HTMLElement>(SIDE_SCROLL_SELECTOR);
      if (side) {
        side.scrollTop = 0;
        return;
      }
      // 窄屏没有右栏（过门整块落在主区下面）⇒ 退回主区锚点滚动。
      scrollMainTo("gate");
      return;
    }
    setGateActive(false);
    scrollMainTo(key);
  }, []);
  const activeKey = gateActive ? "gate" : active;

  // `gate` 的高亮是「点击后的短暂覆盖」（设计 §5.6：短暂锁定后高亮跟随滚动）。
  // 用户一旦重新滚主区，就交还给 useActiveSection 的滚动高亮；否则 gate 会
  // 永久占住高亮，回看上面三张卡片时侧栏仍亮着「飞书过门」。
  // 只监听主区容器：gate 导航滚的是右栏，不会触发这里的清除。
  useEffect(() => {
    const box = document.querySelector<HTMLElement>(MAIN_SCROLL_SELECTOR);
    if (!box) return;
    const clear = () => setGateActive(false);
    box.addEventListener("scroll", clear, { passive: true });
    return () => box.removeEventListener("scroll", clear);
  }, [snapshot, route.name]);

  // Esc：优先关状态弹层并归还焦点，其次从详情返回列表。统一入口，避免双监听抢事件。
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (statusOpen) {
        e.preventDefault();
        setStatusOpen(false);
        pillRef.current?.focus();
      } else if (route.name === "stock" || route.name === "tasks") {
        e.preventDefault();
        goToList();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [statusOpen, route.name]);

  // 回到列表时把焦点还给来源行 / 门内按钮（详情 → 列表这一次）。
  const prevRoute = useRef(route.name);
  useEffect(() => {
    const wasStock = prevRoute.current === "stock";
    prevRoute.current = route.name;
    if (route.name !== "list" || !wasStock) return;
    const id = consumeOpener();
    if (!id) return;
    const raf = requestAnimationFrame(() => {
      document.getElementById(id)?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(raf);
  }, [route.name]);

  const stockName = route.name === "stock" ? nameFor(snapshot, route.symbol) : "";

  return (
    <div className="app-shell">
      <StatusBar
        snapshot={snapshot}
        error={error}
        intervalMs={intervalMs}
        now={now}
        statusOpen={statusOpen}
        onStatusToggle={() => setStatusOpen((v) => !v)}
        onStatusClose={() => setStatusOpen(false)}
        pillRef={pillRef}
      />

      {/* ── 本轮读数带：哪一轮 / 是否新鲜 / 本轮各区块多少只（只用已有快照字段） ── */}
      <section className="readout" aria-label="本轮读数">
        {route.name === "stock" ? (
          <>
            <div className="readout-metrics">
              <div className="metric">
                <span className="metric-label">当前视图</span>
                <span className="metric-value" style={{ fontSize: 16 }}>个股</span>
              </div>
            </div>
            <div className="readout-divider" />
            <div className="round-copy">
              <div className="round-line">
                个股 <span className="mono">{route.symbol}</span>
                {stockName ? <span> {stockName}</span> : null}
              </div>
              {/* v4：说明句收进页脚，读数带只留读数本身（见下方 footer 注释）。 */}
            </div>
            <div className="readout-end">
              <span className="scope-chip"><i />本机回环 127.0.0.1</span>
              <span className="round-pill">{snapshot ? `seq ${snapshot.seq}` : "seq —"}</span>
            </div>
          </>
        ) : (
          <>
            <div className="readout-metrics">
              <div className="metric">
                <span className="metric-label">池选</span>
                <span className="metric-value">{counts.pool}<small>行</small></span>
              </div>
              <div className="metric">
                <span className="metric-label">过门通过</span>
                <span className="metric-value is-brand">{counts.gate}<small>只</small></span>
              </div>
            </div>
            <div className="readout-divider" />
            <div className="round-copy">
              <div className="round-line">
                本轮轮次 <span className="mono">{snapshot ? `${snapshot.date} ${snapshot.time}` : "—"}</span>
                {" · "}<span className="mono">seq {snapshot ? snapshot.seq : "—"}</span>
                {snapshot ? ` · ${status.session}` : ""}
              </div>
              {/* v4：这行 11px 灰字原本横贯读数带中部，是全页最长的一句，
                却只重复页脚已有的口径说明（且把读数挤到右边）。已移入页脚。 */}
            </div>
            {/* ⚠ v4：删掉原有的四颗 `r-chip`。
                它们与侧栏导航的计数徽章是**同一组数字**（同一 `counts` 来源），
                同屏出现两次、相隔不到 300px，还各自带一套样式 ⇒ 读者要判断
                「这两个 13 是不是同一件事」。计数归侧栏徽章唯一持有（它是常驻导航，
                滚动时一直可见）；读数带只留「本轮几个数」这一件事。 */}
            {/* ⚠ v4：右端原先挤了三个 pill（AI 分析 / 本机回环 / 状态·seq），
                与顶栏状态胶囊、页脚又名三处重复。现在只留「AI 分析」入口；
                新鲜度与 seq 由顶栏那颗状态胶囊唯一承担（`freshLabel` 随之删除）。 */}
            <div className="readout-end">
              <a className="tasks-entry" href="#/tasks">AI 分析</a>
            </div>
          </>
        )}
      </section>

      {route.name === "tasks" ? (
        <Tasks />
      ) : route.name === "stock" ? (
        /* 详情视图沿用同一个壳：隐藏侧栏与右栏，避免「单只股票」与「本轮卡片集合」混屏。 */
        <div className="workspace detail-workspace">
          <Stock symbol={route.symbol} name={stockName || undefined} />
        </div>
      ) : (
        <div className="workspace">
          {/* ── 侧边导航（可折叠，图标 + tooltip + 选中品牌色条）────────────── */}
          <Sidebar
            active={activeKey}
            onNavigate={scrollToSection}
            counts={counts}
            collapsed={ui.sidebarCollapsed}
            onToggle={() => update({ sidebarCollapsed: !ui.sidebarCollapsed })}
          />

          {/* ── 主区：区块列表 + 右侧「过门」侧栏，可拖拽分栏 ── */}
          {snapshot && narrow ? (
            /* 窄屏：单列滚动（主区 + 过门同流），不用分栏（理由见 NARROW_QUERY 注释）。 */
            <main className="main-scroll h-full min-h-0 min-w-0 flex-1" data-scroll-root="main">
              <RegionList
                snapshot={snapshot}
                activeKey={activeKey}
                collapsed={ui.collapsed}
                onToggle={toggleCard}
              />
              <div className="narrow-gate">
                <GatePanel
                  gate={snapshot.regions.gate}
                  regions={{
                    main: snapshot.regions.main,
                    hist: snapshot.regions.hist,
                    hot: snapshot.regions.hot,
                    onboard: snapshot.regions.onboard ?? [],
                    offboard: snapshot.regions.offboard,
                  }}
                  tab={ui.gateTab}
                  onTabChange={(tab) => update({ gateTab: tab })}
                  active={activeKey === "gate"}
                  collapsed={Boolean(ui.collapsed.gate)}
                  onToggleCollapse={() => toggleCard("gate")}
                />
              </div>
            </main>
          ) : snapshot ? (
            <PanelGroup
              id={PANEL_GROUP_ID}
              orientation="horizontal"
              defaultLayout={defaultLayout}
              onLayoutChanged={onLayoutChanged}
              className="min-w-0 flex-1"
            >
              {/* Panel 自身是 flex 容器：内层 `<main>` 必须 `min-h-0` 才会被高度约束，
                  否则它会「内容多高就多高」地把 Panel 撑高、页面整体滚（分栏就废了）。 */}
              <Panel id="main-table" minSize={45} defaultSize={74} className="overflow-hidden">
                <main className="main-scroll h-full min-h-0" data-scroll-root="main">
                  <RegionList
                    snapshot={snapshot}
                    activeKey={activeKey}
                    collapsed={ui.collapsed}
                    onToggle={toggleCard}
                  />
                </main>
              </Panel>
              <PanelResizeHandle className="panel-resize" />
              <Panel id="side-stats" minSize={18} defaultSize={26} className="overflow-hidden">
                <aside className="side-scroll h-full min-h-0" data-scroll-root="side">
                  <GatePanel
                    gate={snapshot.regions.gate}
                    regions={{
                      main: snapshot.regions.main,
                      hist: snapshot.regions.hist,
                      hot: snapshot.regions.hot,
                      onboard: snapshot.regions.onboard ?? [],
                      offboard: snapshot.regions.offboard,
                    }}
                    tab={ui.gateTab}
                    onTabChange={(tab) => update({ gateTab: tab })}
                    active={activeKey === "gate"}
                    collapsed={Boolean(ui.collapsed.gate)}
                    onToggleCollapse={() => toggleCard("gate")}
                  />
                </aside>
              </Panel>
            </PanelGroup>
          ) : (
            /* 首轮未上报 / 服务无响应：沿用「不白屏」语义，换成完整版面空态。 */
            <main className="workspace-empty min-w-0 flex-1">
              <div className="region-card" style={{ maxWidth: 560 }}>
                <div className="region-head">
                  <span className="card-accent" aria-hidden="true" />
                  <div className="card-title-wrap">
                    <h2 className="region-title">
                      {error ? `本地服务无响应（${error}）` : "等待扫描器首轮上报"}
                    </h2>
                    <p className="region-fulltitle">
                      {error ? "本机服务暂时未响应；尚无已读取到的快照可呈现。" : "扫描器在本机运行"}
                    </p>
                  </div>
                </div>
                <EmptyState note="扫描器在本机运行；首轮快照到达后本页自动呈现，页面每 60s 读取一次。" />
              </div>
            </main>
          )}
        </div>
      )}

      {/* ⚠ v4：页脚是「数据说明」不是「轮次第三次播报」。
          原先右侧又写一遍 `date time · seq`，与顶栏 + 读数带三处重复，
          且让页脚只剩重复内容。现在页脚只留「来源 / 读取节奏 / 口径边界 / 契约版本」，
          轮次与 seq 归读数带与状态胶囊唯一持有。 */}
      <footer className="footer">
        <span>数据来源：本机扫描器最后一轮快照 · 本机回环 127.0.0.1</span>
        <span className="sep" />
        <span>每 {Math.round(intervalMs / 1000)}s 读取一次</span>
        <span className="sep" />
        <span>轮次、时段与区块口径随快照呈现</span>
        <span className="right">数据契约 v3 · 本机只读镜像</span>
      </footer>
    </div>
  );
}
