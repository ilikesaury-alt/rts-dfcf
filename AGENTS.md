# AGENTS.md

## What this is

A-share (创业板) stock scanner: watches Xueqiu biaosheng (飙升) leaderboard, scores candidates across 5 strategy buckets (rebound / known_new_face / momentum / new_face / short_term), surfaces them for a "next-day big-rise" read. SQLite-backed, dual data source (Xueqiu primary + THS fallback).

**输出形态**：各自成表、互不排名、不给结论。终端区块：`v1 池选`（榜上主线五桶）/
`沪深飙升 · 极有可能大涨` 三段（榜内飙升 / 榜内异动 / 榜外异动）。`v1 回捞` 终端隐藏、
飞书卡片保留。系统**不产出任何短名单或综合判断**——历史上决策层/终选参考区/综合摘要
均已删除（它们构成第二结论源；系统唯一有证据的口径只有类别先验，见「目标函数」）。

## AGENTS.md 维护纪律（别往这儿堆细节）

- **默认不改本文件**：新增功能只去下方架构树加一行模块名。
- **只有三类东西配进本文件**：①改错会静默算错的单源/口径硬约束 ②验证命令
  ③一行踩坑提醒。原理、口径推导、证据数字、沿革史一律写进模块 docstring、
  测试与 commit message。
- **新条目单条 ≤ 2 行**；本文件总行数 ≤ 330（`tests/test_agents_doc.py` 守）。
- **证据数字 / 口径推导 / 沿革史** → `docs/HISTORY-agents-full-2026-11.md`；本文件只留硬约束。
- **写之前自问**：删掉这条会不会有人踩坑？不会 ⇒ 不写。已写进去的可删就删。

## Commands

面向人的完整命令速查表（参数 / 场景 / 环境变量 / 常见坑）见 `COMMANDS.md`；下面是精简版。

```
python unified_scanner.py            # 60s refresh；120 = custom interval；--no-feishu
python stock_report.py 300319        # 个股深报（名字也行）
python today_report.py [--date D --top N]
python prevday_perf.py [--days 0]
python backfill_kline.py             # 收盘后手动回填 K 线

python -m pytest tests/ [--run-smoke]        # --run-smoke 需真库+网络
ruff check . / ruff format . / mypy scanner/

# B 段（榜外异动）次日表现追踪（只读库，刻意不给结论）
python scripts/offboard_nextday.py [--days N] [--tier T2] [--json]
python scripts/offboard_nextday.py --repair-next-day [--apply]   # 修历史错标签，默认 dry-run
python scripts/shadow_feature_backtest.py [--no-fetch]   # B 段新数据源的回溯样本外检验
python scripts/buy_priority_report.py    # 盘中买入优先级反馈报告（独立脚本·只读库·~8s）
# 证据集入口 docs/EVIDENCE.md（实测数字总表·七条可复现命令）——改动后重跑更新
# 旧样本外验证门 / 概率校准 / P&L 回测已归档 legacy/，不进主程序命令（见 legacy/README.md）。

# AI 分析（手动触发，不轮询，不挂主循环）
python -m scanner.ai_digest                  # 常用：research 默认，读面板原文，模型自查后给判断
python -m scanner.ai_digest --brief | --limit 3  # 一屏 / 每区前3只（想快就用）
python pick.py --clipboard                   # 指定票：终端按 c → 剪贴板（等价 --symbols）
python -m scanner.ai_digest --mode analyze | --mode transcribe | --materials | --demo | --json  # B段算账/转述·零出网自检
# 退出码 0/1未配置凭据/2上游失败/3触红线/4读库失败/5幻觉巡检发现编造数字
# 凭据 MAGPIE_* 放 .env。红线守卫与 worker 侧 explain/guard.ts 双端同源：
# 只改一侧即红（test_ts_slot_vocabulary_is_covered_by_python_guard）。


# 沪深飙升独立区自检（改规则后必跑，回归哨兵）
python -m scanner.hot_watch --offline-demo   # 12 条内置样本逐条核对，全绿 exit 0
```

## Verification order

代码改动：`ruff check` → `mypy` → `pytest tests/`（可选 `--run-smoke`）。
**类别先验/阈值**改动：`pytest tests/test_category_priors.py`，并列出受影响类别集合。
**`scanner/pipeline/`**（或 `scan_with_raw` 其余部分）：`pytest tests/test_pipeline.py`
（`scan_with_raw` 本身无自动守护，只能 `scripts/replay_source_swap.py` 离线回放人工比对；
黄金样本工具已删除——常红的守卫等于没有守卫，复原方式查 git 历史）。
**`scanner/db/`**：`pytest tests/test_migrations.py tests/test_schema_migration.py`。
⚠ 旧样本外验证门已归档 `legacy/`；当前终端主链路**没有**自动化样本外门，
改权重/阈值前先确认优化哪个口径（唯一口径：次日≥7% hit）。

