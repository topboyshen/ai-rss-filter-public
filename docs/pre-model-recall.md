# 模型前漏读审计

## 目的

现有 Gold 抽样从 `validated_model_response` 开始。它看不到黑名单和本地规则
在模型调用前丢弃的新闻。本工具从一份独立的上游快照开始，重放显式规则，
生成盲标包。人工标注后，再与入选记录核对。

本工具只读显式输入。它不加载应用配置、数据库、模型或网络，也不修改规则。

## 输入

`ops/pre-model-snapshot.example.json` 是一个可运行的合成示例。复制它，再替换
全部示例值。示例数据不是生产证据。

输入是一个 JSON 文件。顶层字段：

```json
{
  "schema": 1,
  "strategy_version": "manual:example",
  "pass_threshold": 5.0,
  "blacklist": ["股东减持", "减持"],
  "local_reject_rules": {
    "enabled": true,
    "protect_keywords": ["订单", "资本开支"],
    "rules": [
      {
        "pattern": "股东减持|减持计划|减持股份|被动减持",
        "score": 2,
        "tag": "减持噪音",
        "logic": "个股减持公告"
      }
    ]
  },
  "upstream": [
    {
      "sample_id": "regulatory",
      "title": "证监会发布上市公司股东减持管理办法",
      "link": "https://example.com/regulatory",
      "feed_url": "https://example.com/feed",
      "published_at": 1700000000,
      "pair_id": "reduction-pair"
    },
    {
      "sample_id": "routine",
      "title": "某公司股东减持计划实施完毕",
      "link": "https://example.com/routine",
      "feed_url": "https://example.com/feed",
      "published_at": 1700000100,
      "pair_id": "reduction-pair"
    }
  ],
  "decisions": [
    {
      "link": "https://example.com/regulatory",
      "selected": false,
      "score_path": "blacklist",
      "score": null,
      "model_attempts": 0
    }
  ],
  "population": {
    "blacklist": 100,
    "local_reject": 50,
    "model_eligible": 200
  }
}
```

规则：

- `upstream` 最多 500 条。工具按 link 去重；无 link 时按归一化标题和
  `feed_url` 去重。重复条目保留第一条，并写入清单计数。
- `decisions` 最多 500 条，link 不得重复。`selected` 可以是 `true`、
  `false` 或 `null`。缺少 decision 时 `selected` 保持未知，不当作拒绝。
- `model_attempts` 大于 0 证明该条进入了模型。模型前的重放结果与记录冲突时，
  报告写入 `consistency.conflicts`，不静默覆盖。
- `population` 可选。它是各层在上游窗口中的总数，只用于按层估算新增模型调用量。

## 生成盲标包

```bash
python -m ops.audit_pre_model_recall prepare \
  --input /ABS/PRIVATE/pre-model-snapshot.json \
  --out-dir /ABS/PRIVATE/pre-model-packet
```

输出：

- `blind.csv`：只含 `audit_id`、标题、摘要、链接、来源、发布时间和空白标签列。
  不含阶段、入选状态和 `pair_id`。交给标注人。
- `mapping.json`：保存阶段、规则命中、decision 和 `pair_id`。不要交给标注人。
- `manifest.json`：计数、哈希和限制说明。

目录权限为 0700，文件权限为 0600。已存在的文件不会被覆盖；每批使用新目录。
`blind.csv` 和 `mapping.json` 含来源文本，须留在私有目录，不上传、不提交到代码仓库。

## 标注

在 `blind.csv` 中填写：

- `relevance`：0 或 1。
- `should_be_selected`：0 或 1。这是“是否应进入最终 RSS/入选记录”的判断。
- `note`：可选说明。

两列都留空的行按未标注处理。非法值或未知 `audit_id` 会被拒绝。

## 报告

