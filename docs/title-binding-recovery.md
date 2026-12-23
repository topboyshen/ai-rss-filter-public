# 冻结判决的标题证据绑定与存量恢复

评分决策冻结后，读取端必须显示决策当时使用的原始标题，不能采用后来的标题。
新决策把原始标题快照与账本行绑定；旧决策可能缺少绑定，仍需显式复核后才可恢复。

## 新决策的绑定

- 基础信号提交时，在同一事务内记录 `backtest_signal_title_bindings`。
  一行绑定主键为 `ledger_signal_id`，保存精确策略、链接、事件、证据
  `claim_key`、`snapshot_hash`、绑定时间与来源（`decision` 或 `recovery`）。
- 绑定的证据行来自 `event_evidence` 的 `article_snapshot:publisher-title-v2:*`
  身份。读取时重新核验证据行的事件、链接、类型、内容、摘要与标签，并确认
  证据观察时间不晚于决策可用时间。
- 自动修订行（雷达、质量隔离/修复）不是基础决策；读取基础行的绑定。
  新决策不会按最新标题、模糊匹配或猜测选取证据。
- 绑定只关联已有不可变证据，不改写原证据或信号账本。旧版本可忽略新增表；
  删除信号行时绑定随外键级联删除。

## 读取语义

- 有绑定的基础判决：只接受绑定指向的唯一证据。证据缺失、损坏、未来时间或
  绑定与证据不一致时返回缺失结论，不回退到猜测。
- 没有绑定的旧判决：沿用原有限时间窗的唯一性扫描。唯一且有效的快照可复用；
  多个合格快照仍为 `ambiguous_title`，只有未来快照为 `future_title_only`，
  无快照为 `missing_title`，损坏为 `invalid_title_snapshot`。
- 任何缺失结论继续隔离、保持不完整，不自动重评分、不重复通知。

## 存量只读预检

`scripts/recover_title_bindings.py` 默认只读，输出脱敏 JSON（计数、原因码与
身份哈希，不含链接、标题或来源地址）：

```bash
python -I -B scripts/recover_title_bindings.py --strategy <exact-strategy>
```

预检列出未绑定基础判决的分类（`unique`、`ambiguous_title`、`missing_title`、
`future_title_only`、`invalid_title_snapshot`）以及缺结论隔离记录的准备状态：

- `ready_to_clear`：已有可核验绑定，隔离记录满足解除前提。
- `ready_to_bind_and_clear`：旧判决只有唯一有效证据，且隔离记录满足前提。
- `blocked_*`：证据仍有歧义、缺失、损坏或没有基础判决，继续保留隔离。
- `manual_review_required`：存在冻结结果、人工复核标记、非零尝试次数或非
  `invalid` 状态，不能自动解除。

## 可选恢复与解除隔离前提

`--apply` 只在获得明确授权后使用。顺序固定为先持久化绑定，后解除隔离：

1. 在一个数据库事务中，只为 `unique` 旧基础判决插入来源为 `recovery` 的绑定；
   已存在相同绑定视为幂等，不覆盖冲突绑定。
2. 对隔离记录逐条取得续评日志目录锁与身份锁，复核记录仍是
   `state=invalid`、`stop_reason=missing_cached_verdict`、`attempts=0`、
   无 `frozen_result`、无 `manual_review`，并再次验证数据库绑定有效。
3. 将原隔离记录字节归档到续评目录同级的
   `title_binding_recovery/archive/`（目录 0700、文件 0600，原子写入并同步），
   再把日志记录原子替换为保留原身份的 `completed` 墓碑（无正文与冻结结果）。
4. 绑定写入失败：事务回滚，隔离记录原样保留。归档失败或日志写入失败：原隔离
   记录保留（若替换已发生但确认丢失，报告未确认并保留绑定）。重复执行是幂等的；
   已转化为 `completed` 的记录不再进入缺结论清单。

解除隔离的前提是：绑定已提交且可核验、原记录仍为可回退的无正文隔离状态、
归档已可靠保存。歧义、证据不足或人工复核记录保持未解决并继续使刷新不完整；
后续正常新闻仍按原流程处理，不受这些未解决身份阻塞。

## 回退

恢复操作不重评、不重发。需要撤销时先停止写入，按归档原件恢复被替换的隔离记录，
并删除相应 `binding_source='recovery'` 的绑定（或从数据库备份恢复）。普通新决策
的 `decision` 绑定无需回退，旧版本会忽略该表。