## 目标函数（唯一口径）

**效率是前提**（2026-11-03 用户决策）：次日异动是**分钟级**生意 —— 分析再好、
出来晚了就没用了。新增维度/分析手段**一律先过延迟闸**（单只票 ≤ 2 分钟出结论），
慢的手段只能进**离线旁路**，不得进主循环/终端/飞书。
⚠ 慢框架（含 TradingAgents-Astock）已评估并删除，勿恢复（理由见 HISTORY）。
**次日≥7% hit 率**是系统唯一类别先验口径——排序、档位、🎯 画像、类别准入全用它。
**唯一手抄源 = `config_scoring.CATEGORY_HIT_RATE`**（+ `_DEFAULT`），下游一律派生不得复制：
`config_scoring.COMPOSITE_CAT_BASE` = `(hit−基准)/(最高hit−基准)×10`。
活消费方：终端「类别·先验」列 / 飞书 push_gate 分档 / `prior_flow_conflict`。
守护：`tests/test_category_priors.py`（结构/派生）。⚠ 等价变换须另证（常量取值 +
生产函数体逐字节相同）；行为变更须列出受影响类别集合差异。
**退池类别**（`comeback` 0.028 / `pool_pick` 0.021，均低于默认 0.078）已从先验表删除、
注册表保留条目只翻 `live_produced=False`（`pullback` 同理，勿删）。守卫
`test_retired_categories_are_absent_from_prior_table`；表外类别在 push_gate 必判 C 档。
🔴 **用户 2026-12-08 定稿真实口径 =「盘中买→当日收盘」**（次日卖是执行层）。⚠ 主线 recommendations 在该口径下**所有现役类别均负期望**（追飙升榜=盘中追高），**别把「类别·先验」列直接换成日内收益**——它会变成一片负数且不再是"类别好坏"。用户决策：不建验证框架，只对账——见下方两条。
🔴 **+1.47% 是「全天每轮」口径的幻觉**（一天 450 次机会里事后挑，实盘做不到）；`scripts/pick_ledger.py` 按**每天最后一轮 14:57**（你实际看到的版本）对账：当日均 **−0.01%**、次日均 **−2.21%**（n=45）。引用日内收益必须标明"每轮"还是"最后一轮"，不得混用。
🔴 **买得越早越好、次日卖全亏**（`scripts/pick_timing_probe.py`，15天回放）：当日均 10:30 +4.51%/11:30 +2.00% → 14:57 +0.04%；次日收益所有时点均负（−1.74%~−3.04%）。「盘中买→次日卖」在回放里**没有任何时点能赚次日钱**；只有"早买+当日收盘卖"有正收益，但 10:30 样本仅 8（多来自粘性跨日票），稳健性存疑。

## 单源纪律（改前必读）

- **Category registry**（`scanner/categories.py::CATEGORY_REGISTRY`）：类别 label/color/
  priority/suggest 的唯一真相。改类别只改这里，其他模块派生。
- **Config 单源**（`scanner/config.py`）：所有阈值/权重的唯一来源，勿在别处硬编码。
  它 re-export 自 `weights.py` / `holidays.py` / `categories.py`，公共导入路径
  `from scanner.config import X` 全仓使用，保持兼容。
- **push_gate 否决阈值**复用上游单源，本模块不新造风险阈值。其门公式：
  通过 = ¬否决 ∧ 分级≥兜底档；分级 = CATEGORY_HIT_RATE（表外→C）；兜底(C) = 榜内热度
  （v1 rank≤40 / 飙升 streak≥3∨排名跃升≥30 / 回捞·榜外量比≥2）；
  否决 = 资金流出 ∨ 5日累计≥OVERHEAT_ACCUM_MAX ∨ 风险硬信号；节流 300s。
  纯展示层（不写库/不进回测）；`RTS_PUSH_GATE=0` 只关面板 gate 视图（终端过门区 2026-12-23 已移除），
  旧飞书口径用 `RTS_FEISHU_SOURCE=view` 恢复。⚠ 2026-11-27 起生产飞书只推 ≡ 横截面。
