# 命令速查表（COMMANDS.md）

> 面向**人**的操作手册：每条命令干什么、怎么调、什么时候跑。
> 面向 AI 的约束（口径、纪律、不可破的规则）在 [`AGENTS.md`](AGENTS.md)；两者别混。
>
> 维护：加新命令时同步补一张表；命令行为变了先改这里再改代码。

---

## 0. 最常用的 5 条

```bash
python unified_scanner.py                 # 跑扫描器（60s 一轮，按 c 复制两区完整原文）
python scripts/buy_priority_report.py     # 盘中买入优先级反馈报告（独立脚本，~8s，见 §2.1）
python scripts/db_retention.py           # 快照表/备份分级保留（默认 dry-run；--apply --yes 才删）
python pick.py --clipboard                # 把剪贴板里的两区表格（自动抽码）丢给 AI 调研 → 出报告
python stock_report.py 300319             # 单只票深报（代码或名字都行）
python -m pytest tests/ -q                # 全量测试
python scripts/check_all.py               # 提交前一条命令：ruff → mypy → 全量测试（--smoke 含真库/外网）
```

---

## 1. 日常扫描（终端）

| 命令 | 说明 |
|---|---|
| `python unified_scanner.py` | 主循环，默认 60s 刷新；`120` = 自定义间隔 |
| `python unified_scanner.py --no-feishu` | 不推飞书（只看终端时用，省一次外呼） |
| `python unified_scanner.py --no-panel` | 不上报 Web 面板（优先级最高，覆盖 `.env`） |
| `python unified_scanner.py --no-lock` | 跳过单实例锁（**仅调试**，会和已有实例抢库） |

**终端里按 `c`**：把本轮 `v1 池选` + `沪深飙升` 三段两区的**完整原文**送进剪贴板
（区/段标题、口径说明、表头、每行全部列、区尾分隔线，只去 ANSI）—— 不精简、不去重，
粘出去和屏幕所见一致；头部摘要、告警行与其它区块不在复制范围。接着
`python pick.py --clipboard` 就能让 AI 调研这一批票（抽码只认表格行代码列，
成交量这类 6 位数字不会被误当成股票代码）。

终端三段结构（`v1 池选` 有序，其余三段各自成表、互不排名）：`榜内飙升 / 榜内异动 / 榜外异动`。

### 1.1 网页版（浏览器里点按钮启动扫描）

| 命令 | 说明 |
|---|---|
| **双击 `start-web.vbs`** | 推荐：**零窗口**起启动台并自动开浏览器（`pythonw` + WScript 隐藏窗口） |
| 双击 `start-web.bat` | 同上，但会闪一个 cmd 窗口（要看启动日志时才用） |
| `python -m scanner.web_launcher` | 终端里起（`--no-browser` 不开浏览器、`--port N` 换口） |

**用户视角只有一个页面**：打开 `http://127.0.0.1:8901/` → 点「启动扫描」→ 首轮就绪后
面板**就地嵌在同一个页面里**开始刷（细状态栏：运行中 / 在新标签打开 / 停止扫描）。
不用再跳 8899、也不用开第二个窗口。

* **先有页面，再拉扫描器**：启动台是常驻控制面（8901），扫描器由它 spawn（带 `RTS_LOCAL_PANEL=1`）。
* **面板仍在 8899**（扫描器自己托管）：点「进入面板」跳过去。两个口是故意的 —— 动作面校验要求
  `Origin` 逐字等于面板口，反代会 403（见 `scanner/web_launcher.py` docstring）。
* **已有实例就拒绝**：锁被占（比如终端那个扫描器）时只提示、**不杀进程**；要停请去它的终端。
* 停止只结束启动台自己拉起的那个子进程；日志在 `logs/console_child.log`（页面可展开看）。
* 契约 v3：网页现在与终端同区数（含「榜内异动」与 `≡` 横截面层）。

---

## 2. 看盘 / 报表

| 命令 | 说明 |
|---|---|
| `python stock_report.py 300319` | 个股深度报告（代码或名称） |
| `python stock_report.py 麦捷科技 --quick` | 快速模式：只用本地数据，不调 API |
| `python today_report.py` | 今日综合排序分析报告（默认最近有数据的交易日） |
| `python today_report.py --date 2026-11-03 --top 10` | 指定日期 + 只看前 10 只 |
| `python today_report.py --json` | 机器可读 |
| `python prevday_perf.py` | 历史复盘：各组次日表现汇总 |
| `python prevday_perf.py --days 0` | 全期（0 = 不限天数） |
| `python prevday_perf.py --force` | 跳过数据健康检查（交叉验证不符也强行出） |
| `python query_today.py` / `query_summary.py` | 查今日推荐 / 推荐汇总（默认昨日） |

---

### 2.1 盘中买入优先级反馈报告（**独立脚本**，随跑随出）

把「当日候选 → 第一/第二/第三梯队 + 回避 + 明日动作」打出来。**只读库、不写库、
不改任何生产逻辑、不进主循环/终端/飞书**（`scanner/` 零改动）。

