# 事件层：硬归并 vs 可逆「可能为同一事件」（设计稿）

- **状态：** 第一期存储、第二期资格判定与有界影子扫描、第三期日报/周报/雷达详情接线已实现，合同见 §9–§11；主流折叠与 Glance 开关仍属可选项。保留以下 2026-12-06 设计背景；**不含**部署。
- **起草：** 2026-12-06 北京时间（Asia/Shanghai）；公开仓分支基于当时 `master` HEAD `4417f79`。
- **对齐 README：** 「满足严格合并条件的报道归并为稳定事件；未满足硬归并条件但达到相似门槛的关系可逆保留。」
- **触发背景（已证实，今晚只读验收）：** 今日日报 Phase-2「可能为同一事件」= 0 组；首屏两两最大 `SequenceMatcher.ratio` ≈ 0.37；OpenAI/Anthropic 不同措辞三连与「半壁江山」vs「5000万千瓦」按现有展示折叠守卫拒绝。周报嘉事堂更正对能过是因为准同文 + 对称「更正」标记，不能 retroactively 当作应放宽 0.90 的理由。

标签：文中 **已证实** = 现网/源码已存在；**推断** = 设计取舍；**未测量** = 实现后才能量化。

---

## 1. 问题与非目标

### 1.1 要解决什么

用户可读面上，**不同表述、同一新闻事实**的多张卡（典型：OpenAI 三连；海上风电「半壁江山」与「突破5000万千瓦…占全球比重超过一半」）今天既：

1. **进不了硬归并**——`normalize_event_identity_key` 不同，且硬归并还要求冻结快照全集相等 + 发布方合同（**已证实**，见 `services/event_enrichment._automatic_merge_decision`）；
2. **进不了展示 Phase-2**——守卫要求 ratio ≥ 0.90、数字 token 集相同等，今日例约 0.37（**已证实**，`services/display_title_fold.headlines_possibly_same`）；
3. **也常进不了现有 `event_similarities` 候选池**——池子主要来自「精确标题非归并对」或「共享证券映射」；无共同 A 股映射、标题又不等时，`_similarity_candidate` 直接返回 `None`（**已证实**）。

缺口在 **事件层可逆关系**：在不宣称身份已合并的前提下，把「可能为同一事件」落到可审计、可撤销的存储，并让日报/周报/雷达（及可选 Glance）按关系展示——而不是把展示层 0.90 当捷径。

### 1.2 明确非目标（本设计与后续实现均遵守）

| 禁止 | 原因 |
|---|---|
| 改写已存储的 `event_id`，或对本路径调用 `merge_events` / 写 `merge_state='merged'` | 硬归并不可逆（`merge_contract` fence）；README 要求未达硬条件只保留可逆关系 |
| 改评分主路径、`processor.py` / `scorer.py` 契约、模型、Telegram | 站立产品方向；本改是事件关系与读模型 |
| 放宽展示 Phase-2 的 `_PHASE2_RATIO_MIN=0.90` / Jaccard / 长度 / 数字集等守卫，以「收进」今日措辞例 | 今晚与验收已写明：那是产品另层，不是折叠 bug |
| 套用 2026-11-28 Briefing 的 `display_similar_collapse` / `collapse_similar_copies` | 任务硬约束；与本事件层方案正交 |
| 把公开 `master` 整树部署到 JD；把 JD 私有历史强推 GitHub | 三树分叉（**已证实**） |
| 今晚落地完整实现或自动部署 | 本 PR 只交设计 + 骨架 |

---

## 2. 现有三层（基线，勿混淆）