- **schema 迁移**走版本化清单（`scanner/db/migrations.py`）：`MIGRATIONS` **末尾追加**
  `Migration(id, desc, check, up)`，id `mXXX_简述` 递增，**发布后不得改名/删除**。
  `check()` 判已满足（存量库靠它回填账本）；`up()` 失败 → 回滚 + 原样上抛 + 不写账本
  → 下轮重试（绝不能静默跳过）。不要再往 `init_db()` 加 `PRAGMA table_info` 探测块。

## 硬规则 / 易踩坑

- **K 线缺口补数已自动化**：主循环盘后自动跑 `backfill_kline.py --days 400` 与 `mbl_backfill_pool.py --all`（`scanner/after_hours.py`，每交易日一次·fail-open·脚本幂等）；主循环只定稿今日 bar、不补历史缺口，漏跑会让掉榜票次日 K 线永久缺失 → 标签空洞（2026-12-08 累积 564 行）。`diag_health.py` 看空洞率、`scripts/verify_label_integrity.py` 查前视。
- **公告缓存读侧必须 `notice_date <= signal_date`**（`scanner/announcement_cache.py`，m025）：缓存天然含未来公告，不过滤即前视；水位失败不推进、缺水位/过期须告警，别把「没取到」读成「没有公告」。
- **WAL 库备份不能 `cp`**：必须 `sqlite3` Online Backup API（`src.backup(dst)`）或先
  `PRAGMA wal_checkpoint(TRUNCATE)`；**备份后必须校验行数**。
- **Beijing timezone**（`BEIJING_TZ` UTC+8）用于一切时间逻辑，勿用 naive local time。
- **AI 归档只进 `logs/ai_digest/`，不回灌提示词**（`ai_digest/archive.py`）：档案是主观判断、
  不含次日绩效；喂回下次分析即成第二结论源＋前视。累计事实/标签走 DB，不靠档案。
- **Fail-open**：外部取数优雅降级，只 catch `scanner.utils.EXTERNAL_FAILURES`
  （OSError/timeout/requests/sqlite3.Error/ValueError/KeyError），**禁裸 `except Exception`**；
  编程错误必须冒泡到主循环。
- **`recommendations` 存冻结分**：改 config 阈值不回溯改旧分（历史回放须显式重算）。
- **DB** = 根目录 `scanner.db`（gitignored，WAL 模式，`init_db()` 自动建）。
- **`.env`** 含密钥（THS key、Feishu webhook 覆盖、MAGPIE_*），勿提交。
  Feishu webhook 曾泄露过，**bot 需轮换**（`git log -p -S "open.feishu.cn"` 查历史）。
- **Windows**：`unified_scanner.py` 已设 stdout utf-8；终端输出中文+emoji。
- **Smoke tests** 标 `@pytest.mark.smoke`（需真库+网络），默认 pytest 跳过。
  测试避免 vacuous assertions：mock 回调被调用要显式断言。
  `test_data_source.py`/`test_market_extra.py` 依赖可选 pandas/akshare，环境不同可能挂。

## 终端渲染 / 展示层不变量

- 区标题用 `◆`；**三段段标题一律 `—` 前缀、禁用 `◆`**（`panel_m0_check.terminal_regions`
  遇 `◆` 即重置区块会打散三段）。段名维度统一「来源域·形态」：榜内飙升/榜内异动/榜外异动
  ——**不用 A/B 段字母**（代码 `board_segment` 形参名保留）。
- `COLS_HOT` 的「评分」与「层」是**两列**（榜内飙升填复合分、榜外两段填 T1/T2，另一列显
  `—`）；守卫：`test_hot_cols_split_score_and_tier_into_separate_columns` +
  `test_hot_row_score_and_tier_split_matches_terminal`（守列含义跨端一致）。
  每个出现裸 `T1`/`T2` 的段标题必须带层级词表（`T1=量先动·价未动 / T2=启动首日`）；
  词表与排序链分两处写（`=` vs 带空格的排序键），守卫认带空格的 `T2 启动首日`。
- **只有 `v1 池选` 有序**：新票优先 → 类别优先级 → 榜单排名升序 → 资金流降序 → 形态加分
  （`scanner/view/assemble.py::build_scan_view`）。终端标题 = 前四键，**改键必须同批改标题**。
- **v1 池选「评分」列已删**：改显「类别·先验」列（单源 `view.model.category_prior_pct`），勿恢复分数列。
  ⚠ 跨端同源：终端 `COLS_POOL` / 飞书 `_fmt_row` / 面板 `cols.ts` 的 `POOL_CELLS` 三处
  必须同步（守卫 `test_panel_web_cols.py` 比对逐项同序）。
  「新票」= 本轮新进今日推荐池（跨轮票集差集 `new_symbols`），**不是** `recommendations.time`
  （那是最后一次提分时刻）。
