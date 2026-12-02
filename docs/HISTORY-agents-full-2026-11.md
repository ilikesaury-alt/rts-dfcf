# AGENTS.md

> ⚠ **历史快照，以现行 `AGENTS.md` 为准**：本文记录 2026-11 当时的口径与沿革，以下
> 若干处已被后续决策覆盖，勿据此恢复旧设计：① ai_digest 默认模式已改为 `research`
> （本文 L226/L234 的 `analyze` 默认已作废）；② research 工具箱实为 12 个（本文若写 11）；
> ③ 架构树未含 `crosssection_daily` / `mainboard_launch_watch` 等后续新增模块；
> ④ 文内 `python -m scanner.rule_validate` 等样本外门命令已归档 `legacy/`，勿再执行。
> 保留这些段落仅作沿革留档，不代表现行行为。

## What this is

A-share (创业板) stock scanner that watches the Xueqiu biaosheng (飙升) leaderboard, scores candidates across 5 strategy buckets (rebound, known_new_face, momentum, new_face, short_term), and surfaces them for a "next-day big-rise" (次日大涨) read. SQLite-backed, dual data source (Xueqiu primary + THS fallback).

**输出形态（2026-09-21 定稿，2026-10-13 名称/层级重整）**：各自成表、互不排名、不给结论。
**终端三个区块**：`v1 池选`（榜上主线五桶）/ `沪深飙升 · 极有可能大涨` 同节三段（榜内飙升 /
榜内异动 / 榜外异动）。**`v1 回捞`（前 N 日 v1 产出今日回调到位）自 2026-09-28 终端隐藏、
飞书卡片保留**（用户决策）：`hist_rows` 链路照常计算，喂飞书回捞节与过门区「回捞」组；
`python -m scanner.historical_watch` 独立运行仍可单独渲染该区。

⚠ **2026-10-13 名称与层级重整**（用户反馈「名称和层级好混乱」）。改这三条，任何一条
都必须同批改另一个：
1. **区标题中性**：`◆ 沪深飙升 · 极有可能大涨（创业板 · 三段并列·互不排名 · 与上方
   主线口径独立）`。此前括号里是**榜内飙升段**的口径（「当日动能+热度跃升」）却挂在
   **整区**标题上 ⇒①命名维度错位（区标题是**市场名**「沪深飙升」，听起来像沪深两市，
   实际样本面只有创业板；另两段是**来源域名**「榜内/榜外异动」，读者判断不出榜内飙升段
   属榜内还是榜外）；②该段空时标题+列头孤悬成一张空表。口径现已**下沉到三段段标题**，
   段标题一律用 `—` 前缀、**不得用 `◆`**（`scripts/panel_m0_check.terminal_regions`
   遇 `◆` 即重置区块，会把三段打散）。区标题随之恢复「任一段非空就打」。
2. **三段名统一到「来源域·形态」同一维度**：榜内飙升 / 榜内异动 / 榜外异动。⚠ **不再有
   A/B 段字母**：历史上 A=榜内飙升、B=榜外异动 已在代码注释与本文档占位，2026-09-30 新增
   的榜内异动段**故意不给字母**，就是怕与 B 撞义。代码里的 `board_segment` 形参名保留
   （终端/飞书共用同一份渲染函数）。
3. **`COLS_HOT` 的「评分」拆成「评分」+「层」两列**（15 → 16 列）：此前一列两名 ——
   榜内飙升段填复合分、榜外两段填层级 `T1`/`T2`，**表头说「评分」而格子里是「T2」**。
   现各段只用自己的那一列，另一列显 `—`。两条新守卫：`test_hot_cols_split_score_and_tier_into_separate_columns`（tests/test_offboard_watch.py）与 `test_hot_row_score_and_tier_split_matches_terminal`（tests/test_feishu.py）—— 后者守**列含义**跨端一致：只保列数的 `test_hot_row_columns_match_terminal` 保不住它，这正是原故障长期没被拦住的原因。
   同时**每个出现裸 `T1`/`T2` 的段标题都必须带层级词表**（`T1=量先动·价未动 /
   T2=启动首日`）：此前榜内异动段完全不提层，屏幕上只有一个无从解读的 `T1`。词表与
   排序链**刻意分两处写**（`=` 号 vs 带空格的排序键），合并会丢掉层序信息 —— 而
   2026-09-21 的层序翻转正发生在排序键那一层，守卫认的是带空格的 `T2 启动首日`。
⚠ **2026-09-28 起飞书多一道「严格过滤门」**（`scanner/push_gate.py`），**终端不套用**——
终端仍是全量信息面，飞书是精选推送面。这是**故意打破**「两端区块一一对应」的不变式
（用户决策：飞书信息量过大），代价是「终端有、飞书无」，故卡片**强制**打出剔除数。
同时终端新增**「◆ 飞书过门」透明区**（`render._render_push_gate_region`，四区之后的
1~4 行）显示本轮通过集合 —— ⚠ 它是「**下一张卡会推什么**」而**不是**「已推了什么」
（终端每 60s 渲染、飞书最多 300s 一次且仅在集合变化时推），标题不可简化成「飞书推送」。
详见下方「飞书推送过滤门」。
其中**只有 `v1 池选` 有序**：**新票优先 → 类别优先级 → 榜单排名升序 → 资金流降序 → 形态加分**
（实现在 `scanner/view/assemble.py::build_scan_view`；终端标题 = 前四键：
`◆ v1 池选 — 新票优先·类别优先·排名升序·资金流降序`，形态加分是稀有 tie-breaker 不入题。
**改键必须同批改标题**。沿革：2026-09-16~21 的键在类别前还有第 2 键 tier（composite_tier
过热劣后 / composite 分档），2026-09-22 按用户决策删除 —— 与类别键高度重合（kNF→tier1、
MOM/NEW→tier2、ST→tier3）且 composite 部分无法向用户解释。**副作用**：accum≥50% 过热票
不再被排序劣后，只靠行内 ⚠ 标记提示）。「新票」= 本轮新进入今日推荐池，
判据是扫描循环持有的跨轮票集差集（`new_symbols` 入参），**不是** `recommendations.time` —— 后者在「分数提高」时
会被覆盖，`MIN(time)`/`first_time` 是「最后一次提分时刻」而非首次出现。无新票时第 1 键恒等，排序完全还原。
系统**不再产出任何「短名单」或「综合判断」** —— 历史上的决策层（≤3 只短名单 + 空仓判定，2026-09-14 删除）、终选参考区（「若必须持仓买谁」，2026-09-21 删除）、综合判断摘要（分区体检报告，2026-09-21 删除）都已移除。理由是它们各自构成第二个结论源，而系统唯一有证据的口径只有类别先验（见「目标函数」）。需要复原请查 git 历史。

## Commands

### Run the scanner

```
python unified_scanner.py          # default 60s refresh
python unified_scanner.py 120      # custom interval
python unified_scanner.py --no-feishu  # disable Feishu push
```

### Individual tools

```
python stock_report.py 300319      # deep-dive report for one stock
python stock_report.py 麦捷科技    # name works too
python today_report.py             # daily priority-report analysis
python today_report.py --date 2026-08-20 --top 3  # historical report
python prevday_perf.py             # 30-day attribution summary
python prevday_perf.py --days 0    # full history
python backfill_kline.py           # manual kline backfill after market close
```

### Validate changes

```
python -m pytest tests/                    # unit tests (skips smoke)
python -m pytest tests/ --run-smoke        # integration (needs real scanner.db + network)
python -m pytest tests/test_weights.py     # single file
python -m pytest tests/test_weights.py::test_foo  # single test

ruff check .                               # lint
ruff format .                              # format
ruff check --fix .                         # auto-fix
mypy scanner/                              # type check (lenient, ignore_missing_imports=true)
```