| 层 | 位置 | 何时成立 | 对 `event_id` | 可逆？ | 用户文案 |
|---|---|---|---|---|---|
| **硬归并** | `event_enrichment` → `merge_events` | 同 identity key + 冻结快照相等 +（跨独立发布方 36h **或** 同发布方回放 2h） | 源行 `merge_state=merged`，`merged_into=target`；行仍在 | **否**（合同 fence） | 雷达上视为同一稳定事件 |
| **可逆相似边（现有）** | `event_similarities`，`method=event-graph-v1` | 精确标题未硬归并对 ∪ 共享证券对，且综合分 ≥ 0.62 | **不改** | **是**（删边 / 调和删除） | 详情「相似事件」 |
| **展示 Phase-1** | `display_title_fold` 归一化全等 | 标点/全半角/大小写变体 | **不改**、不写库 | 物化期 | 「合并同标题重复展示」 |
| **展示 Phase-2** | `headlines_possibly_same` | 保守标题相似（0.90 等） | **不改**、不写库 | 物化期 | 「可能为同一事件（按标题相似归并，不是已确认的事件身份）」 |

本设计新增的是 **事件层「可能为同一事件」关系**（下称 possible-same）：持久、可逆、**不**走硬归并，**不**依赖放宽 Phase-2。

---

## 3. 硬归并 vs possible-same（合同）

### 3.1 硬归并（保持现状，本改不得放宽）

仅当 `_automatic_merge_decision` 返回非空时才可 `merge_events`。禁止：

- 仅凭标题模糊相似 / 模型「看起来像」；
- 快照交集非空但不全等；
- 发布方集合部分重叠；
- 短标题同发布方回放（现政策已拒绝）。

### 3.2 possible-same（新建；永不调用 `merge_events`）

**语义：** 「系统认为这些稳定事件**可能**描述同一事实，但**未**满足硬归并；身份仍各自独立。」

**准入（设计草案，实现时用测试钉死；默认失败关闭）：** 以下为 **推断** 门槛，须同时满足：

1. 两侧 `merge_state='active'`，且 `event_id` 不同。
2. `normalize_event_identity_key` **不同**（相同则交给现有精确标题硬归并/相似路径，避免双写）。
3. `occurred_at` 差在有界窗口内（初值建议 72h；**未测量**，上线前用金标校准）。
4. **主张锚点**命中：从标题/冻结摘录抽出的封闭集合中，共享足够信号，例如
   - 具名主体（OpenAI、Anthropic、具体公司名）；
   - 领域事件名词（海上风电）；
   - **登记过的**定量/定性等价（如「半壁江山」↔「占全球比重超过一半」/「全球比重超过一半」），**不是**裸 `SequenceMatcher`。
   锚点抽取以确定性规则为主；若引入模型，只能作为**附加**证据并写入 `method_version`，**不能**单独建边。
5. 否认/更正标记对称（复用展示层 denial 词表思想；一侧「更正/否认…」另一侧没有 → 拒绝）。
6. 数字 token 政策：**默认**集合相等才过；若走「登记等价主张」分支，允许一侧无数字、另一侧有已登记等价表述——此分支必须显式 reason code，禁止静默。
7. 不因 possible-same 改 priority / 评分 / 通知。

**OpenAI 三连（设计期望）：** 共享 OpenAI+Anthropic + 「后量子/密码」主张族 + 窗口内 → 连通分量上的 possible-same 边；**不是**硬归并。
**风电对（设计期望）：** 「海上风电」+ 全球占比主张等价登记 → 一条 possible-same；标点孪生仍只走 Phase-1。

### 3.3 存储与可逆

**推荐（v1）：** 新表 `event_possible_same_relations`（名称可在实现 PR 微调），要点：

- 无序对：`event_id_lo < event_id_hi`（与 `event_similarities` 同样约定）。
- `status` ∈ {`active`,`retracted`}；撤销 = 更新/插入 retracted，**禁止**改 `events`。
- `method_version`、`reason_codes`（JSON 文本）、`evidence_fingerprint`、`actor`、`created_at`、`retracted_at`。
- 同一 `(lo,hi,method_version)` 至多一条 `active`。
- **不**写 `merge_state` / `merged_into` / `event_merge_history`。

可选后续：把 `active` 边镜像到 `event_similarities(method='possible-same-v1')` 以便雷达详情复用加载——须另开实现 PR，且镜像删除与 retract 同步。v1 骨架不要求镜像。