```bash
python scripts/buy_priority_report.py                    # 默认档：~8-11s（本地+公告12只+龙虎榜4只）
python scripts/buy_priority_report.py --no-ann           # 纯本地零网络：~0.5s（只看资金/位置/板块）
python scripts/buy_priority_report.py --out 今日.md       # 同时落盘（utf-8-sig，Excel 可直接开）
python scripts/buy_priority_report.py --symbols 300638,300568   # 指定清单（默认当日推荐池）
python scripts/buy_priority_report.py --top 10           # 只打前 10 只
python scripts/buy_priority_report.py --date 2026-11-04  # 复盘某个交易日（需当日有标签）
```

**耗时档位**（实测 2026-11-05，46 只候选）：

| 开关 | 耗时 | 加什么 |
|---|---|---|
| `--no-ann` | **0.5s** | 纯本地库：资金/位置/个股历史/板块排位/市场环境 |
| 默认 | **8~11s** | + 公告 12 只（东财）+ 龙虎榜 4 只（东财） |
| `--dtb 0` | −2.6s | 关掉龙虎榜 |
| `--ann-top 0` | −6s | 关掉公告（等价 `--no-ann`） |
| `--minute N` | +18s | 分时均价（雪球 minute.json，只对第一/二梯队前 N 只） |
| `--ai N` | **≈60s/只** | AI 深度复核（`scanner.ai_digest` research 工具箱，模型自己查真实数据） |

**报告里每只票给什么**：现价/涨幅/类别·先验/评分 → 资金（主力净占比·净额·超大单·5日累计与净流入天数）
→ 位置（MA5 偏离·历史5日·量比·换手）→ 个股历史兑现率 + 弹性（市值/价格）→ **板块排位**
（它在主板块当日第几，跟随还是掉队）→ **大涨之后模式**（该票历史上大涨之后的次日表现）→
公告事件（已验证负面 / 未验证）→ 龙虎榜（最近一次上榜后的 D1/D5）→ **✅成立条件 / ❌失效信号**
（带具体价位）。末尾是**明日动作** + **口径与已知缺口**。

**分档口径**（写死在脚本里，可改可查）：
- 综合分 = 先验25 + 当日资金20 + 中期资金20 + 位置20 + 个股历史10 + 弹性10 − 惩罚项；
- **封顶①** 先验 C 档（< 7.8% 基线）⇒ 最高第三梯队；
- **封顶②** 命中**已验证负面**公告（减持/对外担保/股权激励）⇒ 最高第二梯队；
- **硬否决 → 回避**：主力 ≤ −8% / 当日涨幅 ≥ 8% / 历史5日累计 ≥ 50% / 超买硬信号；
- 公告证据分层与实测数字见脚本 docstring 与 `scripts/ann_event_backtest.py`。

⚠ 三个已知缺口（报告尾部也会打）：① 板块排位**未做样本外检验** ⇒ 只提示、不进分数；
② 资金累计用本地每日快照（与东财日频收盘值有差）；③ 公告只对排序靠前 N 只拉 ⇒ 未标 ≠ 没有。

---

## 3. AI 分析

### 3.1 命令总表（一块看全，常用在前）