### Full P&L validation after weight/scoring changes

```
python -m scanner.portfolio_backtest --compare --rescore --buy-delay 0 --buy-at close --hold-days 3
python -m scanner.portfolio_backtest --compare-horizons "1,3" --buy-delay 0 --buy-at close --hold-days-auto
```

**`--buy-at open` is rejected** — 信号收盘后才产生，无法以当日开盘价买入。必须用 `--buy-at close`。
`--hold-days-auto`（M1.1）：类别级持有期——cum_3d 语义类（comeback/core_dip）按
`config.HOLD_DAYS_BY_CATEGORY` 覆盖，next_day 靶点类沿用 `--hold-days` 基准；
`--compare-horizons "1,3"` 逐持有期跑全套对比（学术依据：涨停类信号次日高开随后反转，
next_day 靶点不应与 3 日 P&L 混算）。

### 样本外验证门（rule_validate）—— 改权重/常数**必须**先跑这个

```
python -m scanner.rule_validate                      # 基线自检：样本量/窗口/基线指标（不改任何东西）
python -m scanner.rule_validate --set scanner.nextday_prob.OR_OVERBOUGHT=5.0   # 看真实可检测下限（MDE）
python -m scanner.rule_validate --set scanner.nextday_prob.OR_OVERBOUGHT=1.56
python -m scanner.rule_validate --evaluator rescore --set scanner.config.MIN_SCORE=60
python -m scanner.rule_validate --list-evaluators     # 各评估器能"看见"哪些模块
```

**退出码：0 = 样本外支持 / 1 = 证据不足（默认拒绝）/ 2 = 样本外显著变差 / 3 = 用法或可见性错误。**

主指标 = test 窗**按日等权 top-N 次日 hit 率**（N = `rule_validate.DEFAULT_TOP_N` = 3，
即**名次带宽度**；2026-09-21 终选参考区删除后系统已无任何"短名单"，N 只是报告宽度，
取 3 是为了与历史报告可比），
显著性 = 按日配对 bootstrap 的 95% CI。**判定只看 test 窗**；train 窗 Δ 用于暴露过拟合。
报告里的 **MDE** 正面回答"以当前样本量，多小的改善才可能被检出"——若 MDE 远大于你观察到的 Δ，
那"指标变好"不构成上生产的理由。

> ⚠ **MDE 不可从「基线自检」获得**（2026-09-14 修正）：MDE 由「观测到的配对差值」的
> bootstrap 标准误得来，**改动无效果时必然退化为 0**。基线自检是空操作，MDE 恒打印
> **n/a**——这不代表灵敏度无穷大，恰恰相反，代表不可估。
> 报告同时给出**「改动实际翻转了 X/N 个交易日的 top-N 结果」**：这是可检测性的真正来源，
> **翻转天数为 0 时样本量再大也检不出任何东西**（此时判定必然是"证据不足"）。
> 要估计真实可检测下限，用能实际翻转 top-N 的扰动量级跑一次（实测 ≈ 2.3pp）。

**可见性硬校验（最重要的一道防线）**：`--set` 改的模块若不在所选评估器的可见集合内，
直接退出码 3 —— 防止"验证了一个根本没生效的改动"。可见集合：
`stored-score`=无（冻结分，仅对照）/ `nextday-prob`=`scanner.nextday_prob`（默认，快）/
`rescore`=config/weights/analysis/enhancer/validator/ranking/categories（覆盖评分链，约 29s）。

> 陷阱：项目用**快照式导入**（`from scanner.config import X` 把值绑进导入方命名空间），
> 只改 `scanner.config.X` 对消费方无效。工具会自动传播 override 并打印传播到的模块数，
> 跑完自动回滚。若报告显示"传播改写 0 个模块"且改动未产生输出差异，先怀疑改错了模块。

### 主通路黄金样本 —— 已删除（2026-09-28）

`scripts/golden_scan.py` + `scripts/golden/*.json`（4 份基线）曾是「拆
`scan_with_raw` 输出逐字段一致」的那把尺子，现已整体删除，**不要试图去跑它**。
删除理由与复原方式见上方 Verification order 的同名告警。

现状（删之前要知道的两个事实）：
- `orchestrator.scan_with_raw`（486 行 / CC 95）是**主数据通路**，
  `tests/test_orchestrator.py` 对它**本身仍零覆盖**（只测辅助函数）——
  这是**已知且接受**的缺口：第 3 步（继续拆）已决定不再做，
  `scanner/pipeline/` 停在 2026-09-13 抽出的 9 个纯函数上。
- 动 `scanner/pipeline/` 时真正的守护是 `pytest tests/test_pipeline.py`；
  动 `scan_with_raw` 其余部分时**没有自动守护**，只能靠
  `scripts/replay_source_swap.py` 的离线回放人工比对。

### Offline label / data-quality tooling

```
python -m scanner.triple_barrier --report   # 三重屏障标签重建 + 新旧标签一致性（M2）
python -m scanner.model_bucket              # v3 模型桶离线可行性（M3，walkforward LightGBM）
python -m scanner.nextday_calib             # 概率模型校准漂移巡检（常数 vs 数据，漂移即退出码 1）
```

### B 段「榜外异动」次日表现追踪（`scripts/offboard_nextday.py`，2026-10-09）

B 段（`offboard_watch`）的**写侧**（`offboard_launch_log` 逐日落库 + `next_day_pct`
自动回填）上线即有，**读侧一直缺** —— 终端/飞书只展示当轮信号，没有任何出口回答
「B 段信号次日到底行不行」。本脚本是那个读侧，只读 `scanner.db`：

```
python scripts/offboard_nextday.py           # 全部有标签样本
python scripts/offboard_nextday.py --days 20 # 只看近 N 个信号日
python scripts/offboard_nextday.py --tier T2 # 只看某一层
python scripts/offboard_nextday.py --json    # 机器可消费
```

口径 = `next_day_pct`（信号日**收盘** → 次一交易日收盘），与回填写入侧同源。
守护 `tests/test_offboard_nextday.py`。

