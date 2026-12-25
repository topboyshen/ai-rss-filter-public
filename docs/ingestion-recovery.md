# 采集完整性、溢出暂存与 SQLite 调用账目恢复

本文说明自然刷新/续评在 SQLite 写竞争和暂存容量满时的持久化边界。所有新增目录都是既有私有数据目录下的同级目录，不向 `natural_score_continuations` 严格盘点目录混放文件。

## 1. 溢出暂存（`overflow_staging`）

- 目录：与续评日志同级的私有目录，权限 `0700`，单条文件 `0600`、单链接、原子替换并同步目录。
- 触发：头部续评或超限尾部因续评日志容量满、锁忙、存储不可用而无法接管时，先保存最小必要输入（标题、链接、摘要、提示词上下文、来源 URL 与已用轮次/重试时间），再丢弃抓取结果。超限尾部不会再次请求来源。
- 上限：`MAX_RECORDS = 1024` 条，`MAX_BYTES = 32 MiB`；单条记录上限 `256 KiB`；有效期限 `TTL_SECONDS = 86400`；墓碑保留 `7 * TTL_SECONDS`。
- 处理：续评日志释放容量后，续评批次在排空前/后按有界数量把到期记录幂等转入严格日志（`state=commit_pending` 或 `pending`）；只有严格日志确认成功后才删除暂存记录。中途崩溃后的重试只会重复读取，不会重复调用模型。
- 冻结结果：模型返回后、数据库提交前的不可变结果会先落到暂存记录（`frozen_result`）；提交成功后删除。若写库失败或进程重启，暂存记录转成 `commit_pending` 后只补写结果/账目，不再调用模型。
- 过期或策略变化时，未评分输入移除载荷并留下 `expired` 或 `contract_changed` 墓碑，七天后可清理。已冻结结果转为 `manual_review`，保留原输入、结果和停止原因。即使切回原策略或超过七天，后台续评和再次到达的同一策略、同一链接都不会自动重评或补写。
- 如果严格日志已有相同输入的待评记录，转移时会在锁内补入冻结结果并保留较大的已用轮次。只有相同输入和相同冻结结果可视作重复提交。遇到冲突保留原件并标为 `manual_review`，锁忙计入 `unadmitted`，下批重试。
- 库存可从 `services/natural_score_continuations.overview` 的 `staging` 查看。`scripts/check_continuation_cutover.py` 和 `scripts/independent_drain_inventory.py` 均对活跃、待核对和隔离记录阻断切换。若 `manual_review` 或 `quarantined` 非零，保留私有目录，在停写后按原策略、链接核对缓存与账本，避免批量删除或向新策略重放。

## 2. 物理调用账目恢复（`llm_call_accounting`）

- 目录：数据库同级私有目录，单条文件 `0600`、原子写入并同步目录；`MAX_PENDING = 2048`、`MAX_BYTES = 16 MiB`。
- 一次物理 SDK 调用在派发前先写入 `call_uid` 标记（仅元数据、预留额度与阶段名，不含提示词、响应、凭据）。模型返回或传输失败后，先把用量/成功标志/失败类型写入标记，再以 `call_uid` 在 `llm_call_logs` 唯一记录同一事务的日志、日预算结算和 `api_stats` 增量。
- 幂等：`llm_call_logs.call_uid` 唯一索引使提交回执丢失后的补写只读回已有行，不重复扣款、退款或增加计数。合法的格式重试、备用后端与多阶段调用各自使用独立 `call_uid`，同一 `request_id` 不冒充同一物理调用。
- 恢复：`services/llm_call_accounting.recover_with_database`（续评批次开始时自动调用）重放 `result_pending` 标记；进程已死亡的 `dispatched` 标记标记为 `unknown` 并保留，不猜测用量、不重新请求模型。超过 `DISPATCH_STALE_SECONDS = 3600` 仍未完成的派发同样只保留告警标记；未知标记不会被自动删除，需要运维核查。
- 预算：日预算预留先提交后派发；仅能确认未发出（写标记失败、评分轮次持久化失败）时才取消预留。本地 SQLite 忙在 `2s` 总时限内退避重试，超时转为独立的 `LocalBusyDeferred`；实际额度耗尽仍按原 `DailyBudgetBlocked` 规则处理。模型请求本身失败时保留预留与未知用量。

## 3. 写者协调

- `services/refresh.py::refresh_execution_lock` 与 `scripts/cron_event_enrichment.sh` 共用同一 `.refresh-execution.lock`（容器内 `/app/data/.refresh-execution.lock` 与宿主数据目录中的对应文件必须是同一个 inode）。
- `services/score_continuation_worker.run_once` 与 `run_continuations_batch` 在检查刷新状态/执行续评前非阻塞获取该锁；刷新自身持有该锁时同一线程可重入，不二次抢锁。锁忙时续评跳过并给出有界重试时间，刷新/增强/续评不会同时写 SQLite。
- `resolve_event_graph` 与 mapping 批次仍在事务内复核依赖，不在模型/网络调用期间持有 SQLite 写事务。

## 4. 只读对账

```bash
python scripts/reconcile_ingestion_round.py --refresh-id <32位十六进制refresh_id>
```

仅在只读连接与只读文件扫描下返回本轮来源计数、处理日志分类、暂存/续评/对账库存和缺结论计数；不输出链接、标题、原始源 URL 或凭据。

## 5. 迁移与回退

- 迁移是增量的：`llm_call_logs` 增加默认空字符串的 `call_uid` 列和部分唯一索引，旧写入路径保持兼容；`overflow_staging` 与 `llm_call_accounting` 为新增同级目录。
- 旧版本进程不会读取新目录、也不依赖新列；回退前可用上面的切换/排空清单确认没有活跃暂存或待补写调用，再保留目录作为证据。不要手工改写 `llm_call_logs`、`current/previous` 或删除未知标记；未知调用与保留期由运维在只读核查后按审批处理。