**可逆操作：** `retract_possible_same(lo, hi, …)` 后，日报/周报下次物化、雷达详情重载均不再展示该关系；两行事件仍为 `active`，`event_id` 字节不变。

### 3.4 各面如何展示

| 面 | 行为（设计） |
|---|---|
| **日报 / 周报** | 在 Phase-1、Phase-2 **之后**，按 `active` possible-same 对剩余卡做展示归组。文案须与 Phase-2 区分，建议：`可能为同一事件（事件层关系，不是已确认的事件身份）`；列出对端标题；**保留**各 `event_id` 可追溯（模板 data 属性或折叠明细）。页眉可增加「事件层可能同一事件 N 组」，与「标题相似归并」分列。 |
| **雷达详情** | 独立区块或并入「相似」下的子节；链到对端 `event_id`；文案标明未确认身份。 |
| **雷达主流 / 卡片** | v1 **默认不**因 possible-same 折叠主流条目（避免藏证）；可显示角标「可能相关」。 |
| **Glance** | v1 **默认关闭**折叠/合并（避开 Briefing 展示补丁辖域）；最多只读角标，且默认 off。 |

展示折叠是读模型行为；关系真相在表里。

---

## 4. 与展示 Phase-2 的边界（防捷径）

- Phase-2 代码路径与常量 **保持**；`tests/test_display_title_fold.py` 中「今日例必须拒绝」用例继续为绿。
- possible-same **不得**调用 `headlines_possibly_same` 并把 False 改成建边理由。
- 若某对已能过 Phase-2，仍允许另存事件层边（持久化），但实现应去重用户文案，避免同一对两种「可能为同一事件」叠词——细节留给实现 PR。

---

## 5. 测试骨架合同（见 `tests/test_event_layer_possible_same_skeleton.py`）

第一期已把身份、评分隔离、存储查询可逆用例改成实测，并补充幂等与事务测试。仅第二期资格用例继续 `pytest.mark.skip`；报告接线仍属第三期。完整目标合同包括：

1. **身份不变：** 建立 / 撤销 possible-same 后，两侧 `events.event_id`、`merge_state`、`merged_into` 与操作前快照一致；且测试进程内未调用 `merge_events`（或 spy 断言零次）。
2. **评分主路径不变：** 导入/调用 possible-same API 不修改 `core.scorer` / `core.processor` 的指纹相关模块属性；无评分写入。
3. **可逆：** retract 后查询 API / 报告装配不再把该对标为 possible-same；再 active 可重建。
4. **不放宽 Phase-2：** 对 OpenAI 三连与风电「半壁江山」对，`headlines_possibly_same` 仍为 False。
5. **金标夹具：** `tests/fixtures/event_layer_possible_same/` 含 OpenAI 三连与风电对；实现后的资格函数应对夹具给出「应建边 / 应拒绝」的显式期望（今日产品期望：措辞不同但同事实 → 应建 possible-same，**不应**硬归并）。
6. **硬归并仍严：** 夹具对在缺快照相等+发布方合同时，`_automatic_merge_decision` 为 `None`。

---

## 6. 实现分期（PR #145 只做 0；第一期补丁见 §9）

| 期 | 内容 | 状态 |
|---|---|---|
| 0 | 本设计文档 + skip 骨架测试 + 夹具 | 已在 PR #145 合并 |
| 1 | 表/迁移 + `upsert`/`retract` API + 单测转正 | 本次实现 |
| 2 | 确定性锚点抽取 + 等价登记表 + 资格函数 | 本次实现（影子，不接线） |
| 3 | 日报/周报装配接线 + 文案；雷达详情只读展示 | 本次实现 |
| 4 | （可选）主流角标、Glance 开关、相似边镜像 | 未实现 |

每期单独 PR；每期禁止部署到 JD，除非用户另批。

---

## 7. 移植到 JD 候选（从 `8e49a9d`，今晚不构建/不部署）

三树事实（**已证实**）：公开 `4417f79` ≠ JD 现网 `8e49a9d`；折叠相关文件字节一致，但整树分叉。