> 🔴 **2026-11-03 修复：上面这句口径此前是假的**（`offboard_watch.backfill_next_day`）。
> 三个防呆必须齐全，改前务必连着读（`onboard_anomaly.backfill_next_day_pct` 同款）：
> 1. **`nxt < today`**：K 线池末根是**当日盘中 bar**，而回填在交易时段每轮都跑、
>    且只在 `next_day_pct IS NULL` 时写 ⇒ 放行 `nxt == today` 会把标签定成
>    「信号日收盘 → 次日 **09:45 盘中价**」并**永久冻结**（主链路 `backfill_outcomes`
>    是覆盖式重算、能自愈；本链路不能）。实测 703 行两根 bar 都已定稿的样本：
>    46% 与真值差 >2pp、25% 符号相反、**≤−5% 尾部 5.26% vs 真值 12.66%**（下行尾部
>    被砍一半多）、`SZ300695 2026-10-29` 现库 +20.00（盘中涨停）实为 +5.50。
>    代价：标签**延后一个交易日**。`--backfill` 绕不过去 —— 池里 `nxt` 那行当天
>    第一次取数就冻成盘中值，收盘后再读仍是它。
> 2. **`d` 与 `nxt` 之间不得夹着已登记交易日**（`_next_bar_is_next_session`，
>    上限 12 自然日）。旧判据「相差 ≤4 自然日」只够覆盖周末 ⇒ 国庆/春节（8~12 天）
>    会把**节前那一档**整批判成「次日 bar 太远」而**永久**丢标签（实测 `2026-09-30`
>    45 行 0/45，而两根 bar 都在池里）。丢的是整个 regime，不是随机样本。
> 3. **信号日必须 `< today`**（每轮为当天信号找「次日」既找不到又白翻 K 线池）。
>
> 连带两条读侧纪律：`offboard_kline_cache` 的**额度只管补取请求、不管读缓存**
> （否则额度外的票连当日已缓存的 K 线都读不到，`offboard_rejections` 里会被记成
> 「无K线数据(榜外池未覆盖)」—— 而那张表是**最新写入覆盖**，真实理由会被改写，
> 实测 2026-10-23 的 366 只里 126 只当日已缓存）；额度外另有独立理由串
> 「K线未补取(额度外)」，两者对归因完全不同。
>
> 🔧 **历史错标签用 `--repair-next-day` 修**（`repair_next_day_labels`，2026-11-03）：
> `backfill_next_day` 只填 NULL ⇒ 已冻结的错值**不会自愈**。工具用「`fetch_date > nxt`
> 的那份缓存」（唯一能证明次日 bar 已定稿的证据）重算，默认 dry-run，`--apply` 才写；
> **零联网**、可重复跑（1.3s）、验不了的行原样跳过不猜。首次执行（2026-11-03）：
> 903 行里修 698 行（均值 −0.50% → −0.69%，≤−5% 尾部 5.26%→12.6%），
> 跳过 39（次日未定稿）+ 158（该票此后没再取过 K 线）+ 8（本来就对）。
> ⚠ 修过的行**复查一次**：被跳过的两类会随取数自然变可修。
> 修前原值快照在 `logs/offboard_next_day_repair_20261103_before.json`（gitignored）。

**当前读数（2026-10-09，8 个有标签信号日 / 350 行）**：均值 **−0.54%**、
中位 −0.91%、**次日 ≥7% 命中 2.9%**（T1 2.2% / T2 5.3%）；同窗口 `daily_kline`
榜上票池横截面为均值 +0.01%、≥7% 4.76%，按日配对 bootstrap 差值
**−0.77% 95% CI [−2.77%, +0.47%]**（8 天配对，跨 0 = 不可区分）。信号时的
涨幅/量比/主占/5 日累计四个特征与次日收益的相关系数全部 |r| < 0.04。

**为什么它刻意不给结论**：B 段是 `rule_validate` 三个评估器的**盲区**（`--set` 会被
可见性硬校验拦在退出码 3），样本外裁决通道在这里不存在；阈值归属
`config_hot_watch.py`，改动依据走该文件 docstring。一旦这个统计脚本顺口给出
「建议」，它就成了项目的第二个结论源。`test_report_contains_no_verdict_wording`
守住这条。

> ⚠ **配对天数不足 3 天时脚本故意「不出区间」**（`MIN_PAIRED_DAYS`）。
> bootstrap 的重采样单位是「逐日差值」这一个序列，长度 = 配对天数；n=1 时所有
> 重采样都只有一个样本，CI 退化成宽度 0 的 `[d, d]`，打印出来像「区间不含 0 ⇒
> 极显著」，实则是「样本量为一」。开发时真踩到：`--days 3` 打出
> `均值差 -7.39%  95% CI [-7.39%, -7.39%]`。守卫
> `test_paired_ci_refuses_to_report_when_days_below_min`。

### B 段 AI 分析（`scanner/ai_digest/`，2026-11-03）—— **手动触发，不轮询**

**2026-11-03 用户决策：默认 `analyze` 模式 = 综合分析 + 筛选值得关注/买入候选。**
这是**有意打破**本项目「无第二结论源」纪律的产物（个人使用；云端 `/api/ai-explain`
**不变**，仍是纯转述 + 全红线）。代价写死在实现里：analyze 模式**不过红线词表**
（拦了就没法给候选），输出标签如实写「含模型主观判断 · 非系统结论」；唯一保留的
确定性闸是**幻觉巡检**（正文每个数字都必须能在素材里找到，`unverified_numbers`
非空 → 当场标出 + 退出码 5）。回纯转述：`--mode transcribe`（过全部红线）。

```
python -m scanner.ai_digest                  # analyze 模式：最新数据 → 综合分析+候选
python -m scanner.ai_digest --mode transcribe    # 纯转述（过全部红线，exit 3 = 被拦）
python -m scanner.ai_digest --materials      # 只打素材，不出网（无凭据也能跑）
python -m scanner.ai_digest --demo           # 内置样例，零库零网（自检）
python -m scanner.ai_digest --json           # 含 unverified_numbers / mode / source
```

**数据源 `--source print`（默认）= 终端最后一次实际打印的那几行**（m022 表
`offboard_print_snapshot`）。三级回退：`print` → `view` → `log`。

> 🔴 **为什么必须是新表 m022**（2026-11-03 用户口径「今日最后一次打印只有 3 只」暴露的）：
> - `offboard_launch_log` 是**整日累加**（`(date,symbol)` 主键、信号值首写冻结）：实测
>   2026-11-02 有 17 行，而终端那一轮只打印 8 行、更晚轮次可能只剩 3 行。
>   「当日过门过谁」≠「屏幕上最后显示的是谁」。
> - `view_snapshot`（m021）能记每轮，但**被 `RTS_LOCAL_PANEL` 门控**（只有 Electron 壳
>   注入）⇒ 纯命令行跑扫描器时**一条都不落**（实测库里最新快照停在 10-28，而 11-02/11-03
>   都跑过扫描）。拿它当「终端打印」真源会长期静默失效。
>
> 写侧 = `offboard_watch.run_offboard_watch` 末尾 `save_offboard_print_snapshot`
> （落 `top` 含**留存行** —— 终端确实打印了它们，而它们不入 launch_log）；
> `print_seq` = 当轮 `%H%M%S` 单调序，读侧 `ORDER BY print_seq DESC` 取最新一轮。
> 迁移 `m022_offboard_print_snapshot`；守卫 `test_print_snapshot_is_the_terminal_rows_not_daily_accumulation`。

退出码：**0 成功 / 1 未配置凭据 / 2 上游失败 / 3 触红线被拦（仅 transcribe）/ 4 读库失败
或无数据 / 5 幻觉巡检发现编造数字（结果已打印）**。
凭据：`MAGPIE_BASE_URL` / `MAGPIE_API_KEY` / `MAGPIE_MODEL`（放 `.env`，勿提交；
CLI 自己 `load_dotenv()`，与 `unified_scanner.py` 同款）。

**四条边界（改前必读）**

1. **转述模式不产生第二结论源；analyze 模式是用户决策的例外**。素材由
   `material.build_materials` 只读确定性组装（零 I/O / 零时钟 / 零随机，同输入字节级同输出）；
   输出**不落库、不进任何计算路径、不进终端主循环、不进飞书**。
2. **手动触发，不挂主循环**。那边 60s 一轮、单线程串行渲染 ⇒ 自动出网会让
   「刷新频率 = 计费频率」，且一次 20s 外呼会把扫描节拍整体拖慢。
3. **只做榜外异动段（B 段）**。B 段结构上没有排名/连击/复合分（那是 A 段榜单专属量），
   素材面窄，是全段一次转述成本可控的唯一一段。v1 池选 / 回捞 / 榜内飙升三区的整区转述
   **未开** —— 整区对比式描述正好落进 ADR 0001 修订 1 登记的「隐含建议」逃逸区。