```bash
# ① 常用
python -m scanner.ai_digest                       # 默认：读面板全部区，research 自查后给判断
python -m scanner.ai_digest --brief               # 一屏报告
python -m scanner.ai_digest --limit 3             # 每区只取前 3 只（按区截断）
python -m scanner.ai_digest --materials           # 零出网：先看模型会收到什么（排错第一命令）

# ② 指定票
python pick.py --clipboard                        # 终端按 c → 剪贴板（v1池选 + 沪深飙升三段）
python pick.py 300319 300666 SZ300770             # 直接给代码
python pick.py --clipboard --limit 5               # 只取前 5 只
python pick.py --clipboard --out 报告.txt --max-calls 50
python pick.py --symbols-file list.txt
python -m scanner.ai_digest --symbols SZ300916,SZ300293

# ③ 指定区域 / 数据源
python -m scanner.ai_digest --source panel                         # 明确读 股票池.md（v1 池选 + 沪深飙升三段）
python -m scanner.ai_digest --source print                         # 只看 B 段终端最后一次打印行
python -m scanner.ai_digest --source view                          # 桌面版 view_snapshot
python -m scanner.ai_digest --source log --date 2026-11-17         # B 段当日整日过门账
python -m scanner.ai_digest --source print --materials             # 核对输入=终端最后打印行
python -m scanner.ai_digest --source cs-terminal --materials      # 进过终端持续组∩出现过顶部·去重Top10（展示值=最后进组那轮快照）
python -m scanner.ai_digest --source cs-terminal --rounds 5        # 只看最近 5 轮
python -m scanner.ai_digest --source cs-pick --materials           # 终端今日优选回放（复用 select_pick 准入/排序/截断，默认 10 只）
python -m scanner.ai_digest --source cs-pick --limit 3             # 今日优选：只喂前 3 只（默认 10，终端只展示 5）
python -m scanner.ai_digest --source mbl                           # 主板连板启动历史存档（2026-12-25 已停写，只读旧数据）
python -m scanner.ai_digest --source mbl --materials               # 核对：存档字段与终端列同源（价格/涨幅/阶段/形态/画像/来源/人气，最近一轮最新值）
python -m scanner.ai_digest --source mbl --date 2026-12-11         # 回看某日存档（按 last_seen 取该日最近一轮；存档保留 MBL_KEEP_DAYS=60 天）

# ④ 模式
python -m scanner.ai_digest --mode analyze                         # B 段按历史分层命中率算账（不落库）
python -m scanner.ai_digest --mode transcribe                      # B 段纯转述（触红线 exit 3）

# ⑤ 提速 / 输出控制
python -m scanner.ai_digest --brief --out 简报.md
python -m scanner.ai_digest --json
python -m scanner.ai_digest --max-calls 10 --max-rounds 3          # 想快就压预算（默认 30/8）
python -m scanner.ai_digest --max-seconds 90                       # 总时长封顶（默认 240s）
python -m scanner.ai_digest --no-prefetch-features                 # 不预加载本地特征
python -m scanner.ai_digest --no-archive                           # 本次不留档
python -m scanner.ai_digest --archive-dir D:/复盘

# ⑥ 自检 / 找报告 / 对账
python -m scanner.ai_digest --demo                                 # 内置样例，零库零网
ls -lt logs/ai_digest/ | head
ls logs/ai_digest/2026-11-17/                                      # 按发起日分目录
python scripts/ai_decision_ledger.py                              # AI 三组逐日对账（只统计·不给结论）
python scripts/ai_decision_ledger.py --days 30 --csv               # 近 30 天 + 逐票 CSV

# ⑦ 循环执行（旁路脚本，不挂扫描主循环）
python scripts/loop_ai_digest.py                       # 每 300s 一轮，默认 --source cs-terminal，无限轮
python scripts/loop_ai_digest.py -- --source mbl --brief
python scripts/loop_ai_digest.py --interval 600 -- --mode analyze --source print
python scripts/loop_ai_digest.py --max-rounds 5 -- --source cs-pick
```

**三条先记住**：

1. 默认 = `research` + `auto`（先读 `logs/panel_md/股票池.md`，失败再回退 print → view → log）。
   面板里 `v1 池选`、`沪深飙升` 三段都在，**日常不用加 `--source`**。
   `≡ 横截面异动` 仍照常展示/落库，但 2026-11-24 起**不进入 AI 分析**。
2. `pick.py` 是 `--symbols` / `--clipboard` 的简写；终端按 `c` 复制的是
   `v1 池选 + 沪深飙升三段`（不含 `≡` 区）。上限 50 只，票多用 `--limit N`。
3. 每次成功都自动归档到 `logs/ai_digest/YYYY-MM-DD/`；`--demo` / `--materials` /
   无凭据 / 上游失败不归档。

**循环执行**（`scripts/loop_ai_digest.py`）：旁路循环，不挂扫描主循环。`--` 之后的参数原样转发给
`ai_digest`；未写 `--` 分隔符时脚本才补 `--source cs-terminal`，写了 `--` 则只执行其后列出的参数。
`--interval` 设两轮间隔秒数（默认 300），`--max-rounds` 设轮数上限（默认 0，无限）。
每轮非 0 退出只记日志、不中断；退出码沿用 `ai_digest`（1 未配置凭据 / 2 上游失败 /
3 触红线 / 4 读库失败 / 5 幻觉巡检发现编造数字）。每轮 exit 码与耗时写入
`logs/loop_ai_digest.log`，`Ctrl+C` 优雅退出。

默认 research 会让模型**自己查真实数据**：K线 / 实时报价 / 资金流 / 分时 / 多日资金流趋势 /
概念板块 / 板块热力图 / 市场概览 / 飙升榜 / 公告 / 龙虎榜 / 系统出现史，最后给
**行动三分组（现在能买 / 再等等 / 不要碰）+ 依据 + 主要风险 + 整体判断**
（不写「首选/次选」这类排序词）。幻觉巡检：正文里的数字必须能在
提示词或工具输出里找到，编造就标出（退出码 5）。

本地已预加载：K线派生特征（陈旧票会先补取一次）、最近公告、当日主力净占比、系统出现史；
只有要净额明细或逐条出现史时才让模型调 `get_fund_flow` / `get_stock_record`。

### 3.2 三种模式

| 模式 | 命令（见总表③/④） | 输入 / 用途 |
|---|---|---|
| **research（默认）** | `python -m scanner.ai_digest` | 面板原文（或 `--symbols` 清单）；模型自查后给分档判断 |
| analyze | `--mode analyze` | 默认落回 **B 段**冻结素材；按项目历史分层命中率算账，主观判断、不落库 |
| transcribe | `--mode transcribe` | 同上，纯转述；触红线 exit 3 |

⚠ `analyze` / `transcribe` 默认**不吃面板**；`--source panel` 只对 `--mode research` 生效。

### 3.3 数据源 `--source`