- `hot_watch` 独立区与主线完全解耦：样本面同为创业板 300/301（`is_hot_universe`；
  区标题「沪深」只是市场名，勿误读为沪深两市）；口径「当日 momentum+热度跃升」
  （主线是 next_day hit）。不写 recommendations、不进飞书主卡片、连击只落
  `hot_watch_hits`；`RTS_HOT_WATCH=0` 整体关闭。
- kline_drift（自动）：每日对 daily_kline 锚定窗口做价格 SHA256 指纹比对（雪球前复权价
  会被除权事件静默重算 → 回测跨期不可复现），漂移即告警 + 写 logs/finalize.log。
- **主力异动主区**（2026-12-25 事件驱动重定）：终端 `◆ 主力异动` 只在有今日触发或昨日待处置信号时输出（无触发不渲染空段）；f62 取数域=近 `MF_ACTIVE_LOOKBACK_DAYS`（3）个完整交易日主板成交额前 `MF_ACTIVE_TOP_N`（500）并集（约620只）∪ 当日榜单注册码 ∪ 创业板全集，阈值单源 `config_main_force.py` 暂不改；触发票按需带 `mbl_launch_pool.symbol_profile` 画像标签；`mainboard_launch_watch` 退出终端/主循环，旧启动池/硬过滤/归档仅研究测试保留（`mainboard_launch_hit` 停写、旧存档只读）。
  触发=f62 相邻快照增量≥3000万 ∧ 占流通≥0.10% ∧ 占额≥1.0% ∧ 累计>0 ∧ 超大单/主力≥0.5 ∧ 涨幅≥3% ∧ 剔近涨停 ∧ 位置<80% ∧ 连续2档 ∧ 前2日超大单>0；先积累 30~50 完整事件再调阈值，不按单日盈亏加门；不进飞书、不自动结论。
- **终端「一键复制」（按 c）**：本轮「v1 池选 + 沪深飙升三段」两区**完整原文**进剪贴板
  （`scanner/terminal_copy.py`；从 tee 面板文本按 `◆` 区标题切块，只去 ANSI；改区标题须同批改关键词）。

## Key facts

- **雪球行情两接口字段不同，勿互换**：`batch/quote.json` 无 `volume_ratio`/`limit_up`/
  `limit_down`（有 `last_close`）；`quote.json?extend=detail`（单票）才有。涨跌停价由
  `last_close` 推算，仅前 N 名补拉 detail 拿量比。
- **雪球握手只能走 `GET /hq`**，判据是拿到 `xq_a_token`（`_has_auth_cookie`）而非 HTTP 200。
  WAF 反爬会回 HTTP 567 或 **200 的 EdgeOne 人机验证页**（`_is_bot_challenge`），只写 `acw_tc`；
  `/S/` 路径任何 UA 都**永远不发 token**（换入口是死路）。实测判据是 **TLS 指纹**（UA/请求头/
  cookie 伪装全无效）⇒ 握手先走 `curl_cffi(impersonate=chrome)`，再退 UA 轮试；全败后指数退避。
  排查先看 `session.cookies.get_dict()` 有无 `xq_a_token`——别往「cookie 过期」方向查。
- **东财 push2 家族有 IP 级限频**：连续手动调试可能「ulist 也不通」（直连+代理同灭
  >10 分钟），等待冷却即恢复，勿误判代码故障。资金流接口已从 clist 全市场分页迁到
  `ulist.np/get` 显式 secid 批量（500 码/批）；取数域 = 创业板全集枚举 ∪ 注册码。
  **首批 0 行** = 整体不可用（快速失败+60s 退避）；**其余批 0 行** = 该码段无上市票（正常）；
  落库一律写本次取到的全部行。资金流快照 `volume` 单位是**手**，`_absorb` 已 ×100 归一到股
  （本仓其余 volume 是股；A 段/榜内异动段走雪球股口径本就正确，勿顺手改）。
- **实时行情覆盖**：量纲字段（price/volume/amount/turnover/市值）挡 `<= 0`（0=停牌/脏值），
  **有符号字段**（`percent`）只挡 `None`——一律 `val>0` 会让翻绿票的陈旧正涨幅永久留下。
- **标签回填三防呆**（`offboard_watch.backfill_next_day` / `onboard_anomaly.backfill_next_day_pct`
  同款，缺一即错标签永久冻结）：① `nxt < today`（K 线池末根可能是当日盘中 bar；盘中值
  会被冻结成假标签，主链路覆盖式重算能自愈、这条链路不能）；② `d` 与 `nxt` 之间不得夹
  已登记交易日（`_next_bar_is_next_session`，上限 12 自然日——只差 ≤4 天的判据会让
  国庆/春节整批丢标签）；③ 信号日必须 `< today`。历史错标签用
  `scripts/offboard_nextday.py --repair-next-day` 修（零联网、默认 dry-run、验不了的原样跳过）。
