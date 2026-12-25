# 部署、迁移与恢复

本文说明生产发布的安全边界。具体 systemd、cron、备份、恢复演练和告警资产见
[`ops/README.md`](../ops/README.md)。
日常发布与镜像回退的完整命令统一维护在[日常操作入口](../ops/DAILY-OPS.md)。

## 1. 生产前提

生产拓扑需要 Docker Compose、持久化 `data/`、Redis、RSSHub、Nginx 网关以及根目录
`.env`。至少配置：

- `AI_FILTER_API_KEY`：过滤、刷新和管理接口；
- 一个或多个 LLM Key：按 `config.yaml` 的模型路由使用；
- `MINIFLUX_WEBHOOK_SECRET`：启用 Webhook 时必需；
- 精确的 CORS 来源与公共基础 URL。

三个服务凭据必须相互独立：

```bash
set -eu
install -d -m 0700 ./secrets
for secret in dashboard_session_secret ai_filter_integration_token quant_market_context_token; do
  test ! -e "./secrets/$secret"
done
(umask 077; openssl rand -hex 32 > ./secrets/dashboard_session_secret)
(umask 077; openssl rand -hex 32 > ./secrets/ai_filter_integration_token)
(umask 077; openssl rand -hex 32 > ./secrets/quant_market_context_token)
chmod 0400 ./secrets/dashboard_session_secret \
  ./secrets/ai_filter_integration_token \
  ./secrets/quant_market_context_token
```

不要把 `.env`、`secrets/`、数据库、日志或备份提交到 Git。Compose 只把各角色实际需要的
凭据名从 `.env` 显式投影到容器，不再通过共享 `env_file` 注入行为参数。API、LLM、Webhook
与 Telegram 必须使用相互独立、最小权限且可单独轮换的凭据。环境变量值可被拥有 Docker
inspect 权限的主体读取；三个服务间凭据继续使用 Docker secret 文件，不得回退到 `.env`。
域名、限额、开关、调度和网络地址等行为参数只能随 `config.yaml` 或版本化 Compose manifest
发布；修改它们必须分配新版本并重新构建。

## 2. 不可变镜像发布

发布脚本拒绝 `latest`、`main` 等浮动引用，并记录镜像 digest、Compose manifest、
`config.yaml` 哈希、源码身份和健康服务集合。应用配置在构建时写入镜像；生产 Compose
不再从宿主机覆盖挂载 `config.yaml`，因此镜像与实际配置属于同一个不可变发布单元。
`config.yaml` 通过 `include` 合并的 `config/rules/` 规则表同样写入镜像，由源码身份与
镜像 digest 固定；配置哈希 label 只覆盖入口 `config.yaml` 本身。

首次发布前创建独立的 Python 3.11 测试环境：

```bash
python3.11 -m venv .venv-release-gate
.venv-release-gate/bin/python -m pip install -r requirements.txt
```

随后按[日常操作入口](../ops/DAILY-OPS.md)选择已通过 CI 的提交，依次执行
`run-release-gate.sh` → `release.sh build` → `deploy` → `verify`。

每次使用新的不可变标签。部署会在发布锁内重建服务并执行健康检查；只有 registry 中
存在不同且完整的 previous/current 状态时，失败才有可用的自动回滚目标。首次发布或没有
distinct previous 时不能假定脚本可以自动恢复。

健康检查要求每个服务**恰好一个**容器：`docker compose ps -q` 返回多个容器时（例如同一服务
残留了第二个容器），部署会立即失败并进入原有的回滚路径，而不是等到健康超时；这与宿主巡检
「服务必须唯一匹配」的口径一致。

`run-release-gate.sh` 先在隔离的 clean-HEAD worktree 中固定执行 shell 语法检查、完整 pytest
和 80% 覆盖率门槛。成功后才会在 `/run/ai-filter-release-gate/attestations` 原子写入权限
`0600`、最长有效 6 小时且绑定 HEAD、runner、Python 与测试日志的本机收据。新一轮测试开始
会先撤销同 HEAD 的旧收据；失败或中断不会留下 PASS。收据是防漏跑的本地发布控制，不是抵抗
root 的密码学签名。