4. **红线守卫双端同源、单向包含**。`scanner/ai_digest/guard.py` 是 worker 侧
   `explain/guard.ts` 的移植 + 一批整段转述专属槽位（比较/取优/排序：`更值得`/`优于`/
   `首选`/`相比之下`…）—— 这类话**不带任何买卖动词**，动作槽位一条都拦不住，但它已经是
   结论。漂移守卫 `test_ts_slot_vocabulary_is_covered_by_python_guard` 解析 TS 槽位并逐条
   要求 Python 侧存在（Python 允许是**超集**，因为多了比较槽位）：**只改一侧即红**。
   ⚠ 词表只在 `--mode transcribe` 生效；analyze 模式不过词表（见顶注）。

> ⚠ **素材口径三件事**：① 值取自 `offboard_launch_log`「信号值首次写入即冻结」的快照 ⇒
> 「信号时涨幅」是**当初以什么身份被推出**的涨幅，不是当前价（列名就这么写，不美化）；
> ② 段内顺序直接用 `offboard_watch.sort_key`（T2 在前 → 量比降序），不写第二份排序口径；
> ③ **`next_day_pct` 刻意不进素材** —— 它是绩效读数，模型一转述就成了「信号有效/无效」的
> 判断，而那正是 `scripts/offboard_nextday.py` 拒绝下结论的东西。

> ⚠ **已知边界**：① 本表存的是**全部过门行**而非终端展示的那几行（实测 2026-11-02：17 行
> 过门 / 终端展示 8 行）⇒ CLI 按 `OFFBOARD_DISPLAY_TOP` 截断并如实打出「过门 17 只 · 本次
> 转述前 8 只」；② **留存行（`retain=True`）不入本表** ⇒ 某一轮屏幕上有、当日从未严格过门的
> 票本命令看不到；③ 词表挡不住槽位外说法/拼音/隐含倾向（ADR 修订 1 的承诺降级同样适用）。
> 守卫 `tests/test_ai_digest.py`（50 例：红线对抗 17 + 素材确定性/降级/顺序 + 请求体形状
> + 只读库 + 包级零写 SQL / 禁裸 `except Exception`）。

> ### 历史基准率是素材的一部分（2026-11-03 用户决策，`source.load_baseline_stats`）
>
> 「让模型自己调研」在进程内**做不到**：`/chat/completions` 是纯文本补全，无联网、
> 无 tool-calling 面（该 magpie 网关只暴露这一个端点）。替代实现 = **把项目自己的标签
> 统计当素材喂进去**（`baseline.stats` 一条，`render_baseline_text` 确定性渲染）。
>
> 实测（948 条 `next_day_pct` 标签，口径 = 信号日收盘→次一交易日收盘，命中 = 次日 ≥7%）：
>
> | 维度 | 桶 | n | 命中 |
> |---|---|---|---|
> | 层 | T1 | 750 | 3.9% |
> | 层 | **T2** | 198 | **7.1%** |
> | 成交额 | <0.8亿 | 446 | 2.5% |
> | 成交额 | 0.8~1.5亿 | 228 | 4.4% |
> | 成交额 | **1.5~3亿** | 169 | **9.5%** |
> | 成交额 | 3~6亿 | 85 | **3.5%（最差桶）** |
> | 成交额 | ≥6亿 | 20 | 15.0%（样本少） |
> | 5日累计 | 0~3% | 261 | **1.9%（最差桶）** |
> | 5日累计 | **8~15%** | 273 | **8.1%** |
> | 量比 | ≥10 | 101 | 7.9% |
> | 主力净占比 | ≥10% | 191 | 6.3% |
>
> 整体基线：均值 **−0.79%**、≥7% 命中 **4.8%** ⇒ 这批信号**大概率是跌的**，
> 模型必须把这点说出来，而不是只报喜。
>
> 提示词**强制对齐**：排序理由必须引用桶名与命中率数字；落进已知最差桶必须写进风险；
> `n<30` 的桶标注「样本少」只能当参考。守卫 `test_analyze_prompt_requires_baseline_alignment`。
> ⚠ 素材里这组数是**本区样本内统计**，不是市场先验 —— 标签文本自带「本项目 948 条标签实测，
> 非市场先验」与 n，避免被当成外部事实引用。
>
> ⚠ **单位坑**（开发时真踩到）：`BASELINE_BUCKETS` 的 `cuts` 与 `scale` 必须同单位
> （比较式 `lo <= 原值/scale < hi`）。写成 `(0.0, 0.8e8, ...)` + `scale=1e8` ⇒ 948 行
> 全落进第一桶，打印出「<0.8亿 4.5%（n=948）」这种明显失真的读数。

> **真实端到端实测（2026-11-03，与 `fde-agent-delivery/product1` 同一个 magpie 网关）**
> - 网关后面是**推理模型**（响应带 `reasoning_content`）：一句话要 **26.8s**；全段 8 只 /
>   82 项素材 **10~14s**（首次冷启曾 62s 超时）⇒ `TIMEOUT_S=180`，且**必须显式
>   `stream: false`**（参考项目踩过：中转若默认走 SSE，`resp.json()` 解析失败会被误报成
>   「服务不可用」—— 协议协商问题伪装成故障，最难查）。
> - **`temperature: 0` 不保证同一文案**：同素材跑两次，措辞/分句完全不同，但抽出的数字
>   集合逐项相同 ⇒ 核对看**数字对不对**，别指望两次能 diff。
> - 幻觉巡检（正文出现的数字 ⊆ 素材数字）**3 次全部通过**；`redlined=false`，无一条触红线。
> - 证据落 `logs/ai_digest_e2e_<ts>/`（gitignored）：`run*.stdout.txt` / `run*.stderr.txt` /
>   `meta.json`。重复跑：把三行 `MAGPIE_*` 注进环境后 `python -m scanner.ai_digest --json`。

### 沪深飙升独立区（hot_watch）—— 自检入口

主循环内每轮自动执行，**通常无需手动跑**。此入口用于改规则后快速自检：

```
python -m scanner.hot_watch --offline-demo       # 离线自检：12 条内置样本逐条核对，不联网
python -m scanner.hot_watch --top 5              # 联网跑一轮（连击落内存库，不污染 scanner.db）
python -m scanner.hot_watch --offline-demo --json
python -m scanner.hot_watch --max-percent 5      # 临时覆盖阈值，验证边界
```

`--offline-demo` 全绿退出码 0，任一条不符即 1 —— 改动阈值/排除条件后应跑它，
它是本区筛选规则的回归哨兵（对应单测 `test_offline_demo_all_cases_match_expectation`）。

- **triple_barrier_labels 表**（M2）：(止盈 +7% / 止损 -5% / 时间 3 日) 三屏障标注，
  样本口径与 load_attribution_rows 一致（excluded=0 + 同票同日取最后一轮）；
  幂等重建，旧 next_day 标签链路不动。
- **model_bucket**（M3 第一步）：用已有标签 + score_breakdown 宽表离线训练 LightGBM
  （原生 API，不依赖 sklearn；训练/验证窗带 embargo），输出 walkforward AUC/头部
  提升度基线。小样本可行性验证——结论只用于「是否继续 M3」判断，非权重替换依据。
- **kline_drift（M1.2，自动运行）**：unified_scanner 非交易分支每日对 daily_kline
  锚定窗口做价格 SHA256 指纹比对（雪球前复权价会被除权事件静默重算 → 回测/rescore
  跨期不可复现）；漂移即告警 + 写 logs/finalize.log（同一变更只告警一次）。
  首次自动锚定「截至昨日的 min(可用历史, 250) 根 × 当时 symbol 集合」。