- **配对 bootstrap 天数不足 3 天时故意不出区间**（`MIN_PAIRED_DAYS`）：n=1 的 CI 退化成
  宽度 0 的 `[d,d]`，看着极显著实则是样本量为一。
- **`offboard_launch_log` 语义**：`(date,symbol)` 主键、**信号值首写冻结**（「当初以什么
  身份被推出」的存档，不是展示值；`percent` 冻结语义不受实时覆盖修复影响，刻意不动）。
  终端「最后打印的那几行」真源是 m022 表 `offboard_print_snapshot`（launch_log 是整日累加、
  view_snapshot 被 RTS_LOCAL_PANEL 门控，都不能当终端真源）。
- **`scripts/offboard_nextday.py` 刻意不给结论**：B 段无常设样本外裁决通道
  （旧验证门已归档 `legacy/`，它本就看不见 B 段）；阈值归属 `config_hot_watch.py` docstring。
  统计脚本一旦给「建议」就成了第二结论源（守卫 `test_report_contains_no_verdict_wording`）。
- **B 段 N 日主力累计净流入门**：`OFFBOARD_FLOW_WINDOW=10` / `OFFBOARD_FLOW_MIN_SUM=0.0`，
  实现 `offboard_flow.py` + `offboard_watch._flow_gate_reason`；序列来自 `market_extra_cache`，零新增请求。
  三条硬约束（缺一即前视/误杀）：**①只取已收盘日**（`date < 今日`，当天行会被后续快照覆盖）；
  **②历史不足 N 天 fail-open 放行**（不可判定≠净流出）；**③阈值取零**（高阈值=分母效应）。
  ⚠ 别加龙虎榜/公告门：逐日不稳定，且公告结论**段特异**（v1 主线为负、两门合并失效）。
  证据数字与推导见 HISTORY / `config_hot_watch.py` docstring；回退 `OFFBOARD_FLOW_WINDOW=0`。
- **ai_digest 素材口径**：值取自 launch_log 冻结快照（「信号时涨幅」= 被推出时的涨幅）；
  段内顺序用 `offboard_watch.sort_key`；`next_day_pct` 刻意不进素材（防绩效读数变成判断）。
  历史基准率（`source.load_baseline_stats`）是素材一部分，标签文本自带「本项目实测、
  非市场先验」与 n；`BASELINE_BUCKETS` 的 cuts 与 scale 必须同单位。analyze 模式是
  用户决策的「无第二结论源」纪律的**有意例外**（输出不落库/不进计算/不进飞书）。
- **v1 池选排序口径（2026-11-04，样本外实测后定稿）**：`新票→类别先验→榜位→主力净占比`；
  **分数不进排序、不进表**（类内 IC −0.020 vs 先验 +0.027，n=70 天 walkforward）。
  ⚠ 全池 top-3 口径会把**类别构成效应**误读成「分数有效」（score 看着 +3.10pp）。证据：`legacy/scripts/rerank_backtest.py`。
- **「先强资弱」标记（2026-11-04）**：类别档位=A 且主力净占比<0 ⇒ 排序位置与资金证据矛盾，
  行尾标出（判定单源 `view.model.prior_flow_conflict`；终端/飞书/面板三出口同待遇）。
- **AI 排序已下线**：CLI 入口勿恢复；`ai_digest/rerank.py` 只作 Phase 2 证据载体（数据见 HISTORY）。
- **research 模式（ai_digest 默认）= 模型自己查真实市场数据再判断**：工具箱 `ai_digest/research.py`
  共 12 个（K线/实时报价/资金流/概念/板块热力图/市场概览/飙升榜/系统历史/公告/龙虎榜/多日资金流趋势/分时），
  循环 `agent.py::run_research`（≤8 轮/≤20 次调用）；幻觉巡检基准 = 全部工具输出全文。
  四个踩坑：①**必须流式**（非流式被 CDN 掐断）；②**SSE 显式 UTF-8 解码**；③**工具输出给人读单位**
  （元→万/亿、量→万股），否则模型换算会被巡检判编造；④字段/列名**必须实测**（猜错 ⇒ 工具静默失效）。
  东财 fflow `klt=101` 是日频不是分时；公告 `columns` 是字符串列表。细节见 `research.py` docstring / HISTORY。
