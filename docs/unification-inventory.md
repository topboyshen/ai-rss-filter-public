# 公开版功能核对清单

公开版从经过审查的源码快照开始，和历史仓库没有共同的 Git 祖先。
本清单按功能核对旧主线、未合并实验和部署候选。文件名变化不能单独证明功能缺失。
源码整合、发布验证和线上切换分别记录。
[历史实验索引](archive/legacy-experiments/README.md)只保留固定提交 `1740aeb0d8465c514bd3e1c8976ad39e508be8fb` 的说明；原目录中的评分影子队列、回放告警和一财探针脱敏文本已于 2026-12-19 退役并从主线移除。

## 旧主线与实验

| 功能 | 公开版对应位置和取舍 |
| --- | --- |
| 一财快讯空结果 | `deploy/rsshub-compat/patch.mjs` 在空列表进入缓存前抛错。`tests/test_unification_yicai.py` 用编译后的处理器和模拟缓存，连续检查空结果、恢复和缓存命中。原版处理器作为负对照。真实 HTTP 中间件及并发缓存仍需独立验证。 |
| 未来价格与报告分页 | 价格修订和当前指针在 `db/database.py`，回测读取在 `db/backtest_queries.py`。`tests/test_event_report_paging.py` 共用日报和周报用例，检查排序、跨页遗漏和非法页码。 |
| 评分提示、首次拒收与投递 | `core/prompts.py` 负责解析提示。`services/first_rejection_retention.py` 保留首次拒收证据。`tests/test_webhook_receipt_fresh_read.py` 回归回执读取。旧的单次 CI 诊断和上传实验不随应用发布。 |
| 标题提及与历史更正 | `services/news_mentions.py` 处理标题提及。更正工具在 `ops/correct_event_mapping.py`。公开测试使用合成清单，实际更正审批留在受控环境。 |
| 评分影子实验 | 离线评分 V3 引擎已于 2026-12-19 退役；最后可运行版本为提交 `1740aeb0d8465c514bd3e1c8976ad39e508be8fb`（当时 24 项引擎测试通过）。现行评分主链、策略指纹和结果表不受影响。 |
| 事件回放观测实验 | `services/event_replay_observability.py` 提供只读快照，分别统计映射与相似关系的积压量、最早等待时间及账本覆盖情况。读取失败时标记不可用。历史实验的页面和告警未整体移入。 |
| 已移除的工具 | 旧分类器样例、未注册的反馈路由、一次性 PostgreSQL 迁移脚本，以及 RSSHub 旧镜像复现、兼容 HTTP 和 Miniflux 身份迁移的离线诊断脚本（`repro_rsshub_36kr.py`、`check_rsshub_compat_http.py`、`check_miniflux_rsshub_identity.py`）均已从公开主线移除；诊断脚本最后版本为提交 `1740aeb0d8465c514bd3e1c8976ad39e508be8fb`。现行兼容性由 `deploy/rsshub-compat/`、`tests/test_rsshub_compat_build.py`、`tests/test_unification_yicai.py` 与 `tests/test_webhook_shared_section_links.py` 等验证。人工反馈逻辑见 `core/user_feedback.py`。 |

## 宿主机与首次启动

- 收盘检查遇到主机重启后消失的 systemd 完成时间时，先确认服务处于正常停止状态，再按原规则核对预期交易日、基准行情和采集收据。证据完整时给出警告。服务异常、收据过期、回放冒充自然采集或缺少基准行情时仍然报错。见 `tests/test_ops_monitor.py`。
- 宿主机与应用共用[交易日历](trading-calendar.md)。安装前校验日历格式，安装后核对文件内容、属主和权限。`tests/test_host_ops_assets.py` 从检出目录外启动已安装的检查程序，并覆盖文件漂移和软链接替换。
- 首次启动时，浏览器认证配置齐全且数据库已初始化，即使还没有入选文章，`/health` 和不带 API 密钥的 `/feed/rss?min_score=8&hours=48` 也应返回 200。后者应包含空 RSS 频道。见 `tests/test_integration.py`。

## 部署候选带入的检查

- 冷启动时区分来源完整但为空、结果不完整和已有部分内容。区分明确零价与价格未知。用例见 `tests/test_cold_start_incomplete_and_unknown_cost.py`。
- 缓存过期后按账本复用已提交的评分，保留过滤结论。遇到无法核对的冻结写入，保留原件。参见 `tests/test_ledger_verdict_reuse.py` 和[续作说明](natural-score-continuations.md)。
- `services/scoring_quality_report.py` 按[评分质量评估框架](scoring-quality-eval-framework.md)分开呈现校准、人工一致性和收益。未标注样本不能提供人工一致性数值。
- [事件只读服务](../ops/public_events/README.md)和[维护与回退检查](optimization-verification.md)需要独立核对宿主脚本、目录和可用空间。更新应用镜像不会更新宿主脚本。

## 旧仓库停用前的独立性核对

1. 在没有旧仓库访问权限的干净检出中，核对公开远端、分支上游、构建输入和发布提交。检查依赖包、容器镜像及回退版本的独立读取权限。
2. 对照 `ops/cron/ai-filter.crontab` 与实际安装的调度。核对刷新、事件补全、数据库维护的脚本路径、运行身份和发布登记。保留宿主运行目录，防止新旧调度同时执行。
3. 在受控存储中保留历史分支、标签和仍需留存的评审、发布附件及验证记录。分别验证 Git 历史、运行数据和回退镜像可恢复。遵守[公开分发边界](public-distribution.md)，不把历史数据或部署凭据带入公开提交。