This rebuilds scores via `scanner/historical_rescan.py --rescore` (faithful to the live orchestrator pipeline). Read-only changes to config.py thresholds do NOT retroactively affect `recommendations` — you must use `--rescore`.

> ⚠️ 排序/档位/🎯 画像校准于 `next_day`（次日≥7% hit），但回测默认 `--hold-days 3`。改权重/阈值前先确认优化哪个口径。

## 飞书推送过滤门（`scanner/push_gate.py`，2026-09-28）

**唯一出口 = 飞书卡片**；终端区块**零改动**。纯展示层：不写库、不改 `excluded`、
不落 `recommendations`、不影响回测/归因样本口径。开关 `RTS_PUSH_GATE=0` 整体回滚。

```text
通过(row) = ¬否决(row) ∧ 分级(row) ≥ 兜底档
  分级 = CATEGORY_HIT_RATE[category]（**表外类别一律 C 档**）
     A ≥ PUSH_TIER_A_MIN(0.10) · B ≥ PUSH_TIER_B_MIN(=CATEGORY_HIT_RATE_DEFAULT) · C < B
  兜底(C 档) = 榜内热度：v1 池选 rank≤40 / 飙升A streak≥3 ∨ 排名跃升≥30 / 回捞·榜外 量比≥2
  否决 = 资金流出≤FUND_OUTFLOW_NET_PCT ∨ 5日累计≥OVERHEAT_ACCUM_MAX ∨ 风险硬信号
卡片级 = 通过数 ≥ PUSH_MIN_ROWS ∧ 通过票集变化 ∧ 距上次 ≥ PUSH_MIN_INTERVAL(300s)
```

**三条纪律（改前必读）**

1. **主键只能是类别先验，不能是 `score`。** 实测 n=3543：score 与次日≥7% hit
   **无单调关系**（score=118→4.2%、score=0→0.0%、score=54→21.1%，纯噪声）；
   类别先验逐档吻合（rebound 17.9/17.9、kNF 12.5/12.7、core_dip 6.5/6.6）。
2. **否决阈值全部复用上游单源**，本模块不新造风险阈值。
3. **表外类别必须判 C 档**——`comeback`（实测 hit 2.8%，全场最差）与 `pool_pick`
   （0.021，已退池）均已从先验表删掉，按「未知 → 默认值 0.078」放行会让它们整批
   白拿 B 档（实测 64 只漏过，守卫 `test_out_of_table_categories_are_C_not_B`）。

> ⚠ **2026-09-28 修正：本节原有的「削减 88%」是测量口径错误，已作废。**
> `scripts/push_gate_impact.py` 的样本总体是 `recommendations` 原始行（含 `pool_pick`），
> 但**生产卡片的主体是 `view.main_rows`（已排除 pool_pick）+ `view.hist_rows`
> （`historical_watch.V1_CATEGORIES` 也不含它）——pool_pick 在生产链路里 100% 到不了
> push_gate**。故「804 → 97」是拿门去挡一个它见不到的总体。真实卡片总体只有 v1 五桶
> （实测 30~62 只/日，非 80 只/日）。**这个门在真实总体上砍掉多少，目前未知**——
> 需把 impact 脚本改用真实卡片总体后重跑才能判断，结论可能反过来（本门或许没必要存在）。
> 另：`pool_pick` 已于 2026-09-28 整体退池（见下方「pool_pick 退池」）。

## pool_pick 退池（2026-09-28，v2 池管道整体删除）

**判据：以当前终端输出为准。** `pool_pick` 自 2026-09-14 展示区隐藏、2026-09-21
合池消费方删除后，在终端各区块与飞书卡片里**均无任何呈现**，却仍日产 27~76 行落
`recommendations`（占全部行 47~65%），而 sym-day 去重口径 hit≥7% 仅 **3.0%**（n=986），
低于 `CATEGORY_HIT_RATE_DEFAULT` 0.078 —— 全表唯一负超额桶。

**根因不是「阈值没调好」，是范畴错误**：`build_pool` 无条件收下榜上每个过市值准入的
GEM，唯一筛选是 `¬danger`。它的选择性 ≈50%，语义是「**没被排雷的**」，不是「**满足某
条件的**」。给一个补集配类别先验、配档位、配 A/B/C 分级，本身就不成立。

**同一条规则此前只对 comeback 执行了**：comeback（0.028，全场最差）2026-09-16 被删出
先验表，而更低的 `pool_pick`（0.021）一直留着。守卫
`tests/test_category_priors.py::test_retired_categories_are_absent_from_prior_table`。

**已删除**：v2 池管道（orchestrator 的 build_pool/evaluate_pool/二次排雷/pool_pick 候选）、
`V2_CATEGORY`、`rebuild_pool_picks`、`v2_kline_summary`、`ScanResult.pool_picks`、
`ENABLE_POOL_PIPELINE`/`pipeline_mode`（二者已无读取方）、`scripts/v2_backtest.py`、
`scripts/run_v2_once.py`。**保留**：`scanner/pool.py`、`scanner/danger.py`、
`scanner/matcher.py`、`pool_log` 表与 `save_pool_log`——研究原料，非推荐内容。

**对 v1 五桶等价**（勿重开此论证）：`rps_baseline` 来自 `gem_stocks` 全监控集，与
`all_candidates` 无关；`accum_map` 按 symbol 覆盖，双挂票同值重算无差异；
`collect_market_extra`/`collect_fund_risk` 均为「全市场一次拉取 + 本批过滤」无批次上限。

**⚠ 三处不能跟着删**（存量 988 行仍在 DB，退池当天当日也仍有行）：
- `view/assemble.py` 的 `main_recs` 排除条件——**删掉会让 pool_pick 突然混进 v1 主表**；
- `_stg_map` / `CAT_LABEL` 的标签映射——供存量行解析（故注册表**保留条目**，只翻 `live_produced`）；
- `dal.save_recommendations` 的平分刷新例外已删（无候选后永不可达）。

**净效果**：归因样本聚合 hit 由 **5.0% → 6.8%**（+1.8pp，同窗口只改过滤的对照测量）。

**未决项**：剔除 pool_pick 后 `OR_SMALL_SECTOR` 实测 0.580→0.417（漂移 28.1%，越容差）
——该 OR 因子此前是在**含 pool_pick 噪声的样本**上标定的。改常数属行为变更，须先过
`python -m scanner.rule_validate`（§B1）。故本次**未**重写 `nextday_calib.json` 快照
（`--write` 的规定触发条件是「改了常数之后」，本次未改）。

## 目标函数（2026-09-14 定稿，唯一口径）

**次日≥7% hit 率**是系统唯一的类别先验口径 —— 排序、档位、🎯 画像、类别准入**全部**用它。
（2026-09-21 起「唯一例外」不复存在：平均超额收益的最后一位消费者 `decision.market_gate`
择时门随终选参考区删除，`scanner/decision.py` 整个模块已不在仓库里。）

**唯一手抄源 = `config_scoring.CATEGORY_HIT_RATE`**（+ `_DEFAULT`）。下游一律派生，不得复制：

| 消费方 | 派生方式 |
|---|---|
| `nextday_prob.BASE_RATE_BY_CAT` | **别名**（`is` 同一对象，非 copy） |
| `config_scoring.COMPOSITE_CAT_BASE` | `(hit − 基准) / (最高 hit − 基准) × 10` |

（2026-09-14 删除的 `decision.DECISION_GATED_CATEGORIES` / `DECISION_CATEGORY_SPECS`
两行随决策层移除；重建决策层时需恢复派生关系与守护。）

