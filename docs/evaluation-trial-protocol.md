# 人工评测试标、抽查与离线回放模板

本文只提供通用流程与脱敏模板，不包含真实样本、现场计数、标签或准确率。现有工具与字段契约以 [评分金标流程](score-gold-set.md)、[模型前漏读审计](pre-model-recall.md) 和 [评分质量证据](scoring-quality-eval-framework.md) 为准。

## 1. 小规模试标

- 先冻结样本清单（证据 `input_hash`、精确 `strategy_version`、槽位 ID），按固定 `run-id`/种子用 `scripts/export_score_gold_candidates.py` 导出不可覆盖的盲标包；低于正式 200 条门槛的包只作试标/诊断，不 finalize 为完整 Gold。
- 两名独立标注者先完成来源盲标（不展示模型分数、方向、后端或理由），冻结后再进行理由审查；任何分歧由不同于两位标注者的第三人完整填写仲裁，不得用多数、模型或脚本补标签。
- 来源盲标列模板：

  ```csv
  gold_id,input_hash,strategy_version,raw_title,summary,annotator_id,relevance,direction,score_band,should_be_selected
  ```

- 理由审查列模板：

  ```csv
  gold_id,input_hash,strategy_version,raw_title,summary,tag,logic,annotator_id,factual_claim_correct,theme_correct,reason_is_supported
  ```

- 人工未定稿前不填准确率、不代签 `--human-attestation`、不放宽校验或提高模型预算；样本原文与映射留在受控私有目录（0700/0600）。

## 2. 依据不足中性记录抽查模板

对最终因依据不足按中性处理的记录，只做归因抽查，不把未知当错误，也不把中性直接等同于模型错误或校验误拒：

```csv
case_id,stratum,source_excerpt_available,source_title_hash,source_summary_hash,model_score_path,model_score,model_logic_present,claim_type,review_category,source_supports_claim,validator_rule,reviewer_id,review_note,adjudication,label_status
```

人工主因枚举：`source_insufficient`（原文不足）、`model_added_fact`（模型添事实）、`validator_false_reject`（校验误拒）、`true_neutral`、`mixed`、`unknown`。缺少来源可审原文的记录保持 `unknown`；抽查表不预填结论，不触发历史重评。

## 3. 正式对照与独立留出集

- 正式模型评估使用同一策略、去重后的 200–500 个独立样本，事先冻结抽样框、分层配额、种子、指标与容差；两个独立预测臂在同一冻结输入上运行并保存完整请求/响应证据，repair 或缓存输出不能冒充独立预测。
- 黑名单与本地规则在模型调用前拦截的新闻从去重上游单独抽样（`ops/audit_pre_model_recall.py`、`ops/audit_blacklist_titles.py`），报告入选状态已知/未知比例，不混入模型回答分母。
- 独立留出集须在调参前按独立事件/结果交易日分块冻结；模型与规则版本确定后才解封留出标签，重新调参需新留出集版本，不重复使用旧留出集。

## 4. 离线回放方法

- 只读冻结证据（来源标题/实际输入摘要、输入 hash、精确策略版本、模型/请求/解析/校验记录）与固定配置；不抓 RSS、不调用付费模型、不写生产缓存/账本。
- 先核对 hash/契约，再按 `docs/score-gold-set.md` 的工具链生成/导入/计算；模型前路径使用 `ops/audit_pre_model_recall.py` 的离线 prepare/report，提案（`blacklist_protect`、`local_reject_protect` 正则）只做代价试算，不修改运行时配置。
- 任何缺失 decision、未知 `selected`、缺少来源或校验证据的条目单列未知；分母只含已确认且符合定义的条目，空分母不显示为零准确率/零漏读。所有差异保留可复跑命令与私有日志摘要。