| 值 | 读什么 | 什么时候用 |
|---|---|---|
| `auto`（默认） | panel → print → view → log 依次回退 | 日常 |
| `panel` | `股票池.md` 全部区 | 明确要「我屏幕上那份」 |
| `print` | `offboard_print_snapshot` 终端最后一次打印行 | 只要 B 段最后一次屏幕行；输出带 `print_seq` 与数据年龄 |
| `view` / `log` | 桌面版 view_snapshot / 当日 launch_log 整日过门账 | B 段复盘 |
⚠ `--limit N` 是**每区截断**，不是选区域。
⚠ 回放历史日（`--source log --date`）时，基准率与「系统史」只统计**该日之前**的标签
（as-of）；当日行的次日收益显示 `—`（当时尚未产生）。

`≡ 横截面异动` 是并列的展示/落库层，2026-11-24 起**不进入 AI 分析**：`ai_digest` 读面板
的入口（`panel.load_panel_md`）会剔除该区；显式 `--source cs-terminal` / `cs-pick`
可单独喂横截面投影，`--source all` / `--exclude crosssection` 不存在。观察层本身
（终端/面板/看板/`crosssection_signal`）不受影响，详见 `docs/CROSSSECTION-TERMINAL-BLOCK.md`。

### 3.4 常用参数

| 参数 | 作用 |
|---|---|
| `--brief` | 一屏报告；只压篇幅，system 提示词 / 红线 / 幻觉巡检照旧 |
| `--limit N` | 每区只取前 N 只（并列段各自截断，不是全表 top-N） |
| `--materials` | 只打模型会收到的提示词/素材，零出网；排错先看这个 |
| `--json` | 机器可读输出（含 `unverified_numbers`；research 另含 `decisions` 每票分组、`tool_failures`/`time_exhausted`），仍归档 |
| `--out FILE` | 在自动归档之外**额外**存一份到指定文件 |
| `--no-archive` / `--archive-dir D:/复盘` | 本次不留档 / 改归档根目录 |
| `--max-calls N` / `--max-rounds N` | 工具预算，默认 30 次 / 8 轮；⚠ 压到 2 轮会撞上「预算耗尽→总结器」多打一轮（实测反而 88s），别拿它当提速手段 |
| `--max-seconds S` | **总时长**预算（默认 240s，`<=0` 关）；到点不再开新一轮、用已有证据收尾，并在报告头确定性标注（次数预算拦不住单轮 157s 抖动） |
| `--max-age-min M` | 数据源硬时效闸（默认 0=关）：快照超过 M 分钟直接退出 3，不再给判断；`log` 整日账无时刻不参与 |
| `--no-prefetch-features` | 不把本地特征（5日/10日累计、距20日高、公告）预加载进提示词 |
| `--summarize-always` | 强制独立总结器重写，**多一次 LLM 往返 ≈ +20~30s**，别为了排版开 |

**退出码**：0 成功 / 1 未配凭据 / 2 上游失败 / 3 触红线或参数错 / 4 读库失败 /
5 幻觉巡检发现编造数字。

**凭据**：`MAGPIE_BASE_URL` / `MAGPIE_API_KEY` / `MAGPIE_MODEL` 放 `.env`。

**模型档选择（2026-11-17 实测，同一面板每档 2 次）**：整次耗时几乎全在 LLM 往返，不在工具
（工具 10~13s/轮已并行），且**最后一轮写报告**抖动最狠。`group/deepseek-v4-1-flash` 59/61s、
末轮 27~30s 最稳；`group/cheap-routing` 80/185s（末轮 18~157s）；`group/hy4-flash` 55/88s；
`group/think-routing`、`group/glm-5-3-flash` 单轮 12~15s 更慢；`group/tool-routing` 24s 但
**一次工具都不调**（拿预取特征糊报告、17 只票全塞「再等等」）⇒ 快而不可用。
每轮实测耗时看 stderr 的 `[i] LLM 往返 … [i] 工具取数 …`。
⚠ 网关连不上先 ping 域名：`trycloudflare` 临时隧道进程一停域名就停止解析
（表现为 `ConnectionError`，与凭据/代码无关）。本地网关 `http://127.0.0.1:3425/v1`
是同一个 magpie 网关，但**依赖 pi 在跑**。

### 3.5 报告归档

默认路径 `logs/ai_digest/YYYY-MM-DD/HHMMSS_<mode>_<source>.md`（在 gitignore 的 `/logs` 下）。
`--out FILE` 是**额外**再存一份；`--json` 也归档（`[归档]` 走 stderr，不污染 stdout）。

⚠ **只归档，不回灌**：档案是「模型当时说了什么」的主观判断，不是事实。它不进库、
不进飞书、不进主循环，**也不进任何提示词**；文件里刻意不含次日绩效（防前视偏差）。
要验证 AI 判断有没有用，自己按 `(date, symbol)` 去库里 join 标签，别把结果补写回档案。
真正持续累计的信息在 DB：冻结信号快照 + 次日标签 → 分层命中率。

### 3.6 外部 AI 分析库（**已评估，不采用**）