守护：`tests/test_category_priors.py`（结构/派生关系；数值漂移另有 `test_nextday_calib.py`）。
改动这类**结构性**口径别只跑 `rule_validate` —— 它的三个评估器
（`stored-score` / `nextday-prob` / `rescore`）**都看不见 `COMPOSITE_CAT_BASE`**，
纯搬迁（取值未变）必然报「证据不足 / 翻转 0 天」。对**等价变换**要另证
（比较改造前后的常量取值 + 生产函数体是否逐字节相同），对**行为变更**要列出受影响的类别集合差异。

## Verification order

After code changes: `ruff check` → `mypy` → `pytest tests/` (unit) → optionally `--run-smoke`.

After **weight/threshold/constant** changes, additionally: `python -m scanner.rule_validate`
(样本外验证门，见上)。改 `nextday_prob` 常数还要重写校准快照：
`python -m scanner.nextday_calib --write`，否则 `tests/test_nextday_calib.py` 会 fail。

After touching **`scanner/pipeline/`** (or anything in `scan_with_raw`):
`pytest tests/test_pipeline.py`.

> ⚠️ **黄金样本工具已删除（2026-09-28）**：`scripts/golden_scan.py` + `scripts/golden/`
> （4 份基线，1.8 MB）曾是「拆 `scan_with_raw` 输出逐字段一致」的那把尺子。第 3 步
> （继续拆）已决定不再做，工具失去唯一用途；且基线输入从**当前 DB** 重建、随库生长
> 结构性必腐，最后重建后四日期又全红（干净树复现 = 腐烂而非等价破坏）——
> **常红的守卫等于没有守卫**。要复原查 git 历史：`git log --diff-filter=D --
> scripts/golden_scan.py` 找到删除提交，再 `git show <sha>^:scripts/golden_scan.py`
> 取回脚本、同法取回 `scripts/golden/*.json`。

After touching **`scanner/db/`**: `pytest tests/test_migrations.py tests/test_schema_migration.py`.

## Architecture

```
unified_scanner.py          # CLI entry point, main loop, DB init
scanner/
  orchestrator.py           # scan_with_raw(): candidate pool → classify → score → return ScanResult
  data_source.py            # adapter pattern: XueqiuAdapter / ThsAdapter / FallbackAdapter
  api.py                    # Xueqiu HTTP calls (session, kline, biaosheng, market caps)
  ths_api.py                # THS official finance API (K-line fallback)
  database.py               # SQLite CRUD: recommendations, appearances, daily_kline
  config.py                 # ALL thresholds, weights re-exports, env flags (single source)
  config_push.py            # 飞书过滤门阈值（A/B 档边界、兜底、节流）
  categories.py             # Category registry (CATEGORY_REGISTRY): single truth for label/color/priority/suggest
  models.py                 # KlineBar, StockInfo, Candidate, ScanResult, RecommendationRow
  analysis.py               # K-line pattern analysis (new_face/momentum/rebound/short_term scoring)
  enhancer.py               # Live enrichment: fund flow, market cap, turnover, RPS, heat amplification
  validator.py              # Post-score validation (overbought, risk flags)
  ranking.py                # Composite ranking + tier assignment (档0-3) + nextday mark
  display.py                # Terminal rendering with ANSI colors
  feishu.py                 # Feishu webhook push
  backtest.py               # Historical backtest + outcome backfill
  portfolio_backtest.py     # Portfolio-level backtest with --rescore support
  historical_rescan.py      # Re-run live pipeline on historical data (--rescore)
  nextday_attribution.py    # Next-day return attribution
  nextday_calib.py          # 概率模型校准重算 + 漂移巡检单源（配 nextday_calib.json 快照）
  rule_validate.py          # 规则/常数改动的样本外验证门（B1；改权重前必跑）
  prevday_perf.py           # (top-level) Multi-day performance summary
  hot_watch.py              # 沪深飙升·极可能大涨独立区（2026-09-11 合入，与主线口径解耦）
  push_gate.py              # 飞书推送严格过滤门（2026-09-28，纯展示层，终端不套用）
  core_themes.py            # Core theme dip-buying opportunities
  comeback.py               # Comeback (回马枪) strategy
  concept.py                # Concept/theme board fetching (East Money F10)
  sector.py                 # Sector clustering
  weights.py                # Scoring weight tables (NEW_FACE_WEIGHTS, MOMENTUM_WEIGHTS, etc.)
  holidays.py               # Chinese trading calendar
  trading_session.py        # Trading hours detection
  indicators.py             # Technical indicators (RSI, KDJ, MACD, BOLL, etc.)
  minute_bar.py             # Intraday minute bar merging
  intraday_fetch.py         # Parallel minute data fetching
  kline_fetch.py            # Parallel K-line fetching
  features.py               # Feature engineering
  walkforward.py            # Walk-forward optimization
  market_extra.py           # ZT pool + fund flow data (East Money push2delay)
  data_health.py            # Data quality checks
  net.py                    # HTTP utilities, East Money tokens
  utils.py                  # Shared utilities (to_float, clear_screen, etc.)
  log_utils.py              # Result logging
  candidates.py             # Candidate pool management
  candidate_pool.py         # Pool selection logic
  rank_trend.py             # Rank trend tracking
  ranking_snapshot.py       # Ranking snapshot persistence
  patterns.py               # Candlestick patterns
  fundamentals.py           # Fundamentals filtering (pywencai)
  pipeline/                 # 主扫描通路的阶段纯函数（等价变换产物，改前必读包 docstring）
    pool.py                 #   市值过滤 / 现价行情组装
    features.py             #   RPS 基准 / 分时趋势挂载
    buckets.py              #   分类分桶与排序
    scoring.py              #   加分累加 / 风险硬过滤（v2 池选重建已删）
    tactics.py              #   盘中操作纪律标签
  db/
    migrations.py           # 版本化 schema 迁移清单 + schema_migrations 账本
scripts/                    # Analysis/verification scripts (not production)
tests/                      # pytest suite
```

## Key facts an agent would miss

- **Category registry** (`scanner/categories.py`) is the single source of truth for all strategy categories. When adding/modifying a category, edit ONLY `CATEGORY_REGISTRY` there — all other modules derive from it.
- **Config is the single source for all thresholds** (`scanner/config.py`). Do not hardcode magic numbers elsewhere. If you need a new threshold, add it to config.py and import it.
- **`scanner/config.py` re-exports** from `scanner/weights.py`, `scanner/holidays.py`, and `scanner/categories.py`. The public import path `from scanner.config import X` is used throughout the codebase — maintain backward compatibility.
- **DB file** is `scanner.db` at repo root (gitignored). Created automatically by `init_db()`.
- **⚠ 备份 WAL 库不能 `cp`**（2026-09-13 实测踩坑）：`scanner.db` 是 WAL 模式，
  数据可能全部还在 `scanner.db-wal`（当时 12.9 MB）里。只 `cp scanner.db` 拿到的是
  checkpoint 前的旧页——副本 `recommendations` 是 **0 行**而真库 5070 行，**等于没备份**。
  必须用 `src.backup(dst)`（`sqlite3` 的 Online Backup API，支持热备），或先
  `PRAGMA wal_checkpoint(TRUNCATE)` 再 cp。**备份后必须校验行数。**
  现行完整备份：`scanner.db.bak-20260913`（5070 行已校验）。
