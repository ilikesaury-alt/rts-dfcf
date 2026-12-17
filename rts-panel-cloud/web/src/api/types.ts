/**
 * 上报载荷的前端类型 —— 与 `worker/src/serialize.ts` **逐字段对齐**（design §5.1）。
 *
 * ⚠ 这是**手抄镜像**，不是自动生成。改契约必须双端同改：
 *   本地 `scanner/panel_serialize.py` ⇄ 云端 `worker/src/serialize.ts` ⇄ 本文件。
 *   漂移由 `tests/test_panel_contract.py` 守着（它直接读云端源码做对照）。
 *
 * ⚠ 行数据 `Row` 刻意保持 `Record<string, unknown>`：行的字段来自
 *   `RecommendationRow` / 各区候选的**异构**结构（design §5.3），前端不逐字段声明。
 *   取值一律经 `lib/cols.ts` 的 colSpec 驱动，而不是在这里枚举。
 */

export type GateStats = {
  total: number;
  passed: number;
  tier_a: number;
  tier_b: number;
  tier_c_fallback: number;
  vetoed: number;
  dropped_no_fallback: number;
};

/** 扁平标量行（五区块同构）。 */
export type Row = Record<string, unknown>;

/** 列定义投影，由云端随 `/api/regions` 下发（D7 列头单源化）。 */
export type ColSpec = {
  key: string;
  label: string;
  align: string;
  width: number;
};

export type Gate = {
  main: Row[];
  hist: Row[];
  hot: Row[];
  offboard: Row[];
  stats: GateStats;
};

/** 横截面观察层（v3，`crosssection.snapshot_payload` 原样下发；前端不重算）。 */
export type CrossSection = {
  enabled: boolean;
  state?: string | null;
  time?: string;
  valid_rows?: number;
  buffer_depth?: number;
  buffer_rounds?: number;
  p95?: number;
  signals?: number;
  divergence?: number | null;
  divergence_ok?: boolean | null;
  sealed_skipped?: number;
  warmup?: boolean;
  stale_rounds?: number;
  persist_min?: number;
  top_persist?: number;
  top_new?: number;
  display_flow_min?: number;
  display_pct_max?: number;
  hidden_mid?: number;
  hidden_flow?: number;
  hidden_pct?: number;
  /** 噪音排除闸（逆势/全负/过热）剔掉的票数；剔除必留痕。 */
  hidden_noise?: number;
  /** 当轮 p95+ 榜外票涨幅中位（相对强度基准）；普涨日相对信号失效。 */
  mkt_median?: number;
  /** 当轮 p95+ 榜外票上涨家数占比（0~1）。 */
  mkt_breadth?: number;
  /** Python `crosssection._flow_gate_note` 生成的人读说明；前端原样渲染，不重拼。 */
  display_flow_note?: string;
  /** Python `crosssection._pct_gate_note` 生成的人读说明；前端原样渲染，不重拼。 */
  display_pct_note?: string;
  /** Python `crosssection._noise_gate_note` 生成的人读说明；前端原样渲染，不重拼。 */
  display_noise_note?: string;
  /** 今日优选池是否启用（`RTS_CS_PICK=0` 关闭）。 */
  pick_enabled?: boolean;
  /** 今日优选池成员数。 */
  pick_count?: number;
  /** Python `crosssection_daily.pick_note` 单源生成；前端原样渲染，不重拼。 */
  pick_note?: string;
  groups?: {
    persist: Row[];
    new: Row[];
    /** 今日优选池（每轮实时重算；行内是**当轮**值，非历史快照）。 */
    pick?: Row[];
  };
};

/** 主板连扳启动点观察区（Python `mainboard_launch_watch.snapshot_payload` 原样下发）。 */
export type MainboardLaunch = {
  enabled: boolean;
  time?: string;
  /** 洗盘池样本总数（未截断；`checked` 是本轮核对只数）。 */
  pool_total?: number;
  /** 本轮核对只数（洗盘池候选，截断后）。 */
  checked?: number;
  /** 去重后命中总数（展示集 `rows` 是前 `MBL_TOP_N` 只）。 */
  hits?: number;
  /** 各源命中之和（含跨源重复）。 */
  source_hits?: number;
  stale?: boolean;
  /** 块头摘要（与终端首行同源；前端原样渲染，不重拼）。 */
  summary?: string;
  note?: string;
  /** 形态分布（A~G 共 7 类，纯展示不过滤）。 */
  form_histogram?: string;
  /** 待启动：结构成立·今日未拉升。 */
  pending?: Row[];
  /** 已启动：今日已拉升·确认。 */
  started?: Row[];
  /** 行情未就绪（批量报价未覆盖，不判阶段）。 */
  unready?: Row[];
  /** 展示集（去重排序后前 N 只，与终端同顺序）。 */
  rows?: Row[];
  /** 分源统计与展示集归属（`rows` 只含该源贡献的展示行）。 */
  sources?: Record<
    string,
    { candidates: number; hits: number; shown: number; stale: boolean; note?: string; rows: Row[] }
  >;
  /** 相邻 f62 快照增量为资金异动告警的记录（只展示，不剔除候选）。 */
  flow_surge?: Record<string, unknown>[];
};