曾接入 `simonlin1212/TradingAgents-astock`（7 个 A 股分析师 + 多空辩论 + 三方风控），
实测能出 17 段 / 2.5 万字报告。**2026-11-03 用户决策：不采用，已删除。**

理由：**效率是前提**。外部库单只票 2~5 分钟（30~50 次 LLM 调用）、批量半小时以上，
而次日异动是分钟级生意；其价值投资视角与本项目目标函数（次日 ≥7% hit）也不必然同向。
新增维度一律先过延迟闸；慢手段只能进离线旁路，不进主循环/终端/飞书。

## 4. 数据回填 / 修复 / 诊断

| 命令 | 说明 |
|---|---|
| `python backfill_kline.py` | 收盘后回填推荐历史票的缺失 K 线，重算 `next_day_pct`（主循环盘后已自动跑 `--days 400`，见 `scanner/after_hours.py`；本命令用于手动补跑/修数。主循环只定稿今日 bar、不补历史缺口，漏跑会让掉榜票次日 K 线永久缺失、标签空洞） |
| `python backfill_kline.py --dry-run --days 120` | 只统计缺失，不调 API 不写库 |
| `python backfill_kline.py --days 400` | 修数/迁移用：回溯 400 天补老票缺口（2026-12-08 一次补 4482 根 K 线） |
| `python scripts/mbl_backfill_pool.py` | 主板日线回填（THS）：`--all` 全主板（洗盘池源所需），截止日=`latest_closed_trading_day()`（盘后含当日、盘前/盘中截止上一交易日），`latest>=cutoff` 跳过；默认仅近 5 日首板池（研究用）。主循环盘后已自动跑 `--all` |
| `python backfill_market_index.py` | 回填 `market_index_log` 历史（默认 200 天） |
| `python backfill_market_index.py --dry-run --overwrite-live` | 预演 / 覆盖被冻结的基准值 |
| `python repair_kline.py --since 2026-10-01` | 修 `daily_kline` 里的非法 bar（默认 dry-run） |
| `python diag_health.py` | 只读体检：数据新鲜度 / 质量日志 / 近5日推荐量 / 次日标签空洞率（>2% 提示回填断供）/ 库体积与留存提示（`--db` 换库） |
| `python scripts/verify_label_integrity.py` | 只读自检：标签与次日 K 线一致性 / 前视泄漏 / 按月空洞率（exit 1=有疑问） |
| `python diag_capture.py` | 榜单捕获率诊断（当日收盘 ≥7% 的票有没有被抓住） |
| `python leaderboard_obs.py --days 7` | 飙升榜/热搜榜成分与排名分布时间序列 |
| `python query_today.py --date 2026-11-03` | 查指定日推荐 |

> **K 线漂移**：系统每日对 `daily_kline` 做价格指纹比对，除权导致的静默重算会告警并写
> `logs/finalize.log` —— 回测跨期不可复现时先看这里。

---

## 5. 验证 / 回测

```bash
python -m scanner.backtest --days 60 --metric next_day_pct     # 次日涨幅分布
python -m scanner.backtest --ranking --backfill               # 按综合排序回放 + 回填标签
python -m scanner.nextday_attribution --days 30 --excess      # 次日归因
```

**口径提醒**：唯一口径是**次日 ≥7% hit 率**；排序/档位/类别准入全用它。
⚠ 旧样本外验证门（`rule_validate`）、概率校准（`nextday_calib`）、P&L 回测
（`portfolio_backtest`）、三重屏障/模型桶已整体归档 `legacy/`（见 `legacy/README.md`）：
它们的常数**没有任何生产读取方**。当前终端主链路没有自动化样本外门。

---

## 6. 独立区自检（回归哨兵）

```bash
python -m scanner.hot_watch --offline-demo       # 沪深飙升区 12 条内置样本逐条核对，全绿 exit 0
python -m scanner.historical_watch --offline-demo # v1 回捞区同理
python -m scanner.offboard_watch --offline-demo  # 榜外异动段同理

# 横截面异动观察层（与飙升榜解耦的并列层；60s/轮，1/3/5 轮≈1/3/5 分钟，预热 6 轮）
python -m scanner.crosssection --health          # 库内轮次/信号数摘要（离线只读）
python -m scanner.crosssection --date 2026-11-13 --json   # 当日信号（默认最新一轮）
python -m scanner.crosssection                   # 打印当日最新一轮 p95+ 榜外信号
```
> 并列观察层：只写 `crosssection_signal`，**不进 B 段冻结表、不改回测口径**；终端块用 `≡` 起头（`◆`/`—` 是面板区/段标题，会污染 `ai_digest/panel.py` 解析）。
> ⚠ 快照刷新从 300s 缩到约 60s 会推高 push2delay 请求量，遇东财 IP 限频先 `RTS_CROSSSECTION=0` 关掉或调大 `RTS_CROSSSECTION_TTL_SEC`。
> 读法（2026-11-19 改，画像版）：≡ 段按**当日出现轮次**分两组——`持续 ≥5 轮`（最多 5 条，先看这组）+ `新进 本轮首现`（压成一行摘要，最多 5 只，噪声高发只看动静），2~4 轮的中间带不展示。数字列（1m/3m/5m/额涌/量比/分位）已撤出终端/面板（仍落库，`python -m scanner.crosssection` 可回查），改打**画像串** `位置·持续N轮·动向·主力资金`（单源 `crosssection.profile_text`）；持续组内按分节归堆 `低位·资金强→持续走强→高位加速→量价背离`（描述性归类，非推荐档位，单源 `_section`）。阈值单源 `config_crosssection`（`CS_PERSIST_MIN` / `CS_TOP_PERSIST` / `CS_POS_*`）。
> 存档（2026-11-19，m028）：信号**按天保留最近 `CS_KEEP_DAYS=90` 天的整日全部轮次**（跨日历史不再截断），含 `main_net`（画像资金）；`next_day_pct`（信号日收盘→次一交易日收盘）由主循环交易时段每轮回填（复用 B 段榜外 K 线池与三防呆，`nxt<today` ⇒ 标签 T+2 交易日起补、绝不冻结盘中值）。标签是行情事实，分析只进离线脚本。