- **schema 迁移走版本化清单**（`scanner/db/migrations.py`，2026-09-13）：
  新增迁移在 `MIGRATIONS` **末尾追加** `Migration(id, desc, check, up)`，id 用
  `mXXX_简述` 且递增——**id 发布后不得改名/删除**（老库会当新迁移重跑）。
  `check()` 判断是否已满足（存量库靠它回填账本，`up()` 不会被重跑）；
  `up()` 失败 → 回滚 + **原样上抛** + **不写账本** → 下轮重试（绝不能静默跳过，
  这是 2026-09-11 `market_extra_cache` v4 事故的根因）。
  查迁移状态：`python -c "from scanner.db.migrations import migration_state; ..."`。
  不要再往 `init_db()` 里加 `PRAGMA table_info` 探测块。
- **Data source env vars**: `RTS_DATA_SOURCE` (auto/xueqiu/ths), `HITHINK_FINANCE_API_KEY` (for THS fallback), `RTS_FEISHU_WEBHOOK`.
- **Beijing timezone** (`BEIJING_TZ`, UTC+8) is used everywhere for time logic. Never use naive local time.
- **Fail-open design**: External data fetches degrade gracefully. Catch only `scanner.utils.EXTERNAL_FAILURES` (OSError / timeout / requests / sqlite3.Error / ValueError / KeyError). Never bare `except Exception`. Programming errors must bubble to main loop.
- **Smoke tests** are marked with `@pytest.mark.smoke` — they need real `scanner.db` + network. Default `pytest` skips them.
- **`--rescore` is required for P&L validation**: `recommendations` table stores frozen scores from old weights. Changing thresholds in config.py does NOT retroactively change past scores.
- **Windows encoding**: `unified_scanner.py` sets `sys.stdout.reconfigure(encoding="utf-8")` on win32. Console output uses Chinese text + emoji.
- **Feishu webhook** (`FEISHU_WEBHOOK` in config.py): check for leaked tokens in git history (`git log -p -S "open.feishu.cn" -- scanner/config.py`). **Bot needs rotation.**
- **`pullback` category** is retired (live_produced=False) but kept in `CATEGORY_REGISTRY` for historical backtest/attribution. Do NOT remove it.
- **`hot_watch` 独立区（`scanner/hot_watch.py`，2026-09-11 合入）与主线完全解耦，改动前务必确认口径**：
  样本面是**沪深主板+创业板**（主线 `filter_gem_stocks` 只做创业板 300/301）；口径是
  「当日 momentum + 榜单热度跃升」（主线是 `next_day` 次日≥7% hit）。结果**不写
  `recommendations`**、不参与复合评分/档位/🎯 画像、不进飞书主卡片，连击只落
  `hot_watch_hits`。开关 `RTS_HOT_WATCH=0` 可整体关闭。
- **个股资金流取数域收敛 + 接口换型（2026-10-15，`market_extra.py`）**：东财 clist
  全市场分页接口被 WAF 按**路径**封锁（所有 host/协议/方法均握手后被断）→ 迁到
  同 host 的 `ulist.np/get` 显式 secid 批量（500 码/批，1000 → 502；响应行与
  clist 同字段码，`_absorb` 原样复用）。**取数域同时从全市场 5305 只收敛为
  创业板全集（300000-302999 枚举，is_gem 全空间）∪ 注册码**（`register_fund_flow_codes`，
  榜内主板票由 `collect_market_extra` 自动注册 —— A 段量比/榜内异动段读快照依赖
  主板行）；进程缓存命中条件 = TTL 未过 **且** 注册码 ⊆ 上次拉取域（榜单换血
  触发重拉）。非创业板非榜单的 ~3000 只主板票从无消费方，不再拉取。语义变化：
  ①任一批失败不置 done（clist 时代缺页被当完整快照静默缓存 300s）；②批级重试
  一次吸收瞬时断连；③「拉取完成但部分批次失败」显式告警。
  ⚠ **2026-10-16 修复：枚举域尾部批「无上市票」曾被误判为批级失败** —— 302500-302999
  全为未发行码 ⇒ 该批恒回 `rc=102 + data=null`（实测；`ut` 填错仍回 `rc=0` 带数据 ⇒
  该 rc 不是通用错误码）⇒ 旧代码「data 非 dict 即失败」使**末批恒失败** ⇒ `done` 永不
  置位 ⇒ 快照全天只落当轮候选（实测 19 行 vs 完整 5059 行）⇒ B 段/榜内异动段全天零
  产出（当日终端 `v1 池选`/`沪深飙升` 三段全空的直接原因）。现语义：**首批** 0 行 =
  整体不可用（该段含 300000-300499 连号码，正常市况必有票）→ 快速失败 + 60s 短退避；
  **其余批** 0 行 = 该码段无上市票 → 正常。另：落库一律写**本次取到的全部行**
  （旧实现「部分结果只存候选」把瞬时的取数不完整放大成读侧宇宙塌缩；"部分"现只由
  缓存 TTL 60s/300s 承担，`_last_ff_partial` 已删）。
  ⚠ **push2 家族有 IP 级限频风险**：2026-10-15 验证时段探针密集触发后，
  push2delay/push2/82.push2 的 ulist 也被断连（直连+代理同灭，持续 >10 分钟，
  baidu/datacenter-web 正常）。生产节拍（6 批/300s）远低于触发闻值，但连续
  手动调试后可能出现「ulist 也不通」，等待冷却即可恢复，勿误判为代码故障。
- **雪球两个行情接口字段不同，勿互换**（2026-09-11 实测）：`batch/quote.json`（批量，
  2 请求/100 票）**没有** `volume_ratio`/`limit_up`/`limit_down`（恒 None），但有
  `last_close`；`quote.json?extend=detail`（单票）才有这三个字段。故 hot_watch 用
  batch 做排除与打分，涨跌停价由 `last_close` 推算（`limit_prices`），仅对最终前 N 名
  补拉 detail 拿量比。
- **「实时行情覆盖」里量纲字段与有符号字段不可一刀切**（2026-10-14 实测故障，
  `offboard_watch._apply_live_quote`）：覆盖守卫曾对所有字段一律 `val > 0` —— 对量纲
  字段（price/volume/amount/turnover/市值，0 = 停牌或脏值）是对的，但 **`percent`
  是有符号的**，票一翻绿就被挡在门外 ⇒ 快照里冻结的**陈旧正涨幅永远留下**，而同行的
  price/volume/amount 照刷成实时值。实测 300758 七彩化学：快照 09:44:35 停在 +2.85%
  （12.29），10:17 实时已 **11.80/−1.26%**（last_close 11.95），终端仍显示 **+2.85%** ——
  同一行里现价是新的、涨幅是旧的，**两者对不上**，比「整体略旧」更伤：它看起来像
  *算错了* 而不是 *旧了*。更糟的是门也读这列（`offboard_gate` 的 `percent > HOT_MIN_PERCENT`
  = 0），已翻绿的票会持续以「上涨异动」身份留在榜外异动段，直接违反本段「不接跌」的立段前提。
  修法：`_SIGNED_LIVE_FIELDS`（现只含 `percent`）只挡 `None`，量纲字段仍挡 `<= 0`；
  守卫 `test_apply_live_quote_accepts_negative_percent_over_stale_positive` +
  `test_apply_live_quote_still_rejects_nonpositive_magnitude_fields`（后者防**反向**过度放宽）。
  ⚠ `offboard_launch_log.percent` 的**冻结**语义（同上，「信号值首次写入即冻结」）**不受本次
  修复影响**，刻意不动 —— 那是「它当初以什么身份被推出」的存档，不是展示值。