`build` 先检查 history、build contract、current/previous state 和覆盖审计记录；标签一旦登记，
即使本地镜像已被 prune 也永远不能用同名重建。随后它要求 clean HEAD、默认的已提交
`docker-compose.yml` 和有效测试收据，任何一项不满足都会在调用 Docker 前拒绝。构建上下文
是权限 `0700` 的指定 commit 私有快照；dirty override 只保留给 deploy/recovery，不能授权
build。Docker 不读取构建期间仍可变化的工作目录。

镜像产生后，脚本核对 image digest、五个 OCI label（version、Git revision、源码身份、Compose
manifest 哈希、配置哈希），并在禁网只读容器中重新计算 `/app/config.yaml` 的 SHA-256。全部
通过后才写入权限 `0600` 的本地 build contract；`deploy` 默认在任何字段缺失或漂移时拒绝
继续，带 build contract 的 rollback 也会复核镜像内契约。紧急绕过必须同时设置明确的操作人
和原因并写入审计日志。契约和 label 只记录 ref/哈希/源码身份，绝不能写入凭据值。
`verify` 仍不替代运行验收；容器健康、release state、只读接口和 `ops` 检查须单独通过。

执行回滚前先只读确认 release registry。脚本只接受 `current`/`previous` 中保存了完整
manifest 与健康集合的目标，不支持任意历史标签。查询和回退命令见
[日常操作入口](../ops/DAILY-OPS.md)。

回滚使用历史发布时归档的拓扑和健康集合，而不是拿旧镜像套用今天的 Compose 文件。若迁移
前的旧 manifest 仍把宿主机 `./config.yaml` 挂到 `/app/config.yaml`，必须在任何
`git checkout`、`git pull`、配置编辑或构建之前完成一次性封存：

```bash
CURRENT_REF="$(cat data/releases/current.ref)"
./scripts/release.sh seal-current "$CURRENT_REF"
# 只读核对 current.state 的 manifest 已不再包含 ./config.yaml bind 后，
# 才能 checkout/pull/edit，然后按 build -> deploy 顺序发布新版本。
```

`seal-current` 把此刻仍属于旧发布的配置复制到权限受控的 release registry，生成绝对绑定该
快照的新 manifest，并原子更新 current bundle/mirrors（ref、digest 和健康集合不变）。以后
修改宿主机配置不会改变该回滚目标。`deploy` 仍会在发现未封存旧 manifest 时先做保底封存并
在任何新版本 preflight/容器变更之前持久化 current state；但它只能捕获 deploy 当时已经可见
的配置，不能证明这是 checkout/pull 之前的旧发布配置，不能代替上述显式步骤。

### 热重载的边界

`POST /config/reload` 只重载处理该请求的进程，不会通知其它角色。生产镜像里的
`config.yaml` 随镜像构建写入，容器不挂载它，环境变量也在创建时固定，因此生产运行中这条
命令读到的总是与原启动相同的字节：响应里的 `changed` 为 `false`，没有任何新配置生效，
配置变更必须走新的不可变发布。

拆分布署（`AI_FILTER_ROLE=web`）下 worker 没有重载入口，响应会如实带上
`scope: api-process` 和 `worker_reloaded: false`。若候选配置改变了评分契约，接口直接返回
409（`reason: split_deployment`）而不是假装成功——API 单独切换契约会让之后接收的投递带
新策略，而 worker 仍按旧契约 claim，永远无法认领。本地单进程（`role=all`，例如在
worktree 里直接改 `config.yaml`）是该接口唯一切实可用的场景。

## 3. 应用回滚不等于数据回滚

镜像回滚只处理应用与 Compose manifest，不恢复 SQLite。若某次变更包含数据库迁移，
发布前必须有经过 `quick_check`、SHA-256 校验并完成隔离恢复演练的备份。