---

## 7. 离线研究脚本（`scripts/`，只读、不改库、不进生产链路）

### 7.1 B 段（榜外异动）专用

```bash
python scripts/offboard_nextday.py               # B 段次日表现追踪（刻意不给结论）
python scripts/offboard_nextday.py --days 20 --tier T2 --json
python scripts/offboard_nextday.py --repair-next-day          # 修历史错标签（默认 dry-run）
python scripts/offboard_nextday.py --repair-next-day --apply   # 真写
python scripts/shadow_feature_backtest.py --no-fetch           # B 段新数据源的回溯样本外检验
python scripts/ann_cache_sync.py --migrate-legacy             # 旧 12MB JSON 历史公告一次性导入（幂等）
python scripts/ann_cache_sync.py                              # 当日最后一轮榜外行批量刷新公告（多码 1 请求）
# B 段 AI 分析走 python -m scanner.ai_digest / pick.py（见 §3），不要另写报告脚本
```

### 7.1a 类别先验保鲜审计（只读，不自动改先验）

```bash
python scripts/audit_category_priors.py                 # 手抄先验 vs 近 10/30/60 日实测 hit
python scripts/audit_category_priors.py --json          # 结构化输出
n=30 起才标 drift；本脚本只提供复核证据，改先验仍需按 AGENTS.md 走行为变更流程
```

### 7.1b 已归档：池内排序 / LLM 排序回放

`legacy/scripts/rerank_backtest.py`（类别先验有效、分数无效 → v1 池选改显「类别·先验」列）
与 `legacy/scripts/rerank_llm_backtest.py`（模型排序无显著增量 → 下线 AI 排序）已归档，
复现方式见 `legacy/README.md`；两条结论仍写在 `AGENTS.md`「Key facts」。

### 7.2 其它研究/审计脚本