- **资金流快照的 `volume` 是「手」，本仓其余 volume 是「股」**（2026-10-16 修复，
  `market_extra._absorb`）：东财 `f5` 单位是**手**，而雪球批量报价（经
  `offboard_watch._LIVE_FIELD_MAP` 的 `("volume","volume")` 覆盖同一行 payload）与展示层
  `render._fmt_hot_volume_hand`（÷100 后显「手」）都是**股**。单位不统一 ⇒ 未被实时价
  覆盖的行（留存行、实时补价失败轮、排名 >100 的行）成交量列小 **100×**，且同一列里
  两种单位混用。铁证：`scanner.db` 里 `SZ300001` 的 `amount/price/volume = 99.2`（≈100）。
  修法：在 `_absorb` 一次性 ×100 归一到股（那里是唯一知道 f5 单位的地方）。
  ⚠ A 段（`hot_watch`）与榜内异动段（`onboard_anomaly`）走雪球股口径，**本就正确**，
  本故障仅榜外段；改这条时不要顺手动那两处。守卫 `test_absorb_captures_quote_snapshot`。
- **榜外段「反复进前十」粉名/🔥 标识 —— 已整体删除（2026-10-16，用户决策）**：
  曾有四版沿革（m019 当日分支 → m020 在场率 → 三/四版跨日 top_hits 求和），
  详见 git 历史（config_hot_watch.py 已删的注释块全录）。删除范围：
  `OFFBOARD_REPEAT_*` 两常数、`recent_repeat_counts`、`repeat_days` 字段与回填、
  终端 MAGENTA 粉名、飞书 🔥 尾标、`offboard_subtitle` 文案段。守卫改为反向：
  `test_offboard_subtitle_has_no_repeat_marker` + `test_repeat_tail_card_removed_from_card`。
  **刻意保留**：`offboard_launch_log.top_hits` 落库照常（`top_hits+excluded.top_hits`，
  前 N 之外恒 0，2026-10-16 计数口径修复不受删除影响）与 m020 的
  `gate_hits`/`offboard_round_log` —— 列已发布不删，作研究原料。
- **雪球 cookie 握手会被反爬挑战挡掉（2026-10-21 实测，`scanner/api.py`）**：`GET
  https://xueqiu.com/hq` 用 `config.HEADERS` 里那条桌面 Chrome 120 UA 请求时，雪球 WAF
  返回 **HTTP 567「请求异常已被安全策略拦截」** 页面，**只写 `acw_tc`、不写 `xq_a_token`**。
  没有 token 的会话调任何 `/v5/` 接口都回 400 + `error_code=400016` ⇒ 症状是终端
  「雪球 session 疑似失效(HTTP 400)...飙升榜数据为空」——**看着像 cookie 过期，其实是握手
  第一步就被拦**，故旧版「重建 cookie 后重试」自愈会自己空转（重建用的还是同一个被拦 UA）。
  修法：`_XUEQIU_HANDSHAKE_PROFILES` 按序试多档 UA（雪球 App / iPhone 微信 / 裸短 UA），
  **判据是 `xq_a_token` 是否拿到（`_has_auth_cookie`），不是 HTTP 200**；567 已并入
  `_is_session_expired` 的失效信号。实测带 token 后**同一 Chrome UA** 调
  new_list/kline/batch/minute/quotec 全部 200 ⇒ API 侧只认 token、不校验 UA。
  ⚠ **入口只能是 `/hq`**：「行情中心」的另一写法 `https://xueqiu.com/S/`（及
  `/S/SZ300750`、站点首页）**永远不发 `xq_a_token`**，只写 `acw_tc`（纯 WAF cookie），
  任何 UA 都一样（2026-10-21 实测矩阵）。故「换个入口绕过去」是死路 —— 换入口
  拿到的是 200 + 无 token，比 567 更难识别。
  守卫 `tests/test_api.py::TestSessionExpirySelfHeal`（567 触发重建 / 无 token 判失败 /
  试满全部 UA 档位）。**别再对着「cookie 过期」方向查**：先 `print(session.cookies.get_dict())`
  看有没有 `xq_a_token`，没有就是握手被拦，与登录状态无关。
- **`.env`** file contains secrets (THS API key, Feishu webhook override). Never commit it.

## Testing notes

- `test_data_source.py` / `test_market_extra.py` depend on optional `pandas`/akshare — may fail on different environments.
- Integration tests (`--run-smoke`, ~16 cases) require `scanner.db` with real data + network access.
- **Avoid vacuous assertions**: If a test depends on a mock callback being called, explicitly assert the call happened.

---

## 2026-11-25 从 AGENTS.md 迁出的证据数字（瘦身存档）

以下只供复核口径与沿革，**不进入口文档**；原文出处为当时 AGENTS.md 的「目标函数 / Key facts」。
硬约束（三条防呆、单源路径、守卫名）仍留在 AGENTS.md，此处不重复。

- **v1 池选评分列**：类内 IC −0.020 vs 类别先验 +0.027（n=70 天 walkforward）⇒ 分数不进排序/不进表。
  全池 top-3 口径会把类别构成效应误读成「分数有效」（score 看着 +3.10pp）。证据 `legacy/scripts/rerank_backtest.py`。
- **AI 排序下线**：Phase 2 模型排序 vs 确定性排序 ΔIC +0.0300 [−0.020,+0.080]（30 天重建池 / 29 天可比，不显著）；
  机制：`system_p` 在池内 86% 行并列，模型优势全来自「它也用了主力净占比」。数字出自守卫 v3 回放；
  v4 修「当日已冲高」误拦（1/30 天）后结论不变。`ai_digest/rerank.py` 保留为证据载体，无 CLI 入口。
- **B 段 N 日主力净流入门**（唯一有样本外证据的 B 段新门）：948 条已标注样本 / 25 个交易日，按日等权配对 bootstrap：
  Δ命中 +1.43pp CI[+0.33,+2.67]，逐日正 17 / 负 4（符号检验 p=0.0009），jackknife Δ∈[+1.10,+1.65]，窗口 10~30 全正。
  与当日主力净占比不共线（r=+0.051）⇒ 增量信息。序列来自 `market_extra_cache`，零新增请求；与 `ann_event_backtest.py` 的公告门两门合并即失效 ⇒ 分门用。
  已否决伪信号：龙虎榜 bootstrap CI +9.19pp 但逐日正 8 / 负 9（p=0.815）= 少数天拉起来的；公告在 B 段参与日仅 2~5 天。
  v1 主线公告结论段特异：「对外担保」「股权激励类」Δ −6.6pp、逐日 0/12~0/14、p≤0.001、分半同向。
- **幻觉巡检容差**：认下 721（前四项和）需 0.1% 容差，而该容差下真编造数字误放率 53.8% ⇒ 宁可偶尔误报，闸门不焊死。
- **research 工具实测**：网关支持 tool-calling（`finish_reason=tool_calls`）；非流式被 CDN 以 524 掐断 100s，流式 5s；
  requests 对无 charset 的 text/* 默认 ISO-8859-1 ⇒ SSE 必须显式 UTF-8 解码；
  东财 fflow `klt=101` 是日频（121 个交易日，`klt=1` 取不到 0 点）；东财公告 `columns` 是字符串列表；
  `daily_kline.percent` 不是 `pct`、`appearances` 无 category/score/excluded、东财是 `main_net`/`super_net`/`turnover`。
- **pool_pick 退池**时存量 988 行仍在 DB ⇒ 三处映射不能跟着删（见 AGENTS.md 硬约束）。
- **`offboard_rejections` 不同锚实测**：`SZ300063` launch +2.05 vs rej −1.83 ⇒ 跨表 join 会拼出两个时刻。
- **慢框架**：TradingAgents-Astock 单只票 2~5 分钟（延迟闸上限 2 分钟），且价值投资视角与 next_day hit 口径不必然同向 ⇒ 已删除。