- **ai_digest 的幻觉巡检基准必须 == 模型实际收到的提示词**（2026-11-11）：两处各自拼一份
  就会漂移，实测放过 `ff_pct`/`price`/`first_time` 等模型从未见到的数字。单源 = `agent.build_research_prompt`。

- **ai_digest 工具并行执行的前提**（2026-11-11）：`sqlite3` 连接**不能跨线程**
  ⇒ 子线程走 `ResearchContext.conn_for_thread()` 各开只读连接；`:memory:` 反查不到路径则退回串行。

- **幻觉巡检不豁免模型自己的算术**：容差放到能认下求和时，真编造数字误放率过半 ⇒ 宁可偶尔误报，闸门不焊死（数字见 HISTORY）。

- **push_gate「削减 88%」口径已作废**，勿引用；真实削减量未知，需用真实卡片总体重测。
- **pool_pick 退池后三处不能跟着删**（存量行仍在 DB）：`view/assemble.py` 的 `main_recs` 排除条件、
  `_stg_map`/`CAT_LABEL` 标签映射、注册表条目。
- **榜外段「反复进前十」粉名/🔥 标识已删**，守卫为反向（`test_offboard_subtitle_has_no_repeat_marker`）；`top_hits`/`gate_hits` 列保留作研究原料。
- **B/C 段量比是「去偏值」**（`volume_bias.py`）；**A 段仍是上报原值** ⇒ 别混用。落库 `vol_ratio`=决策值、`vol_ratio_raw`=上报原值、`vol_bias_k`=当轮 k。
- **`offboard_rejections` 复盘只用 `first_*` 列**：其余列是最新一轮覆盖、与 `launch_log` 冻结列**不同锚** ⇒ 跨表 join 会拼出两个时刻。聚合按 `reason_code`，别按 `reason`。

### 横截面异动观察层（`scanner/crosssection.py`，m027）
并列观察层，与飙升榜解耦（榜空轮照记），只写 `crosssection_signal`、**不进 B 段冻结表/回测口径**。`RTS_CROSSSECTION=0` 一键关，`python -m scanner.crosssection --health` 离线核对；60s/轮·预热 6 轮·`≡` 段·限频注意等细节见 COMMANDS.md。⚠ 画像「主力资金」单源=东财 f62（`market_extra_cache`），**勿用**雪球 screener 的 `main_net_inflows`（非 f62 口径，42% 符号相反）。
- 🔴 **`crosssection_signal` 一表两义，分析必须走视图**（m029）：`percent`/`speed_*`/`vol_ratio`/`main_net` 是**盘中快照**（入场那一刻的事实），`next_day_pct` 是**隔夜标签**（T+2 才回填的绩效）。混用会得出**相反结论**——2026-11-30 实测：按 `next_day_pct` 判「涨起来不能下手」，而盘中口径是「入场后 61.6% 继续涨、中位 +0.25pp」。**实时分析只用 `v_cs_intraday`（物理上无标签列，取即报错）；回测/IC 只用 `v_cs_labeled`（仅已回填行）**。守卫 `test_crosssection_intraday_view_hides_next_day_label`。
- 🔴 **persist 方向取决于口径，两侧不得互推**（`persist`=当日累计出现轮数）：对**次日 hit**，越大越差（15.9%→1.2%，滞涨票）⇒ 逐轮组排序 **升序**、`>25` 剔除；对**日内「买入→收盘」**，越大越好（剩余 +0.40%→+1.64%，回落 40%→33%，已非脉冲）⇒ 今日优选按 **降序**。改任一侧先确认是哪套口径（守卫 `test_crosssection_pick.py::TestOrdering`）。
- ⚠ **≡ 段展示层有 5 道闸**（资金/涨幅/噪音-逆势/噪音-全负/噪音-过热），全**只挡展示位**，不改信号/落库/排序键；缺值一律 fail-open。**剔除数必须留在首行**（`剔 资金闸n/涨幅闸n/噪音闸n`），不许静默少票。
- 🔴 **「池内排序无效」只对次日标签成立**：次日口径 24 特征 IC 全 |IC|≤0.10、符号翻转，排序打不过随机 ⇒ 逐轮组不排名；但**日内口径排序有效**（在榜轮数降序 +1.64% vs 随机 +0.48%）⇒ 今日优选按它排。**两套口径阈值不得互引**（日内要低涨幅，次日要高涨幅）。
- 今日优选（`CS_PICK_*`）是**每轮实时重算**、不冻结、只出稳档（在榜≥30轮 ∧ 涨幅<8% ∧ 主力净额≥-1000万 ∧ 非天天异动）、**不足不硬凑**（回退档均值 -0.22%）；早盘 0 只是正当结果。⚠ 在榜门槛曾按池级收益 30→60，**展示口径打平而供给差很多**（≥30 候选池/轮中位 1 只、零只轮次 33%；≥60 中位 0 只、零只 60%）⇒ 用户决策改回 30。
- 🔴 **跨日活跃度 `act_days_10`**（m030，近10交易日在 p95+ 出现的天数，**不含当日**）：**只能当画像标签，准入闸默认关闭**（`CS_PICK_ACT_MAX=99`）。⚠ act 天数在横截面层退化成「常态高波动」标签（p95 是相对排名，高波动股几乎必然天天在前 5% ⇒ 76% 的票 act≥7），且与「在榜久」互斥、实测展示口径无稳定增益（+1.35% vs +1.47%＝噪声）⇒ 2026-12-08 已关闸。别自己发明第四个跨日口径（实测「Δ活跃」越正越差）。
- 🔴 **今日优选的候选来源 = 当轮 p95+ ∪ 粘性窗口**（`CS_PICK_STICKY_ROUNDS=3`）：p95 每轮重算、无粘性 ⇒ 票涨速回落即掉榜消失（2026-12-08：君亭酒店 +3.5%/在榜67轮 等完全合格的票因掉榜而「0 只」）。⇒ 掉榜后宽限 3 轮仍可入选，画像标「掉榜N轮」（快照非当前值）。实测去重口径 +2.15% vs 随机 -0.29%，逐日 13/14 天正。⚠ `_build_pick_candidates` 自取 `_lock` ⇒ **调用处不得在锁内调**（不可重入⇒死锁）。
- 🔴 **日级方差压倒票级方差**：同日候选数几乎不变（960~1178/天），当日命中率却从 **0.3% 到 75.7%**（IC=0.491）⇒ 「今天该不该出手」的信息量远大于「挑哪只」。别把跨日差异误读成选股能力。
## Architecture