export type Regions = {
  main: Row[];
  hist: Row[];
  hot: Row[];
  /**
   * 榜内异动段（v3）。**可选**：旧快照（schema=2）回放时没有这个键 ——
   * 面板必须照常显示其余区块，不得因此整页空白。
   */
  onboard?: Row[];
  offboard: Row[];
  /** 横截面观察层（v3）；`undefined` / `enabled:false` = 未启用或非交易时段。 */
  crosssection?: CrossSection;
  mainboard_launch?: MainboardLaunch;
  gate: Gate;
  cols?: Record<string, ColSpec[]>;
  /**
   * 行尾标记。键是 `"sym|cat"` 字符串 —— 本地已把 tuple 键转好
   * （`panel_serialize._marks`），前端**不要**再自己拼。
   */
  marks?: {
    breakout: Record<string, boolean | string>;
    beauty: Record<string, string>;
  };
};

export type Ctx = {
  marketIdxPct: number | null;
  weak: boolean | null;
  flowFiltered: number;
  warnings: string[];
  ruleResult?: unknown;
  config?: Record<string, unknown>;
};

export type Stock = {
  klineDate: string;
  /** `[date, open, close, low, high, volume][]` —— **注意 close 在 low/high 之前**（ECharts 约定）。 */
  kline: number[][];
  appearances: Row[];
};

/** 完整上报载荷（`/api/regions` 不返回 stocks，故其响应另有类型）。 */
export type Payload = {
  schema: number;
  /** 仅供展示；「取最新一轮」是云端的事，前端不据此排序。 */
  seq: number;
  date: string;
  time: string;
  durationMs: number;
  regions: Regions;
  ctx: Ctx;
  stocks: Record<string, Stock>;
};

/** `/api/regions` 响应。**不含 stocks** —— 列表页不碰 K 线（D4）。 */
export type RegionsResponse = {
  date: string;
  time: string;
  seq: number;
  ingestedAt?: string;
  regions: Regions;
  ctx: Ctx;
};

/** `/api/meta` 响应。无快照时 `ready=false` 且为 **200**（不是 404）。 */
export type MetaResponse = {
  ready: boolean;
  date: string | null;
  time: string | null;
  seq: number | null;
  ingested_at?: string | null;
};

/** `/api/stock/{symbol}/kline` 响应（T4.1 实现，此处先定型）。 */
export type KlineResponse = {
  symbol: string;
  klineDate: string;
  kline: number[][];
  appearances: Row[];
  /** 该票在本轮的评分分解；非 v1 票没有 → 详情页显「无评分分解」。 */
  scoreBreakdown?: Record<string, number> | null;
};

/** 解读素材项（服务端确定性组装；`id` 是稳定键，`label`/`value` 直接展示）。 */
export type ExplainMaterial = { id: string; label: string; value: string };

/**
 * `GET /api/ai-explain?symbol=` 响应（E2，ADR 0001）。
 *
 * ⚠ `label`（“仅解读，非投资建议”）**恒由服务端给**，前端只渲染、不自行拼写 ——
 *   前端自拼就能被改成任意文案，红线标签必须单源在服务端。
 *   `redlined=true` 表示模型输出触红线被整段替换（`text` 已是拒答文案）。
 */
export type ExplainResponse = {
  symbol: string;
  label: string;
  text: string;
  redlined: boolean;
  cached: boolean;
  materials: ExplainMaterial[];
  /** 缺失的来源（如 `kline` / `appearances` / `regionRow`）。 */
  missing: string[];
  /** 素材来自哪一轮快照（null = 该票只在上报的 K 线缓存里）。 */
  generatedFrom: { date: string; time: string; klineDate: string | null } | null;
};
/** 统一响应信封（`error.ts`）：成功 `{ok:true,data}`，失败 `{ok:false,error}`。 */
export type Envelope<T> = { ok: true; data: T } | { ok: false; error: { code: string; message: string } };

/**
 * 云端错误码（design §8 错误表）。**前端按码分支，不解析 message 文案** ——
 * 文案会改，码不会。
 */
export type ApiErrorCode =
  | "UNAUTHORIZED" // E3  密钥错
  | "SCHEMA_MISMATCH" // E4  上报端 schema 不符
  | "BAD_REQUEST" // E9  参数非法
  | "RANGE_EXCEEDED" // E9  days 越界
  | "NOT_IN_REPORT" // E10 票不在 kline_cache
  | "AI_UNAVAILABLE" // 模型服务未配置（503，未出网）
  | "AI_UPSTREAM" // 模型服务调用失败（502）
  | "AI_RATE_LIMITED" // 同标的出网冷却中（429）
  | "NO_SNAPSHOT" // E11 date 无快照
  | "CORRUPT_SNAPSHOT" //     payload 损坏
  | "NOT_FOUND" //  无此端点
  | "INTERNAL"
  | "NETWORK" //     自造：请求根本没拿到响应（E14 云端整体不可用）
  | "BAD_RESPONSE"; //     自造：拿到了响应但不是 JSON（典型是 Access 拦截页返回 HTML）
