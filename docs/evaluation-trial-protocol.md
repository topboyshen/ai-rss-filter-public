# 人工评测试标、抽查与离线回放模板

本文只提供通用流程与脱敏模板，不包含真实样本、现场计数、标签或准确率。现有工具与字段契约以 [评分金标流程](score-gold-set.md)、[模型前漏读审计](pre-model-recall.md) 和 [评分质量证据](scoring-quality-eval-framework.md) 为准。

## 1. 小规模试标与冻结清单

- 先冻结样本清单：每个槽位记录可空 `gold_id`、证据 hash、精确 `strategy_version`、输入 hash、是否已有调用记录、可核验证据、实际导出数量与未入样原因。`--target N` 只是目标/上限，不保证导出 N 条；不得为凑数复制同一事件/链接或伪造 `gold_id`。
- 按固定 `run-id`/种子用 `scripts/export_score_gold_candidates.py` 导出不可覆盖的盲标包；低于正式 200 条门槛的包只作试标/诊断，不 finalize 为完整 Gold。
- 少于 200 条时可先用 `scripts/import_score_gold_labels.py --phase source` 导入两名独立标注者的来源盲标并生成后续 `reason.csv` / `adjudication.csv` 表格；理由和仲裁结果另存私有审计表，不能完成 `--phase reason` 定稿（`services/score_gold.py` 要求 200–500 条完整样本与人工声明），也不能计算正式指标。不得绕过校验、拆分或复制样本凑数。
- 两名独立标注者先完成来源盲标（不展示模型分数、方向、后端或理由），冻结后再进行理由审查；任何分歧由不同于两位标注者的第三人完整填写仲裁，不得用多数、模型或脚本补标签。
- 空白模板至少填入一行有效样本后再使用；样本原文与映射留在受控私有目录（0700/0600）。
- 来源盲标列模板：

  ```csv
  gold_id,input_hash,strategy_version,raw_title,summary,annotator_id,relevance,direction,score_band,should_be_selected
  ```

- 理由审查列模板：

  ```csv
  gold_id,input_hash,strategy_version,raw_title,summary,tag,logic,annotator_id,factual_claim_correct,theme_correct,reason_is_supported
  ```

## 2. 依据不足中性记录抽查模板

只抽查同时间窗、同策略的 `llm_safe_neutral_grounding` 与 `stage2_safe_neutral_grounding` 记录；其他中性和 `insufficient_input` / `stage2_insufficient_input` 单列，不混入目标分母。每条保留可追溯的初始被拒回答、冻结输入、校验依据；只有中性结果或证据不足时统一记 `unknown`（不再使用 `other_unknown`）。

```csv
case_id,strategy_version,window_start,window_end,included_in_neutral_target,model_score_path,model_score,initial_rejected_response_ref,frozen_input_hash,validation_basis,source_excerpt_available,source_title_hash,source_summary_hash,claim_type,review_category,source_supports_claim,validator_rule,reviewer_id,review_note,adjudication,label_status
```

人工主因枚举：`source_insufficient`（原文不足）、`model_added_fact`（模型添事实）、`validator_false_reject`（校验误拒）、`true_neutral`、`mixed`、`unknown`。缺少来源可审原文或初始回答/校验依据的记录保持 `unknown`；抽查表不预填结论，不触发历史重评。

## 3. 正式对照与独立留出集

- 正式模型评估使用同一策略、**按事件去重并核验单条输入摘要**后的 200–500 个独立样本；事先冻结抽样框、分层配额、种子、指标与容差；两个独立预测臂在同一冻结输入上运行并保存完整请求/响应证据，repair 或缓存输出不能冒充独立预测。
- 明确区分两类口径：现有 `scripts/score_gold_metrics.py` 的高分精确率分母是**高分预测**（模型分数达到高分阈值）；**实际最终入选**（完整策略与出口的 `selected=1`）需另列分母、精确率/召回率/误选漏选、分层与配对比较方法。分层按来源/主题/时间窗/路径；配对比较在同一事件样本与同一人工标签上计算；现有工具尚缺这些完整输出，正式评估前须补齐私有回放脚本或明确工具缺口，不能混用两类口径。
- 黑名单与本地规则在模型调用前拦截的新闻从去重上游单独抽样（`ops/audit_pre_model_recall.py`、`ops/audit_blacklist_titles.py`）；总体未知时上游模板的 `population` 保持 `null`（不要填三个 0 让工具推算总体可用与增量 0），`upstream` 至少填入一行后再运行；报告入选状态已知/未知比例，不混入模型回答分母。
- 独立留出集须在调参前按独立事件/结果交易日分块冻结；模型与规则版本确定后才解封留出标签，重新调参需新留出集版本，不重复使用旧留出集。

## 4. 离线回放方法

- 只读冻结证据（来源标题/实际输入摘要、输入 hash、精确策略版本、模型/请求/解析/校验记录）与固定配置；不抓 RSS、不调用付费模型、不写生产缓存/账本。
- 先核对 hash/契约，再按 `docs/score-gold-set.md` 的工具链生成/导入/计算；模型前路径使用 `ops/audit_pre_model_recall.py` 的离线 prepare/report，提案（`blacklist_protect`、`local_reject_protect` 正则）只做代价试算，不修改运行时配置。
- 任何缺失 decision、未知 `selected`、缺少来源或校验证据的条目单列未知；分母只含已确认且符合定义的条目，空分母不显示为零准确率/零漏读。所有差异保留可复跑命令与私有日志摘要。