当前主机执行 [NO_BACKUP 策略](../ops/README.md#jd-policy-no_backup-2026-09-10)。
本文专项迁移、重放和数据库恢复的备份前提仍有效，但不授权创建备份、恢复演练或恢复备份调度；
涉及这些操作时，沿用该策略中的单独授权边界。

SQLite 使用 WAL 和单 Writer 协调。API、Worker、行情采集、备份、恢复与迁移必须遵守
项目锁和维护哨兵，不能仅停止一个容器就假定没有写入者。

## 4. 事件个股映射重放

事件个股映射按 canonical event group 原子重放，并把输入版本、映射契约和输出指纹写入
`event_mapping_replay_ledger`。日常事件增强只治理最近窗口；事件版本、基础证据或旧镜像输出
发生变化时，`event_mapping_replay_dirty_roots` 会让授权范围内对应事件组绕过时间窗口重新核验。
常规调度只处理新 writer/来源契约；旧-only dirty 组保留，不自动占用前向预算。仅显式历史维护
模式（`include_legacy=True`）持久、幂等地将旧 `asset-map:` current 输出的 canonical root 加入队列，
包括历史孤儿映射；该模式不是 recent cron 的默认行为。

事件重放契约与回测使用的宽泛 `get_mapping_version()` 已分离。事件契约由代码中显式的
`EVENT_MAPPING_CONTRACT_VERSION`、`EVENT_MAPPING_SEMANTIC_FINGERPRINT` 与证券主数据有效解析
视图共同组成。当前显式契约相对 d359 使用的运行时 AST/hash 契约是一个新的、不可变的 ledger
generation；旧 generation 不会删除或重写。需要迁移历史输出的 store/schema、canonical group
归约或持久投影变化，必须在同一提交递增版本与指纹，发布前完成生产副本差异审计和受控全历史
重放。页面、监控和纯事件图变化不递增。此流程不是任何新代码发布的自动历史重算授权。

### 已批准的仅前向修复边界

来源证据与标题身份修复采用“仅修复今后写入，旧结果保留并明确标识”，不复制生产库、不重放或
改写历史 payload。该策略不递增 store-generation、不触发旧映射的 migration seed；另外用显式
`publisher-title-v2` 来源契约和 `title-only-v2` writer 身份区分新旧写入：

- 新原标题证据使用 `article_snapshot:publisher-title-v2:<SHA-256>`，快照只保存该原标题，摘录为空。
- 绑定新映射的来源使用 `mapping:publisher-title-v2:<mapping_id>:<base_evidence_id>`；不借用旧摘录。
- 回测映射身份为 `asset-map:title-only-v2:<rules_hash>`；事件增强身份在既有 store-generation 后
  增加 `writer-title-only-v2:rules-<rules_hash>:master-<master_hash>`，不冒充旧 writer 契约。
- 常规增强只选新来源契约的证据；旧-only dirty roots 不占用新证据预算。新旧混合事件组不按新
  规则重新计算旧证据，不退休旧 writer 输出；旧载荷与 ledger 保留。
- 前向 writer 的规则关联也只读原标题：生成的事件主题/tag、摘要与理由不驱动新概念关联；
  方向继续作为已有元信息保留，不作为公司/主题识别依据。显式历史模式保留旧规则输入行为。
- 新自然观测可正常追加不可变 mapping revision，并切换 `is_current` 指针。此正常交接不等于
  用新规则回填旧观测，更不会覆盖旧 revision 的 payload。
- 读取端明确区分当前契约、历史契约和 `legacy_unknown`。旧摘录、旧“原文直接点名”理由仅是
  未按新来源契约核验的存档，不能因为页面运行在新版本而成为新证据。

`include_legacy=False` 是常规映射入口的默认值；显式全历史维护入口才可使用 `include_legacy=True`，
并继续遵守独立授权、审计和维护锁。该历史模式使用无新 writer 标记的身份，不将旧输入贴成新
来源。前向批次成功不代表全历史迁移完成；历史未核验范围保留未知。此轮不运行历史模式。

证券主数据哈希只包含 active equity 集合中 resolver 实际读取的 `security_id/name/ticker`；active
或 equity 成员资格通过集合是否入选体现。aliases、industry、concepts、currency、version 和
`updated_at` 等不影响解析结果的元数据不会触发全历史重放。同名证券不再按刷新时间抢占，始终
按稳定 `security_id` 决胜。

需要全历史迁移的显式 store/schema 契约首次发布必须按新 generation 治理（上述仅前向 writer
例外不属于此类）：在生产副本确认新旧输出差异，并在正式维护窗口完成
受控全历史重放和验收。后续只有实际映射语义、有效证券解析视图或显式版本/指纹变化才应产生
下一代新契约。

映射结果影响事件相似边时，会在同一事务写入独立的
`event_similarity_replay_dirty_roots`；事件图只有在该 root 的公开相似边没有待处理写入后才确认并
删除标记。独立队列避免新的证据/事件版本失效信号覆盖尚未完成的图回收。首次升级会把现有
`event-graph-v1` 边的两个 canonical 端点加入该队列，以治理时间窗外的历史边。

证券主数据代次属于映射契约，但日常调度不会用今天新增或更名的证券无限追溯全部历史。
全历史重放只用于经过审计的规则迁移或专项治理，并须先在生产 SQLite 副本演练。隔离副本或
已经持有全部维护锁的 current-release one-shot 可显式使用：

```bash
python scripts/run_event_enrichment.py \
  --mapping-all-history --limit 2000 --max-pairs 10000
```

该模式会在映射前后各执行一次事件图。任务可续跑。每次运行都会输出权威的
`mapping_migration` 计数与顶层 `migration_complete`；只要旧 current、pending evidence、dirty roots
或 exhausted roots 任一未归零，命令就以非零状态退出，不能把批次成功误报为迁移完成。
`--limit` 是每批证据预算，不是历史总量；生产规模副本应使用上述有界批次反复执行，
避免一个超长事务或外部维护超时掩盖已经提交的断点。`event_mapping_replay_dirty_roots=0` 只说明
升级 seed/变更队列已清空，不能证明尚未入账本的历史 `no_match` 证据也已扫描。不能把一次返回
`0` 等同于历史已经收敛。验收至少要求：

- `mappings.deferred_groups`、`failed_evidence`、`unreplayable_groups`、
  `exhausted_groups` 均为 `0`；
- 顶层 `migration_complete=true`，且 `mapping_migration.old_current_mappings`、
  `pending_evidence`、`dirty_groups`、`exhausted_groups` 均为 `0`；
- 再运行一次时 `mappings.processed_evidence=0`，事件图也没有 deferred merge/similarity；
- `PRAGMA quick_check` 为 `ok`、外键违规为 `0`，并创建包含 replay ledger 与 dirty roots 的
  新备份并完成隔离恢复演练。

`/event-radar-card`、登录后的事件雷达和 `/events/*` 只展示事件内容，不暴露内部回放队列或账本。
`/events/*` 的条目查询仍是独立的公开 Feed 窗口；条目数据库读取失败时三种格式都返回可重试的
`503`，不会伪装成合法空 Feed。

不要从宿主机裸跑上述命令。生产应用必须继续遵守本节前述维护哨兵、锁顺序、不可变发布
镜像和备份边界；历史 revision 只能退役 current 指针，不能删除或重写。

`merge_contract` 是不可逆事件合并的数据库 epoch fence。迁移后的 SQLite 若回滚到不认识该
契约的 previous 镜像，旧事件图 writer 在遇到可合并候选时会按设计失败关闭；映射 lane 等
非合并写入仍可继续。这是预期的安全降级，不得为消除 cron 告警而删除 trigger、清空契约或
手工改写事件状态。需要恢复事件图写入时应切回当前镜像；若业务必须长期运行 previous 镜像，
必须恢复与其匹配的迁移前数据库备份，并按完整数据回滚流程执行，不能只回滚容器镜像。

## 5. 数据库恢复

真实恢复 `cache.db` 时：

1. 保持所有应用、计划任务和 SQLite reader/writer 停止；
2. 验证备份哈希、SQLite `quick_check` 和必要表；
3. 将当前 `cache.db`、`cache.db-wal`、`cache.db-shm` 作为一组移动到权限受控、可恢复的
   隔离位置，不要裸删 sidecar；
4. 放入经过验证的备份，并核对 owner、mode、普通文件及非符号链接属性；
5. 在同一维护窗口运行下述 epoch 旋转命令。它同时隔离恢复库中可自动发送的 Telegram 新闻通知；
6. 创建新的恢复后备份；
7. 完成 Quant reconciliation 后，再启动服务并执行健康和只读接口验收。

epoch 旋转命令见 [Quant 集成契约](quant-integration.md#恢复与-epoch)。不要静默推进旧
Quant 游标，也不要把清空 retained Outbox 当作普通恢复步骤。

记录命令回显的 `telegram_notices_held`。原备份中状态为 `pending` 或 `throttled`
的消息可能已在备份之后发送。恢复命令将这些行转为 `delivery_unknown`，保留消息正文、
目的地、尝试次数及原重试时间。按原备份中的 `article_key` 和目的地逐条对照隔离旧库的
回执或接收端记录。确认送达后可登记对应的消息编号。只有确认未送达且仍需发送时才将
该项恢复为 `pending`。证据不足时保留 `delivery_unknown`。服务启动后可正常发送新入队的消息。

### 5.1 Restore Drill Log

本表只记录**经单独授权的真实恢复演练**。它不改变
[NO_BACKUP 策略](../ops/README.md#jd-policy-no_backup-2026-09-10)，也不授权创建备份、
恢复生产库或启用演练调度。没有授权的条目不能写成 PASS。

历史证据：

| 检查时间（CST） | 类型 | 归档 / 数据库 | SHA256 | 数据库大小 | 结果 | RTO | 说明 |
|---|---|---|---|---|---:|---|---|
| 2026-08-13 11:21:06 | 隔离恢复演练 | `system_backup_2026-08-13T111935.tar.gz` | `ea392bbffd8e23d76fb827f78c1649dac0e0c3fadece737663c3dd6b192d4607` | 362,565,632 B | `ok` | 未记录 | 归档已清理；只保留 attestation，不能据此声称当前可恢复 |
| 2026-09-06 04:30:02 | 隔离恢复演练 | `system_backup_2026-09-06T033001.tar.gz` | `59b908d588f47f8df3c1699262b5e69016be48c1a7f28990dc63b1b38e405b4e` | 772,075,520 B | `ok` | 未记录 | 归档已清理；attestation 只证明当时校验通过 |
| 2026-09-10 04:00:02 | 备份校验（非恢复演练） | `system_backup_2026-09-10T033001.tar.gz` | `28065b789e11a8b94642b7f3df8a5db9b12033a862115ad0dd81efb2bd71d740` | 311,447,510 B（归档） | `canonical_database=true` | 不适用 | 归档仍在；未执行恢复，不能算 RTO |
| 2026-11-24 18:49:38–18:53:33 | 隔离数据库恢复演练（仅 `cache.db`） | `system_backup_2026-09-10T033001.tar.gz` → `2026-09-10/ai-rss-filter/sqlite/data/cache.db` | archive `28065b789e11a8b94642b7f3df8a5db9b12033a862115ad0dd81efb2bd71d740`; DB `4b4f5d88368ecef8740590c98a3c5c46e1504b42fbf11ceea6f03eedd31ba053` | 1,103,622,144 B | `quick_check=ok`; FK 违规 `0`; 23/23 表存在 | **235.306 s（3m55s）** | 隔离 `/tmp`；未启动 API/Redis；未创建新备份；归档与生产库未修改；仅数据库层演练 |

当前状态：

- 2026-09-10 起执行 NO_BACKUP；之后的自动备份与周日恢复演练均已停用。
- 2026-11-24 在保留的 2026-09-10 归档上执行了一次获授权的隔离数据库恢复演练：
  归档 SHA256 校验通过，恢复 canonical `cache.db` 1,103,622,144 B，`quick_check=ok`、
  外键违规 `0`、23/23 关键表存在；数据库层 RTO **235.306 s**。
- 该次演练只覆盖数据库解包与校验，**没有**启动 Redis 或只读 API，也没有执行 Outbox
  epoch 检查，因此不能据此宣称完整灾难恢复能力。
- `checked_at`/文件 mtime 不是恢复耗时；RTO 必须有明确的 restore start/end 记录。
- 历史归档多数已清理；本次使用的 2026-09-10 归档未被修改。未来完整演练仍需单独授权。

未来经授权的条目至少记录：

```text
date:
authorization:
release/ref:
archive path:
archive SHA256:
database size:
restore start:
restore end:
RTO:
quick_check:
foreign_key_check:
required tables / row-count checks:
Redis snapshot or AOF scope:
integration outbox epoch rotation:
read-only API checks:
application/Compose rollback boundary:
result:
operator:
notes:
```

一次完整的授权演练至少应覆盖：在隔离目录解包、校验归档 SHA256、`PRAGMA quick_check` 为 `ok`、
外键违规为 `0`、关键表存在且行数非零、只读 API 能打开隔离库、必要的 outbox epoch 检查，
以及明确记录开始/结束时间。仅校验归档、仅启动镜像或仅看到容器 healthy 都不算恢复演练。

## 6. 主机资产与备份边界

`ops/install.sh --apply` 会以 root 权限修改 systemd/cron/主机资产。先审阅差异并运行
`ops/verify.sh --source-only`，确认维护窗口后再应用；随后由 `ops/verify.sh` 检查内容、
属主、权限和 cron 漂移。

本地备份只证明存在本机恢复点，不等于异地灾备。未配置加密异地上传、完整恢复演练和
实际 RPO/RTO 验证前，不应对外宣称灾难恢复能力。

## 7. 容量取舍

- SQLite 仍是单 Writer 数据库；持续写竞争出现时应评估 PostgreSQL。
- Redis 使用 AOF `everysec`，只承载会话、限流和短期共享缓存。
- 公开阅读端轮询 [`/api/v1/home`](home-api.md)。接口读取 Worker 发布的 JSON 快照，
  请求期间不查询 SQLite。旧版 HTML 卡片仍可通过 `/glance-sse` 兼容接口读取。
- Web 缓存缺失的 RSS/LLM 慢路径有并发上限，避免挤占 Dashboard 与缓存读取。
- Event Radar 使用 keyset pagination；事件修订可能在不同页面请求间改变排序。

## 相关入口

- 发布脚本：[`scripts/release.sh`](../scripts/release.sh)
- Outbox epoch：[`scripts/rotate_integration_outbox_epoch.py`](../scripts/rotate_integration_outbox_epoch.py)
- 主机运维：[`ops/README.md`](../ops/README.md)

## 新闻通知、巡检心跳与容器权限

启用 Telegram 后，正式入选且达到通知阈值的新闻会在新闻写入事务中登记到
`telegram_article_outbox`。同一链接和评分契约共享一项。提交后立即认领发送，
Worker 的续评定时器也会扫描待办。可以按状态查询数量。

```sql
SELECT state, COUNT(*) FROM telegram_article_outbox GROUP BY state;
```

| 状态 | 处理方式 |
|---|---|
| pending | 等待发送。配置缺失时保留。已绑定其他聊天的待办等待原目的地配置恢复。 |
| throttled | Telegram 返回 429。同一聊天的新闻通知等待 retry_after 到期，其他聊天可继续发送。 |
| confirmed | 已收到 Telegram 返回的有效消息编号。 |
| delivery_unknown | 发送期间进程退出、超时或回执无法校验。先检查接收端。自动重发可能造成重复提醒，因此系统保留此状态供人工核对。 |
| rejected | Telegram 拒绝请求。检查凭据、收件人权限及消息格式。 |

如需监测巡检进程失联，在独立心跳服务上创建检测项。按实际 cron 周期及允许延迟设置失联告警。
将专用 HTTPS 地址写入主机 0600 的 `ops-monitor.env` 中的 `OPS_WATCHDOG_HEARTBEAT_URL`。
正式巡检写完状态文件后，向该地址发送一个空 POST。业务状态为 failing 时也发心跳。
`--dry-run` 不发送。验收时在独立服务核对自然心跳、漏报超时告警及心跳恢复。

Compose 每个服务的 json-file 日志最多保留 3 份，每份 10 MB。
`docker-compose.hardened.yml` 可为 API 和 Worker 启用 UID/GID 65532、
只读根文件系统、空 capability 集及独立 `/tmp`。先在隔离的部署副本使用相同的
目录、属主、权限和 Secret 挂载。对两个角色分别运行以下检查。

```sh
for role in ai-filter-api ai-filter-worker
do
  docker compose -f docker-compose.yml -f docker-compose.hardened.yml \
    run -T --rm --no-deps --entrypoint python "$role" - < ops/check_hardened_runtime.py || exit 1
done
```

检查程序仅在数据卷和 `/tmp` 新建临时文件，验证 SQLite WAL 写入、文件锁、Secret 可读性
及根文件系统权限。它还检查旧队列目录的所有者、现有锁和任务文件的访问权限，以及回执目录和
文件的私有权限。继续在副本启动业务进程并检查健康状态、现存队列和新闻入库。
旧数据卷需要逐项核对所有者。保留 `data/releases` 的 root 所有权及只读遮罩。
