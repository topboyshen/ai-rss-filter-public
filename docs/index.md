# AI-RSS-Filter 文档索引

[返回首页](../README.md) · [本地启动](../README.md#本地-api-开发) · [系统架构](architecture.md) · [日常运维](../ops/DAILY-OPS.md) · [历史归档](archive/README.md)

## 先按问题找入口

| 现象 | 先查什么 | 下一步 |
|---|---|---|
| 页面能打开，新闻没有更新 | [刷新结果和当前队列](readiness-rss-overflow.md) | [来源恢复](../ops/SOURCE-RECOVERY.md) · [快照发布](home-api.md) |
| 深交所公告缺失或时间不符 | [公告对账和阅读时间](disclosure-reconciliation.md) | [事件雷达口径](event-radar-semantics.md) |
| 文章待评分或队列已满 | [续评生命周期](natural-score-continuations.md) | [暂存、写锁与调用恢复](ingestion-recovery.md) |
| 原文、标题或评分对不上 | [标题绑定与存量恢复](title-binding-recovery.md) | [逐篇处理日志](news-processing-trace.md) · [数据边界](data-boundaries.md) |
| 分数、方向或入选结果有疑问 | [入选规则](selection-semantics.md) | [保守处理记录](neutral-records.md) · [模型质量](model-quality.md) |
| 模型重试或用量有疑问 | [调用预算](scoring-call-budget.md) | [物理调用与日志关联](news-processing-trace.md) |
| 阅读站只有首页可用 | [前端网关与接口](../deploy/frontend/README.md) | [独立事件服务](../ops/public_events/README.md) · [质量和事件路由](../routes/public_reading_routes.py) |
| 重启后提示收盘任务缺少完成时间 | [收盘收据与运行状态](../ops/DAILY-OPS.md) | [交易日历](trading-calendar.md) · [监控核验逻辑](../ops/ai_filter_ops_check.py) |
| 需要发布或回退 | [部署入口](../DEPLOYMENT.md) | [发布顺序](deployment.md) · [迁移与恢复](deployment-and-recovery.md) |

## 开发与验证

| 主题 | 文档 |
|---|---|
| 首次开发 | [仓库约定](../AGENTS.md) · [源码目录](../README.md#仓库结构) · [公开分发边界](public-distribution.md) |
| 阅读端 | [前端开发](../frontend/README.md) · [首页接口契约](../frontend/contracts/home.v1.md) · [首页事件变化](../ops/HOME-EVENT-CHANGES.md) |
| 测试 | [CI 验证范围](ci-validation.md) · [增量 lint 基线](lint-baseline.md) · [技术债记录](TECHNICAL_DEBT.md) |
| 测试数据 | [证书样例](../tests/fixtures/certifi/README.md) · [事件关系样例](../tests/fixtures/event_layer_possible_same/README.md) · [Webhook 容量基线](../tests/fixtures/webhook_capacity_baseline/README.md) |
| 工程维护 | [常用脚本](#常用脚本) · [功能去向](unification-inventory.md) · [运行镜像依赖](runtime-image-dependencies.md) · [RSSHub 兼容镜像](../deploy/rsshub-compat/README.md) · [手动发布](ci-validation.md#manual-rsshub-image-publication) |

## 常用脚本

在仓库根目录使用 Python 3.11。核查数据时显式传入目标文件或目录，避免混淆开发检出和运行目录。
命令中的 `$DB`、`$REFRESH_ID` 和 `$REGISTRY` 分别指向要核查的 SQLite 文件、刷新批次编号和发布记录目录。

| 要核查什么 | 命令或入口 | 结果 |
|---|---|---|
| 某轮刷新和模型调用 | [`python -I scripts/query_refresh_batch.py "$REFRESH_ID" --db "$DB"`](../scripts/query_refresh_batch.py) | 只读汇总批次及调用数量 |
| 文章身份是否需要补齐 | [`python -I scripts/audit_article_identity_backfill.py --db "$DB" --json`](../scripts/audit_article_identity_backfill.py) | 对照新旧规则，输出计数，保留原数据 |
| 收盘行情覆盖 | [`python -I scripts/replay_market_close_coverage.py --db "$DB"`](../scripts/replay_market_close_coverage.py) | 只读比较当日与历史待补行情 |
| 交易日历 | [`python -I scripts/check_trading_calendar.py`](../scripts/check_trading_calendar.py) | 核查仓库中的日历格式与日期覆盖 |
| 当前版本与发布记录 | [`python -I scripts/release_status.py --registry "$REGISTRY"`](../scripts/release_status.py) | 从已有文件读取版本和门禁证据 |
| Scrapling 采集 | [本地 HTML 回放](../scripts/replay_scrapling_feeds.py) · [单个来源探测](../scripts/probe_scrapling_feed.py) | 用 `--help` 核对配置和输出路径。回放使用独立状态文件，`--live` 会访问网络 |

本地测试见[测试入口](../README.md#测试)。

## 新闻、评分与研究

| 主题 | 文档 |
|---|---|
| 查漏读 | [模型前召回](pre-model-recall.md) · [黑名单只读重放](blacklist-reading-audit.md) · [首次拒绝证据](first-rejection-retention.md) |
| 主题规则 | [否认与无关表述](theme-denial-boundary.md) · [创新药临床阶段证据](drug-theme-anchors.md) |
| 评估 | [质量评估框架](scoring-quality-eval-framework.md) · [评分金标集](score-gold-set.md) · [人工试标与离线回放](evaluation-trial-protocol.md) |
| 事件 | [雷达口径](event-radar-semantics.md) · [工作台](event-workbench.md) · [可能同一事件设计稿](event-layer-possible-same.md) · [映射纠正](../ops/corrections/README.md) |
| 行情与后验 | [交易日历](trading-calendar.md) · [评分与收盘质量](p1-score-close-quality.md) · [周报历史索引](weekly-history-query-index.md) · [Quant 只读集成](quant-integration.md) |

## 运维与发布

在运行主机上，先核对镜像、配置、最近一次刷新和当前库存。发布命令集中维护在[日常操作入口](../ops/DAILY-OPS.md)。

| 主题 | 文档 |
|---|---|
| 主机与配置 | [主机运维](../ops/README.md) · [私有配置](private-release-config.md) · [运行时覆盖](runtime-overrides.md) · [启动索引](startup-indexes.md) |
| 发布验证 | [优化后复核](optimization-verification.md) · [只读接管预检](takeover-readonly-preflight.md) · [受控发布适配](controlled-production-release.md) |
| 准入与调度 | [应用准入屏障](admission-fence.md) · [HTTP 边界](admission-http.md) · [定时任务控制](controlled-schedule.md) · [有界续作](production-admission-continuation.md) |
| 启动与激活 | [冻结初始化](controlled-startup.md) · [启动流程](production-startup.md) · [首次关闭与激活](production-activation.md) |

## Webhook 与 Miniflux 专项资料

先查[持久交接协议](durable-webhook-handoff.md)和[容量保护](handoff-capacity-operations.md)。下表同时收录实现、隔离演练和设计提案。实际启用状态取决于目标环境。

| 主题 | 文档 |
|---|---|
| 发送与接收 | [发送端 Outbox](miniflux-outbox-boundary.md) · [发送端初始化](production-sender-bootstrap.md) · [接收端元数据](production-receiver-bootstrap.md) · [停新与冻结](production-receiver-stop-control.md) |
| 暂停和旧入口 | [旧版交接](legacy-sender-handover.md) · [旧记录权限](miniflux-legacy-access.md) · [统一暂停核查](miniflux-unified-pause-review.md) · [隔离验收](miniflux-pause-isolation.md) |
| 隔离原件 | [权限与审计](miniflux-held-access.md) · [精确执行](miniflux-held-execution.md) · [只读工具与隔离验证](../ops/miniflux/heldtool/README.md) · [排空兼容性提案](held-original-drain-policy-proposal.md) |
| 回执与排空 | [接收端原件](receiver-original-drain.md) · [发送和接收联合核对](sender-receiver-joint-native.md) · [长期归档设计](long-term-receipt-archive-governance.md) |
| 窗口与进程 | [维护窗口](legacy-window-supervisor.md) · [进程登记](legacy-process-watch.md) · [冻结与撤窗](legacy-freeze-owner.md) |
| 切换条件 | [持久交接切换](durable-handoff-cutover.md) · [受控切换核对](controlled-cutover-readiness.md) · [生产准备](production-handoff-readiness.md) · [入口适配与缺口](production-handoff-adapter.md) |
| 宿主与恢复 | [宿主适配](handoff-runtime-adapter.md) · [隔离入口](isolated-host-ingress.md) · [私有激活验证](full-private-activation-isolation.md) · [冻结切换隔离验证](frozen-cutover-completion.md) · [崩溃恢复诊断](cutover-crash-diagnostics.md) |