```bash
python -m ops.audit_pre_model_recall report \
  --input /ABS/PRIVATE/pre-model-snapshot.json \
  --labels /ABS/PRIVATE/pre-model-packet/blind.csv \
  --proposal /ABS/PRIVATE/pre-model-proposal.json \
  --out /ABS/PRIVATE/pre-model-report.json
```

报告包含：

- `metrics.important_misses`：`should_be_selected=1` 但 `selected=false` 的条数、
  比例和所在阶段。
- `metrics.important_selection_known`：重要条中入选状态已知的条数和覆盖率。
- `metrics.important_selection_unknown`：重要但入选状态未知的条数。
  `important_selection_unknown_reasons` 说明原因：缺少 decision，或
  decision 的 `selected` 为 null。
- `metrics.routine_false_admissions`：`should_be_selected=0` 但
  `selected=true` 的条数、比例和所在阶段。
- `metrics.routine_selection_known`、`metrics.routine_selection_unknown`、
  `routine_selection_unknown_reasons`：例行条目的对应覆盖率和未知原因。
- `proposal.newly_eligible`：提出保护规则后，从黑名单或本地拒绝进入模型路径的条数。
  报告按重要、例行分列。`sample_added_model_calls` 是样本内新增模型调用量。
  提议指标只统计已标注行；未标注行不计入新增调用量。
- `population.added_model_calls`：只有 `population` 覆盖全部已标注阶段时才计算。
  它假设层内均匀抽样，不是置信区间。
- `pairs`：按 `pair_id` 展示成对样本的标签、原阶段、提议阶段和入选状态。

### 分母口径

`important_misses` 和 `routine_false_admissions` 的分母只含入选状态已知的条目。
未知条目不进入分母，也不当作漏读或误收。这样“已知状态中的漏读比例”不会被
未知条目稀释。

报告同时给出两个独立数字：

- `important_selection_known.estimate`：已知状态覆盖率。
- `important_misses.confirmed_over_all_important.estimate`：已确认漏读条数
  除以全部重要条数。

当重要条全部未知时，`important_misses.denominator` 为 0，
`important_misses.estimate` 为 null。此时不要读取为“零漏读”。先看覆盖率。

`routine_false_admissions.confirmed_over_all_routine` 给出对应的全样本占比。

## 提议规则

`--proposal` 是 JSON：

```json
{
  "blacklist_protect": ["减持管理办法|减持新规|减持规则"],
  "local_reject_protect": ["减持管理办法|减持新规|减持规则"]
}
```

`blacklist_protect` 命中时跳过黑名单。`local_reject_protect` 作为正则保护
本地拒绝规则。两者都是正则，按归一化标题匹配；运行时配置中的
`protect_keywords` 仍是字面子串。

提议只用于评估“窄修规则”的代价。它不改变运行时配置，也不部署规则。
生产修改仍须人工审查、留出验证和影子验证。

## 成对验收

用两条标题做最小验收：

- `证监会发布上市公司股东减持管理办法`：重要监管新规。当前命中“减持”黑名单。
- `某公司股东减持计划实施完毕`：例行减持公告。应继续被过滤。

标注为 `1/1` 和 `0/0` 后，报告应显示：

- 原规则下重要漏读 1 条，阶段为 `blacklist`。
- 提议保护“减持管理办法”后，重要条进入 `model_eligible`，新增模型调用 1 条。
- 例行条仍为 `blacklist`，不新增模型调用。

这组成对结果证明测量和提议流程可用，不证明生产召回率，也不证明模型会选中
监管新规。生产结论必须来自真实上游样本和人工盲标。

## 限制

- 离线重放不证明历史刷新处理过该条。
- 单源 `max_entries` 上限可能在黑名单检查前丢弃条目。
- 缺少 decision 的条目保持未知。
- 漏读和误收比例的分母只含入选状态已知的条目。覆盖率另行报告。
- 人工标签是样本判断；比例只描述该样本。
- 提议是模拟，不是运行时规则变更。
- 入选指标不是投资准确率或收益证据。