| 脚本 | 用途 |
|---|---|
| `scripts/pick_ledger.py` | **今日优选每日对账单**：每天最后一轮(14:57)推哪 3 只→买入价→当日/次日真实收益，写 `logs/pick_ledger.csv` 供周复盘；⚠ 与"全天每轮回放+1.47%"口径不同（每轮买入实盘做不到） |
| `scripts/pick_timing_probe.py` | **买入时点探针**：同一批规则在不同时点(10:30~14:57)买入的当日/次日收益，回答"哪个时点买才有用"（15天回放：越早越好、次日卖全亏） |
| `scripts/mainboard_intraday.py` | **主线 v1 池选 · 日内口径实测**（信号时刻买→当日收盘；买入价由「前收盘×(1+信号涨幅)」反推，因 `recommendations` 无 price 字段）；含类别分组 + 大盘基准，**只报数不给结论** |
| `scripts/rejection_attribution.py` | **榜外拒绝原因归因**：每条 `reason_code` 挡掉的票次日表现分布（只报数，不含"该收紧/该放宽"） |
| `scripts/cs_pick_replay.py` | 横截面「今日优选池」准入判据回放（只读；`--date D` 看单日池成员 · `--min-seen` `--max-pct` `--top-n` 换阈值试算） |
| `scripts/profit_ledger.py` | 收益账本：按某规则买入实际拿到多少（扣真实成本） |
| `scripts/ann_event_backtest.py` | 公告事件的历史样本外检验（v1 主线 / 榜外段可切换 · 关键词表 2026-11-11 扩充 · 配对 bootstrap + 逐日符号检验 + jackknife） |
| `scripts/ann_cache_sync.py` | 公告缓存同步（m025）：候选票批量多码 1 请求 / 全市场按日回填 / 旧 JSON 迁移；取数失败**不推进水位** |
| `scripts/buy_priority_report.py` | **盘中买入优先级反馈报告**（独立脚本 · 只读库 · ~8s）：综合分档 + 成立/失效条件 + 明日动作（详见 §2.1） |
| `scripts/push_gate_impact.py` | 飞书过滤门的离线影响评估（三个问题，全部用真实历史数据） |
| `scripts/prelaunch_probe.py` | 启动前形态的样本外可提取性探针（只读，不联网） |
| `scripts/beauty_mark_eval.py` | 「稳」走势标记分档的样本外裁决 |
| `scripts/flow_mark_evidence.py` | 资金流图标收窄的实证复算 |
| `scripts/label_audit.py` | 标签登记簿审计（出处 / 证据等级 / 反误读） |
| `scripts/nextday_rule_scan.py` | 次日大涨高概率规则历史验证（H1/H2 分半） |
| `scripts/nextday_mark_split_verify.py` | 🎯 分型前后命中率对比 |
| `scripts/ranking_validate_day.py` | 单日综合排序 → 次日表现验证 |
| `scripts/review_tier_replay.py` | 忠实回放生产 `entry_tier`，验证档位区分度 |
| `scripts/tier_penalty_replay.py` | 档位「级联否决」vs「扣分制」对照回放 |
| `scripts/tier3_reason_perf.py` | 档3 警示劣后 → 按劣后原因拆开的次日归因 |
| `scripts/seq_refine_replay.py` | 排序序列细化规则回放 |
| `scripts/signal_combo_analysis.py` | 组合信号命中率分析 |
| `scripts/pool_filter_scan.py` | 池内部过滤器摸底（哪些被剔除的组次日确实更差） |
| `scripts/replay_source_swap.py` | 数据源替换实验：把昨天 v1 产出当榜单输入回放 |
| `scripts/label_registry.py` 相关 | 见 `python -m scanner.label_registry`（控制台需 UTF-8：`PYTHONIOENCODING=utf-8`） |
| `scripts/project_audit.py` | 项目量化普查（规模/复杂度热点/依赖扇入扇出） |
| `scripts/ths_api_probe.py` | 同花顺 API 接入前探测 |
| `scripts/panel_m0_check.py` | M0 门自动执行器（终端渲染 vs 云端读回逐条比对） |
| `scripts/_verify_view_split.py` | 视图层拆分等价性证明 |
| `scripts/_config_diff.py` | 对比 git HEAD 版 `config.py` 与当前导出的 API 差异（一次性小工具；需 UTF-8 控制台） |
| `scripts/_run_tests_all.py` | 一次性跑全量 pytest（内存捕获，不落临时文件） |

---

## 8. 环境变量开关（`.env`）

| 变量 | 作用 |
|---|---|
| `RTS_PUSH_GATE=0` | 只关掉终端过门区/面板 gate 视图；**不改飞书卡片**（生产飞书只推 ≡ 区） |
| `RTS_FEISHU_SOURCE=view` | 飞书回旧 ScanView 四区卡片（含 push_gate）；默认 `crosssection` 只推 ≡ 区 |
| `RTS_HOT_WATCH=0` | 整体关掉沪深飙升独立区 |
| `RTS_CROSSSECTION=0` | 关掉创业板全集横截面观察层（`≡` 段 + `crosssection_signal` 写库）；`RTS_CROSSSECTION_TTL_SEC` 调快照节流（默认 55s，东财 IP 限频时调大） |
| `RTS_CS_PICK=0` | 关掉「今日优选」池（`≡` 段的 `· 今日优选` 段；只影响展示，不影响其它组与落库） |
| `RTS_MB_LAUNCH=0` | 旧「主板连板启动」观察区已于 2026-12-25 退出终端/主循环；`mainboard_launch_watch` 与 `mbl_launch_pool.symbol_profile` 画像标签/研究脚本/旧测试保留，环境变量不再控制终端（主区改为主力异动） |
| `RTS_MAIN_FORCE=0` | 关掉终端主区 `◆ 主力异动`（有触发/昨日信号给事件行，无事件仍输出最接近通过的具体票、未通过原因与 f62 告警）与后端观察/存档；准入=沪深主板非 ST 且 T-1 `launch_profile.matched`（创业板排除）；f62 取数域=近 `RTS_MF_ACTIVE_LOOKBACK_DAYS`（默认 3）个完整交易日主板成交额前 `RTS_MF_ACTIVE_TOP_N`（默认 500）并集（约 620 只）∪ 当日榜单注册码 ∪ 启动画像池码（约 380 只）∪ 创业板全集取数（不进入主力异动准入）。口径=东财 f62 主力净额相邻快照增量 ≥3000 万 且占流通 ≥0.10% 且占额 ≥1.0%，累计主力净额 >0，超大单/主力 ≥0.5，涨幅 ≥3%，剔近涨停(主板 ≥9%)，连续 2 档正增量确认，前 2 交易日超大单均 >0，日内位置 <80%；终端展示上限 `MF_TOP_N=3`；当日触发全量保留到收盘、同票一行；前置飙升榜仅作同票附注（`RTS_MF_SHOW_PREWATCH=1` 才单独列行），事件落 `main_force_surge` m036~m039。次日 `RTS_MF_NEXT_DECISION`（默认 10:00）判定：仍在涨停价→持有，否则→离场，判定当日固定。`RTS_MF_PERSIST=0` 只关事件存档；阈值可经 `RTS_MF_PRIOR_DAYS` / `RTS_MF_CONFIRM_ROUNDS` / `RTS_MF_MAX_INTRADAY_POS` / `RTS_MF_MIN_TRIGGER_PCT` 调 |