```
unified_scanner.py          # CLI entry point, main loop, DB init（盘后钩子见 scanner/after_hours.py）
scanner/
  orchestrator.py           # scan_with_raw(): candidate pool → classify → score → ScanResult
  data_source.py            # adapter pattern: XueqiuAdapter / ThsAdapter / FallbackAdapter
  api.py                    # Xueqiu HTTP (session, kline, biaosheng, market caps)
  ths_api.py                # THS official finance API (K-line fallback)
  database.py               # SQLite CRUD: recommendations, appearances, daily_kline
  config.py                 # ALL thresholds, weights re-exports, env flags (single source)
  config_core.py / config_scoring.py / config_categories.py / config_risk.py / config_tactics.py /
  config_sources.py / config_historical.py / config_crosssection.py / config_mainboard_launch.py /
  config_main_force.py  # 各域真源，由 config.py re-export
  config_push.py            # 飞书过滤门阈值（A/B 档边界、兜底、节流）
  config_hot_watch.py       # 飙升三段阈值（含改动依据 docstring）
  categories.py             # CATEGORY_REGISTRY: single truth for label/color/priority/suggest
  models.py                 # KlineBar, StockInfo, Candidate, ScanResult, RecommendationRow
  analysis.py               # K-line pattern scoring
  enhancer.py               # Live enrichment: fund flow, market cap, turnover, RPS, heat
  validator.py              # Post-score validation (overbought, risk flags)
  ranking.py                # Composite ranking + tier (档0-3) + nextday mark
  display.py                # Terminal rendering (ANSI colors)
  terminal_copy.py / panel_md.py  # 终端「一键复制」（按 c）· 面板逐轮存档（股票池.md 整份覆盖）
  web_launcher.py / console_ui/   # 网页版启动台：8901 控制面（启停扫描器）+ 静态页；面板仍归扫描器 8899
  feishu.py                 # Feishu webhook push
  push_gate.py              # 飞书推送过滤门（纯展示层，终端不套用）
  hot_watch.py              # 沪深飙升独立区（与主线口径解耦）
  offboard_watch.py         # 榜外异动段（launch_log 写侧、实时覆盖、标签回填）
  offboard_flow.py          # B 段 N 日主力累计净流入（历史资金流序列，零新增请求）
  crosssection.py           # 创业板全集横截面观察层（≡ 段；并列层，见上节）
  crosssection_view.py      # ≡ 段纯渲染/排序投影（画像/分节/列/两道展示闸，三出口共用）
  crosssection_store.py     # ≡ 段落库/次日标签/离线读（不持进程内状态）
  crosssection_daily.py     # ≡ 段日级组：「今日优选池」（每轮现算·准入不排名·不落库）
  mainboard_launch_watch.py # 旧主板启动区（已退出终端/主循环；画像/阶段/研究测试保留）
  main_force_watch.py       # 主力异动主区（◆ 条件渲染；f62 增量触发 + 次日 10:00 处置 → m036~m039）
  mbl_rules.py              # 主板启动点纯规则（启动画像/阶段/形态/旧洗盘判据/主板域；池与观察共用单源）
  mbl_launch_pool.py        # 主板启动画像池候选（本地K线严格 T-1；盘中零网络；None=数据未就绪）
  mbl_wash_pool.py          # 旧洗盘池候选（已停用于生产；研究脚本/旧测试保留）
  mbl_universe.py           # 涨停池候选源（已退出生产路径；仅 backfill 非 --all 与离线研究）
  announcement_cache.py     # 公告缓存单源（m025）：读侧无前视 + 水位；替掉按票冻结的 12MB JSON
  announcement_prefetch.py  # 候选票公告预取（m025 写侧·主循环旁路）：daemon 线程 + 按票/整批节流
  onboard_anomaly.py        # 榜内异动段（标签回填同款三防呆）
  volume_bias.py            # 开盘量比失真系数 k(m) 的实测与去偏（B/C 段共用，零新增网络）
  view/assemble.py          # build_scan_view：v1 池选排序键 + 终端行组装
  render.py                 # 终端/飞书共用渲染（COLS_HOT、三段段标题）
  historical_watch.py       # v1 回捞（hist_rows，终端隐藏、飞书保留）
  backtest.py               # Historical backtest + outcome backfill
  nextday_attribution.py    # Next-day return attribution（prevday_perf 等复盘脚本仍用）
  core_themes.py            # Core theme dip-buying
  comeback.py               # Comeback (回马枪) strategy
  concept.py                # Concept/theme board (East Money F10)
  sector.py                 # Sector clustering
  weights.py                # Scoring weight tables
  holidays.py               # Chinese trading calendar
  trading_session.py        # Trading hours detection
  indicators.py             # RSI, KDJ, MACD, BOLL...
  minute_bar.py             # Intraday minute bar merging
  intraday_fetch.py         # Parallel minute data fetching
  kline_fetch.py            # Parallel K-line fetching
  features.py               # Feature engineering
  market_extra.py           # ZT pool + fund flow (East Money push2delay→ulist 批量)
  data_health.py            # Data quality checks
  net.py                    # HTTP utilities, East Money tokens
  utils.py                  # to_float, clear_screen, EXTERNAL_FAILURES...
  log_utils.py              # Result logging
  candidates.py             # Candidate pool management
  candidate_pool.py         # Pool selection logic
  rank_trend.py             # Rank trend tracking
  ranking_snapshot.py       # Ranking snapshot persistence
  patterns.py               # Candlestick patterns
  fundamentals.py           # Fundamentals filtering (pywencai)
  danger.py / limit_rules.py / nextday_rule.py / signals.py / label_registry.py  # 风控与标签真源
  matcher.py / pool.py / intraday_tactics.py / trend_beauty.py  # 选股与盘中战术
  display_gates.py / panel_reporter.py / panel_serialize.py / local_view_cache.py  # 展示层门与面板序列化
  tasks_server.py / local_panel_server.py  # 动作面（RTS_TASKS）与面板反代；单源见各自 docstring
  single_instance.py        # 单实例锁（TOCTOU/PID 重用已防）
  ai_digest/                # B 段 AI 分析（手动触发；material/guard/source）
    rerank.py               # Phase 2 证据的可复现载体（无 CLI 入口）
    panel.py                # 股票池.md 面板原文 → 结构化两区行（research 默认输入）
    archive.py              # 报告按日归档（纯文本、不回灌；--no-archive 关）
    cs_source.py            # 横截面→AI 素材：单轮快照/跨轮持续组/终端持续组∩顶部（crosssection/cs-persist/cs-terminal）
    cli_input.py            # --symbols/--clipboard 输入解析（__main__ 拆出）
    report.py               # 报告输出/归档编排（__main__ 拆出）
    sources.py              # --source 候选源解析 + research 输入准备（__main__ 拆出）
  pipeline/                 # 主扫描通路阶段纯函数（改前必读包 docstring）
    pool.py / features.py / buckets.py / scoring.py / tactics.py
  db/
    migrations.py           # 版本化 schema 迁移清单 + schema_migrations 账本
scripts/                    # Analysis/verification scripts (not production)
tests/                      # pytest suite
legacy/                     # 已下线离线验证/概率子系统快照（见 legacy/README.md）
```
