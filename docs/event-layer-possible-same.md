# 事件层：硬归并 vs 可逆「可能为同一事件」（设计稿）

- **状态：** 设计 + 测试骨架；**不含**完整实现、**不含**部署、**不含**合并为 ready。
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

骨架测试在实现前 `pytest.mark.skip`；实现后摘 skip 即应成为门禁。合同包括：

1. **身份不变：** 建立 / 撤销 possible-same 后，两侧 `events.event_id`、`merge_state`、`merged_into` 与操作前快照一致；且测试进程内未调用 `merge_events`（或 spy 断言零次）。
2. **评分主路径不变：** 导入/调用 possible-same API 不修改 `core.scorer` / `core.processor` 的指纹相关模块属性；无评分写入。
3. **可逆：** retract 后查询 API / 报告装配不再把该对标为 possible-same；再 active 可重建。
4. **不放宽 Phase-2：** 对 OpenAI 三连与风电「半壁江山」对，`headlines_possibly_same` 仍为 False。
5. **金标夹具：** `tests/fixtures/event_layer_possible_same/` 含 OpenAI 三连与风电对；实现后的资格函数应对夹具给出「应建边 / 应拒绝」的显式期望（今日产品期望：措辞不同但同事实 → 应建 possible-same，**不应**硬归并）。
6. **硬归并仍严：** 夹具对在缺快照相等+发布方合同时，`_automatic_merge_decision` 为 `None`。

---

## 6. 实现分期（本 PR 只做 0）

| 期 | 内容 | 今晚 |
|---|---|---|
| 0 | 本设计文档 + skip 骨架测试 + 夹具 | **是**（draft PR） |
| 1 | 表/迁移 + `upsert`/`retract` API + 单测转正 | 否 |
| 2 | 确定性锚点抽取 + 等价登记表 + 资格函数 | 否 |
| 3 | 日报/周报装配接线 + 文案；雷达详情只读展示 | 否 |
| 4 | （可选）主流角标、Glance 开关、相似边镜像 | 否 |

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

