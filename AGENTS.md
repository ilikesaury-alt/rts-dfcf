# AGENTS.md

## 项目定位

A-share（创业板为主）扫描器：雪球 + THS/东财兜底，SQLite 存储。终端按区并列成表、互不排名、不给结论；系统不产出短名单、综合判断或自动交易。当前展示区：`v1 池选`、`沪深飙升` 三段（榜内飙升 / 榜内异动 / 榜外异动）、`≡` 横截面观察层、事件驱动的 `◆ 主力异动`（主板 T-1 启动画像内，有事件给触发行、无事件给最接近通过的具体票与未通过原因，最多 3 只）。只有 `v1 池选` 有序（新票→类别先验→榜位→主力净占比），其余区不排名。

## 核心判断

- **效率优先**：次日异动是分钟级生意；新增分析手段先过延迟闸（单票 ≤ 2 分钟），慢手段只进离线旁路，不得进主循环/终端/飞书。
- **目标口径**：系统可度量的类别先验唯一口径 = 次日≥7% hit，唯一手抄源 `config_scoring.CATEGORY_HIT_RATE`，下游派生不复制；类别与阈值改动必须列出受影响类别集合。用户真实交易口径 =「盘中买→当日收盘」，但不要把「类别·先验」列换成日内收益（该口径下现役类别普遍负期望）；不建验证框架，只做每日对账。引用收益必须区分「每轮」与「最后一轮」。
- **无第二结论源**：终端/面板/飞书/统计脚本都不得给建议、短名单、综合判断或方向；只呈现事实、区间与样本量。`ai_digest --mode analyze` 是唯一有意例外（手动触发、不落库、不进计算、不进飞书）。
- **单源与迁移**：类别元数据单源 `scanner/categories.py::CATEGORY_REGISTRY`；阈值/权重单源 `scanner/config*.py`（`scanner/config.py` re-export）；schema 迁移只在 `scanner/db/migrations.py::MIGRATIONS` 末尾追加，不改名、不删除，失败回滚且不写账本。push_gate 复用上游阈值，不新造风险阈值。
- **数据正确性**：时间逻辑一律 `BEIJING_TZ`（生产代码 `ruff DTZ` 守）；外部取数 fail-open 只捕 `scanner.utils.EXTERNAL_FAILURES`，禁裸 `except Exception`（存量带理由的宽捕获不动，新增不得扩）；`recommendations` 存冻结分，不回溯改写；公告/标签/回测不得使用信号日之后的数据。
- **当前方向（2026-12-28）**：主力异动是终端主区（不进飞书），只准主板且 T-1 启动画像 matched 的票进入触发与展示，展示上限 3 只，事件驱动、无事件不硬凑；阈值先积累 30~50 笔完整事件再调，不按单日盈亏加门。横截面是并列观察层，不写 B 段冻结表；实时分析与回测分别只用 `v_cs_intraday` / `v_cs_labeled`，`persist` 对次日 hit 反向、对日内买入→收盘正向，两套阈值不得互引；今日优选每轮实时算、不冻结、不足不硬凑；日级方差远大于票级，别把跨日差异当作选股能力。
- **AI 分析**：`scanner.ai_digest` 手动触发，不进主循环；默认 research 模式由模型调用真实工具；幻觉巡检基准必须等于模型实际收到的提示词；归档只写 `logs/ai_digest/`，不回灌下一次提示词。
- **验证与安全**：改代码按 `ruff check` → `mypy scanner/` → `pytest tests/`；改类别先验/阈值另跑 `tests/test_category_priors.py`，改 `scanner/pipeline/` 另跑 `tests/test_pipeline.py`，改 `scanner/db/` 另跑迁移测试。测试禁空断言，mock 回调须显式断言。`.env` 与 `scanner.db` 不提交；WAL 库备份必须用 SQLite Online Backup API 并校验行数，不能直接 `cp`。完整命令见 `COMMANDS.md`。

## AGENTS.md 维护纪律（别往这儿堆细节）

- **默认不改本文件**；**只有三类东西配进本文件**：①改错会静默算错的单源/口径硬约束 ②验证入口 ③一行踩坑提醒。
- 原理、证据数字、沿革史写进模块 docstring、测试或 `docs/HISTORY-agents-full-2026-11.md`；模块清单不在此维护。
- 写之前自问：删掉这条会不会有人踩坑？不会 ⇒ 不写；能由测试或 Lint 守住的规则先转走。
- 本文件总行数 ≤ 120，单条 bullet ≤ 8 行（`tests/test_agents_doc.py` 守）。

## 模块入口

`unified_scanner.py` 主循环；`scanner/` 业务模块（职责见各模块 docstring）；`scanner/pipeline/` 扫描纯函数；`scanner/view/` 展示组装与渲染；`scanner/db/` schema 与迁移；`scanner/ai_digest/` AI 分析；`scripts/` 离线研究与核对；`tests/` 守卫与集成测试；`legacy/` 已下线归档。