移植步骤（日后执行，**今晚不做**）：

1. 在 JD 工作树于 **`8e49a9d`**（或等价「`7cbda20` + 折叠 + CI 修复」）上开候选分支，**不要**从公开 `master` 整树合并。
2. 只拣选本设计涉及的新增文件（`docs/event-layer-possible-same.md`、夹具、骨架测试）；实现期再拣选新模块/迁移，避开公开独有的 #140–#142 与 JD 独有 call-log/评分缓存等无关 diff。
3. 在候选树上跑：`pytest tests/test_event_layer_possible_same_skeleton.py tests/test_display_title_fold.py`（及实现后的事件核心测）。
4. 封镜像标签与现网并行验收；**经用户批准**后再切流。回滚点保持当前 `previous.state` 策略。
5. 禁止：把 JD SHA 推上 GitHub 冒充公开历史；禁止 Dependabot Redis 8.2.0；禁止归档私有仓开发。

---

## 8. 验收口语（给用户）

做完实现后，应能说：

- OpenAI 三连在日报上能看到「事件层」可能同一事件关系（或详情可点），但三条仍是三个 `event_id`，撤回关系后分开。
- 「半壁江山」与「5000万」同理；标点孪生仍只算同标题折叠。
- 展示 Phase-2 的 0.90 守卫一行未改；评分与 Telegram 行为无感。
- 没有任何一对仅因「看起来像」被硬归并。

---

## 9. 第一期存储合同（2026-12-08）

### 9.1 独立增量初始化

模块为 `db/event_possible_same.py`。在已有、有效的事件核心 schema 上显式调用
`init_event_possible_same_schema(conn)`，只增加 `event_possible_same_relations`
及活动关系索引。重复调用幂等；同名但不兼容的对象会报 `EventCoreSchemaError`。
初始化可随调用者事务一起回滚。它不执行事件核心迁移，不修改核心版本标记。

导入模块、upsert、retract、查询均不隐式创建 schema。应用启动、采集、评分、通知、
日报/周报和雷达没有接入此模块。部署旧代码时可以保留附加表，核心 schema 校验仍成立。

### 9.2 接口

```python
from db.event_possible_same import (
    active_possible_same_pairs,
    init_event_possible_same_schema,
    retract_possible_same,
    upsert_possible_same,
)

# conn 已完成事件核心初始化；left_id/right_id 为真实、独立的 active event_id。
init_event_possible_same_schema(conn)
key = upsert_possible_same(
    conn,
    left_id,
    right_id,
    reason_codes=["shared_anchor:海上风电", "claim_equiv:半壁江山"],
    evidence_fingerprint=evidence_sha256,
    actor="reviewer",
    method_version="possible-same-v1",
)
pairs = active_possible_same_pairs(conn, method_version="possible-same-v1")
retract_possible_same(conn, left_id, right_id, actor="reviewer")
```

- `upsert` / `retract` 返回 `(event_id_lo, event_id_hi, method_version)`。
- `method_version` 默认 `possible-same-v1`；`actor` 必填。可传非负 Unix 秒 `now` 以便可复现测试。
- `reason_codes` 是非空字符串集合，按 NFC/去首尾空白规范化、去重、排序后存 JSON。
- `evidence_fingerprint` 必填 64 位小写 SHA-256 十六进制，由调用者提供真实证据的摘要。
  存储层只检查格式，不证明证据内容或两事件具有同一事实资格。
- 活动查询返回排序、去重后的原始 ID 对。省略方法版本时，任一版本仍 active 即可保留该对。

### 9.3 身份、幂等和撤销

主键为 `(event_id_lo, event_id_hi, method_version)`，数据库检查 `lo < hi`，
两个端点外键均为 `ON DELETE RESTRICT`。每个方法版本仅保留一条当前状态行。