| `RTS_MB_PERSIST=0` | 关掉主板块的**观察存档**（`mainboard_launch_hit`，m033）。存档每轮只写**展示集**（终端屏幕上那几只）；关掉后 `ai_digest --source mbl` 会报「存档不可读/今日累计为空」（该命令的**唯一**数据源），终端 `◆` 块不受影响 || `RTS_LOCAL_PANEL` / `RTS_LOCAL_PANEL_PORT` | 本地 Web 面板开关 / 端口（缺省 8899） |
| `RTS_WEB_CONSOLE_PORT` | 网页版启动台端口（缺省 8901；脏值回退） |
| `RTS_CONSOLE_SCANNER_ARGS` | 启动台拉起扫描器时的附加参数（空白分隔，联调常用 `--no-feishu`） |
| `RTS_PANEL_URL` / `RTS_PANEL_SECRET` | 面板上报地址 / 密钥 |
| `RTS_PANEL_MD=0` | 关掉面板逐轮存档（默认每轮**整份覆盖** `logs/panel_md/股票池.md`，只留最近一次） |
| `RTS_PANEL_MD_PATH` | 存档 md 完整路径（整份覆盖，指向外部文件会替换其原有内容） |
| `RTS_ANN_PREFETCH=0` | 关掉候选票公告预取（默认开：候选产出后后台线程把终端展示那批票的公告同步进 `announcement_cache`；不阻塞主循环） |
| `RTS_FEISHU_WEBHOOK` | 飞书 webhook 覆盖 |
| `RTS_DB_PATH` | 指定 DB 路径（默认根目录 `scanner.db`） |
| `RTS_DATA_SOURCE` | 数据源（雪球 / 同花顺 fallback） |
| `RTS_ENABLE_FUND_FLOW` / `RTS_ENABLE_ZT_POOL` / `RTS_ENABLE_INTRADAY_TACTICS` / `RTS_ENABLE_FUND_RISK` | 各取数/策略模块开关 |
| `RTS_HIST_WATCH` / `RTS_HOT_OFFBOARD` / `RTS_ONBOARD_ANOMALY` / `RTS_OFFBOARD_BOARD_FETCH` / `RTS_HOT_BEAUTY_GATE` / `RTS_HOT_FUND_FLOW_FILTER` | 榜外段/榜内异动/回捞等分项开关 |
| `RTS_CLEAR` / `RTS_TREND_MARK` / `RTS_DISPLAY_MAX_TODAY_PCT` | 终端展示相关 |
| `RTS_ENV_FILE` | 指定 `.env` 路径 |
| `MAGPIE_BASE_URL` / `MAGPIE_API_KEY` / `MAGPIE_MODEL` | AI 网关凭据（`.env`，勿提交） |

---

## 9. 改代码后的验证顺序

```bash
ruff check .            # 风格/静态
ruff format .           # 格式化
mypy scanner/           # 类型
python -m pytest tests/ -q
```

也可以直接 `python scripts/check_all.py`（等价于上面三条，失败即停；加 `--smoke` 含真库/外网用例）。

按改动范围再加：

| 改动 | 追加验证 |
|---|---|
| 类别先验 / 阈值 | `pytest tests/test_category_priors.py` + 列出受影响类别集合 |
| `scanner/pipeline/` | `pytest tests/test_pipeline.py` |
| `scanner/db/` | `pytest tests/test_migrations.py tests/test_schema_migration.py` |
| 飙升区 / 回捞区 / 榜外段规则 | 对应 `--offline-demo` 全绿 |
| `ai_digest` / `pick.py` | `pytest tests/test_ai_digest.py tests/test_ai_digest_symbols.py` |

---

## 10. 常见坑（详见 AGENTS.md 对应条目）

- **WAL 库不能 `cp` 备份**：用 `sqlite3` Online Backup API，或先 `PRAGMA wal_checkpoint(TRUNCATE)`，备份后校验行数。
- **飞书 webhook 曾泄露**，bot 已需轮换；`.env` 勿提交。
- **东财 push2 有 IP 级限频**：调试频繁会「ulist 也不通」，等冷却恢复，别误判代码故障。
- **雪球两接口字段不同**：`batch/quote.json` 没有量比/涨跌停价，`quote.json?extend=detail` 才有。
- **雪球握手只认 `xq_a_token`**（不是 HTTP 200）；排查看 `session.cookies.get_dict()`。
- **时间一律用 Beijing 时区**（`BEIJING_TZ`），别用 naive local time。
- **B 段脚本刻意不给结论**（统计脚本一旦给「建议」就成了第二结论源）。
- **`recommendations` 存的是冻结分**：改阈值不会回溯改旧分，历史回放须显式重算。
