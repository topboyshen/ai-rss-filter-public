# 优化后的发布复核

以下步骤在发布候选和合成环境验证。涉及身份变更的切换、维护执行和数据恢复均单独安排。

## 数据库与调度

周维护的宿主脚本会送入现有容器执行。更新镜像不会自动更新宿主上的文件。安装前后比对宿主脚本与已验证版本的 SHA-256，并确认定时任务指向该文件。维护脚本的 `--host` 和 `--db` 均会在条件满足时执行实际重写，不能当作只读探针使用。

仅允许既有常规库文件。先检查主库业务表与版本，再单独报告完整性检查和压缩结果。重写前，数据库分区和 SQLite 临时分区都须满足以下可用字节数。

```text
2 × max(文件长度, page_count × page_size) + 2 GiB
```

空间不足时保留非零退出码与 `vacuum=skipped`。核查工作负载、临时目录和存储告警。不得删除 SQLite 旁文件、发布证据、凭据或回滚镜像。按部署环境既有的数据保留策略处理。RSS 内容可能可以重抓，历史首见时间、当时的模型返回、人工反馈、冻结修订和投递回执不能依赖重抓重建。应用镜像回滚与数据恢复应分别验证。

## 续作与策略切换

先用合成库演练正向切换与回退。切换时保留旧策略处理能力，等原有工作完成后，在写入方已静止的窗口对目标版本执行检查。目录参数须指向已有物理目录。此检查只读，不能阻止后续写入。

```bash
python -I -B scripts/check_continuation_cutover.py --directory /ABS/PRIVATE/natural_score_continuations --spool-directory /ABS/PRIVATE/webhook_spool --target-limit 8192
```

- 回退检查须使用回退版本的实际容量。例如目标仍为 4096 时，将参数改成 4096。达到上限即拒绝切换，避免新任务无处写入。
- 所有活跃项、隔离项、待核对的冻结写入及无法解析的记录都需要先处理。检查失败时保留原件和旧版本。不可手工删队列、重置轮次或把旧策略结果写到新策略名下。
- 确认已部署版本的计费、预算、缓存复用、通知和导出契约仍适用。比较完整配置指纹，应用、模板、公开阅读服务与依赖检查使用同一提交。此仓库的样例配置和私有部署可以具有不同的策略版本。
- 监控 `rss_overflow_unadmitted`、`manual_review`、隔离条数、到期及错误数。完整采集和评分完成分开统计。同一身份多次刷新不能叠加为漏稿量。
- 变更详情见[自然评分续作](natural-score-continuations.md)和[持久交接](durable-webhook-handoff.md)。

## 统计口径

- 明确无关的判决保留原始分数，在展示、入选、复用和通知前核验。缺少金额等细节不能单独触发无关判决。信息不足与保守中性分列。
- 未匹配主题保留在覆盖率总数中，排除出 72 小时复现的分子与分母。历史具名记录使用兼容规则，新旧口径不能直接拼接。按结果日计算有效样本数和近似区间，假设同日完全相关、不同日独立。区间不能证明因果关系或未来回报。
- 保留历史费用估算，并单列用量完整且有确认价格的调用。两个单价均为 0 时，须显式配置 `free: true` 才认定为免费。历史记录不倒推价格。调用派发时单独执行 UTC 日预算检查和预留，费用卡仅用于观测。
- 每百条独立入选记录的调用量使用同一滚动窗口内的物理调用数乘以 100，再除以独立入选数。每个策略与链接取窗口内最后修订，排除相似副本，再按策略和冻结身份去重。该比例包含未入选稿件及重试消耗，不能用来估算某篇新闻的单独成本。空分母不出比率。
- 2027 年交易日历保留暂定标记。对照[上交所休市安排](https://www.sse.com.cn/disclosure/dealinstruc/closed/)复核后再撤销标记，同时检查宿主和镜像内文件，重测跨年 T+1、3、5、20。
- 人工质量评估沿用[双人盲标及仲裁流程](score-gold-set.md)，同一策略至少 200 个独立样本。保留时间留出集，按策略分别发布结果。禁止把合成测试通过率用作模型准确率。

## 复测与回退

在隔离、干净的候选副本中执行仓库固定版本的 Ruff、函数长度门禁、Shell 语法、Compose 示例配置及完整测试。优先运行以下回归。

```bash
python -I -B -m pytest tests/test_db_maintenance_runner.py tests/test_continuation_cutover.py tests/test_natural_score_continuation_store.py tests/test_rss_continuation_overflow.py
python -I -B -m pytest tests/test_relevance_compatibility.py tests/test_score_explanation_pipeline.py tests/test_review_guards.py tests/test_backtest_event_batch.py
python -I -B -m pytest tests/test_webhook_durable_delivery.py tests/test_webhook_score_batch_deferral.py tests/test_public_events_concurrency.py
```

对公开阅读服务按[独立阅读服务说明](../ops/public_events/README.md)使用合成库和空套接字目录验证。慢周报期间日报、雷达和健康检查均应可用。首页摘要的分阶段耗时日志只记录阶段、计数和耗时。保留 5 秒读取预算，失败时检查上次成功快照的时效。

实际发布还需验证目标镜像、独立迁移证据、原生容量对照和回退窗口。出现重复投递、旧记录不可读、候选结果漂移或未确认写入时停止切换。恢复已验证的应用、配套配置和模板，保留所有账本、待处理原件及日志，复核旧版本能读取当前容量后再恢复消费。