| 操作 | 行为 |
|---|---|
| 反向传入两个 ID | 仅排序关系键，不改事件 ID、不解析归并链 |
| upsert 自关联、未知事件、已 merged 事件 | 分别抛冲突/未知 ID 错误；不创建或改写事件 |
| 相同方法、原因集合和指纹重复 upsert | 不执行关系写入；actor 和时间戳也保持不变 |
| 原因或指纹变化 | 更新当前关系证据及 actor；保留 created_at，updated_at 不倒退 |
| retract 已有关系 | 保留原因与证据，设置 retracted、actor、retracted_at |
| 重复 retract | 完全不写，保留首次撤销信息 |
| retract 尚不存在的关系 | 两端事件必须存在；插入 retracted 墓碑，原因 `[]`、指纹空，表示没有先前证据 |
| 再次 upsert 已撤销关系 | 原键恢复 active，清空 retracted_at；仍须两端 active |
| 不同 method_version | 独立记录；撤销一个版本不会撤销另一个版本 |
| 关系创建后发生硬归并 | 活动查询隐藏该旧关系；仍可用原始 ID 撤销，绝不重定向到归并目标 |

此表保留当前状态与最近一次实际变更的 actor，不是追加式历史账本。
再激活会清空上一轮的撤销时间；完整历史审计留给后续需求。
本模块从不调用 `merge_events`，不写 `events`、`event_identities`、
`event_merge_history`、`event_similarities` 或任何评分表。

### 9.4 事务与验证范围

- 无调用者事务：`BEGIN IMMEDIATE`；成功提交，写入或提交异常均回滚。
- 已有调用者事务：使用独立 SAVEPOINT；失败只回滚本次操作，保留外层已有写入。
  成功也不提交外层事务；调用者后续 rollback 会撤回本次 API/初始化。
- 写操作的 schema 检查、事件状态检查和关系写入在同一事务中。
  外键禁用且已在事务内时拒绝操作，不假装外键已生效。
- 故障测试用 AFTER INSERT/UPDATE 触发器写入 probe 后 `RAISE(FAIL)`，实际检查关系及
  probe 都回滚；另覆盖 commit 失败、DDL 失败、文件数据库重开和双方法隔离。
- 原骨架验证真实事件全行不变、禁止硬归并、禁止非关系表 DML、评分/通知入口和指纹不变。
  OpenAI/风电金标继续被展示 Phase-2 和硬归并拒绝。第二期实现后，原资格 skip 已移除。

相关回归入口（使用项目 CPython 3.11 环境）：

```bash
python -m pytest tests/test_event_possible_same.py \
  tests/test_event_layer_possible_same_skeleton.py \
  tests/test_display_title_fold.py tests/test_event_core_db.py \
  tests/test_event_core_migration.py tests/test_event_enrichment.py -ra
```

通过这些测试只证明首期存储合同及相关现有边界；不代表二期资格准确率、日报归组、
Mac 实机验收、公开 PR CI 或 JD 发布门禁已经完成。

---

## 10. 第二期资格判定与影子扫描（2026-12-08）

### 10.1 确定性资格

模块为 `services/event_possible_same_qualify.py`。一对事件只有同时满足以下条件才建边：

1. 两侧都是 `merge_state='active'`，且 `event_id` 不同。
2. 完整身份键 `normalize_event_identity_key` 不同；相同则交给原精确标题路径。
3. 否认/更正标记对称。
4. `occurred_at` 差不超过 72 小时。
5. 共享拉丁实体和共享中文领域锚点达到门槛，例如 OpenAI + Anthropic + 后量子/密码。
6. 定量数字集合相等；时间数字（年、月、日、季度）先剔除。
   若一侧无数字、另一侧有数字，只允许命中登记等价主张，例如“半壁江山”与“占全球比重超过一半”。
7. 不使用裸 `SequenceMatcher`。不放宽展示 Phase-2 的 0.90、0.75、0.85 常量。

金标结果：

- OpenAI/Anthropic 三连：3 对全部通过。
- 海上风电“半壁江山”对“5000万千瓦”：2 对通过。
- 海上风电标点孪生：拒绝，原因 `identity:equal`。

### 10.2 模块

- `services/event_possible_same_qualify.py`：`qualify_possible_same_pair`、`qualify_possible_same_events`、`record_possible_same`、`possible_same_evidence_fingerprint`。
  `record_possible_same` 计算证据指纹后调用第一期 `upsert_possible_same`。第一期 schema 必须显式初始化。
- `services/event_possible_same_shadow.py`：`scan_possible_same_shadow`。有界扫描最近活跃事件，逐对资格判定，可选写入。
  默认 dry-run。`write=True` 时先显式初始化第一期表。扫描上限默认 200 个事件。
  扫描只新增合格边，不自动撤销不再合格的边；撤销仍是显式评审动作。
- `services/event_possible_same_read.py`：活跃对、连通分量、邻居、对端事件视图。只读，不折叠报告。
- `scripts/possible_same_shadow_sample.py`：金标影子样本。5 条边、2 个分量、撤销 1 条、再激活。
- `scripts/possible_same_shadow_scan.py`：扫描 CLI。默认 dry-run；写入必须同时提供 `--write` 和 `--db`。

### 10.3 边界

- 不接入日报、周报、雷达或 Glance。
- 不接入应用启动、采集、评分、通知或调度器。
- 不调用 `merge_events`，不写 `events`、`event_identities`、`event_merge_history`、`event_similarities` 或评分表。
- 扫描只读事件与证据；建边、撤销、再激活不删除来源记录。
- 第一期表仍是当前状态行，不是追加式历史账本。

### 10.4 验证

- 相关回归：259 passed（第一期存储、第二期资格、展示 Phase-2、事件核心、迁移、富化）。
- 影子样本：6 对中 5 对建边、1 对拒绝；活跃 5 条、分量 2 个；撤销后 4 条、再激活后 5 条。
- 事件行、证据行和来源 URI 不变。
- 这只证明离线资格和影子存储。日报/周报/雷达的可见、撤销后消失由 §11 的展示接线和端到端测试覆盖。

---

## 11. 第三期展示接线（2026-12-08）

### 11.1 日报与周报

- 在现有 Phase-1（同标题）和 Phase-2（标题相似）折叠之后执行事件层折叠。
- 只折叠有活跃 `event_possible_same_relations` 边的条目。
- 代表条目保留原 `event_id`；对端标题和 ID 存在 `event_possible_same_titles` 与 `event_possible_same_event_ids`。
- 文案：`事件层可能同一事件（不是已确认的事件身份）`。与 Phase-2 的“按标题相似归并”分开。
- 页眉计数：`event_possible_same_groups_folded`，与 `possible_same_groups_folded` 分列。
- 已被 Phase-2 折叠的条目不再叠加事件层文案，避免同一张卡出现两种“可能同一事件”标签。
- 撤销关系后，下一次报表物化不再分组；事件行不删除。

### 11.2 雷达详情

- 在“历史相似事件”区块追加事件层对端卡片。
- 卡片标签：`事件层可能同一事件（未确认身份）`。
- 理由：`事件层可能同一事件，不是已确认的事件身份。`
- 已存在于原相似列表的同一 `event_id` 不重复追加。
- 雷达主流、卡片和 Glance 不因事件层关系折叠。

### 11.3 边界

- 展示层只读。折叠不写数据库，不改事件身份。
- 报表和雷达读取活跃边；撤销后活动查询为空。
- 没有放宽展示 Phase-2 常量。
- 未接入 Glance 角标、雷达主流角标或 `event_similarities` 镜像。

### 11.4 验证

- `tests/test_event_possible_same_display.py` 用同一组 OpenAI 事件验证：
  - 日报建边后只剩一个事件层分组，撤销后恢复两条。
  - 周报同样。
  - 雷达详情建边后出现事件层对端卡片，撤销后消失。
- 相关回归：511 passed（第一期、第二期、展示接线、日报、周报、雷达、标题折叠、首页摘要）。
- 全部事件测试：1932 passed。
- 这只证明离线展示接线；未做公开 PR CI、Mac 实机浏览器验收或 JD 发布门禁。
