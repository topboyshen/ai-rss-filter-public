# 首页只读接口与公开 JSON 投影（Batch 02）

本文说明 `GET /api/v1/home` 的发布与读取边界。契约结构见前端
[`frontend/contracts/home.v1.schema.json`](../frontend/contracts/home.v1.schema.json) 和
[`frontend/contracts/home.v1.md`](../frontend/contracts/home.v1.md)。

## 开关与产物

- 通过 `AI_FILTER_HOME_PROJECTION` 控制发布，默认关闭。设为 `1/true/yes/on` 后开启。
  关闭时 Worker 跳过新闻选材和 JSON 写入，照常确认队列任务。已有 JSON 按生成时间过期。
- Worker 直接从选材结果和采集状态生成 `home_news.v1.json`。简报与事件变化在对应
  HTML 卡片发布成功后写入 `home_briefing.v1.json` 和 `home_event_changes.v1.json`。
  默认目录为 `AI_FILTER_DASHBOARD_SNAPSHOT_DIR`，可由 `AI_FILTER_HOME_SNAPSHOT_DIR` 覆盖。
  目录权限为 0700，文件权限为 0600。写入使用临时文件、`fsync` 和 `os.replace`。
- 所有文件均记录 `schema`、`kind`、`module`、`schema_version`、`release_version`、
  `generated_at`、`published_at`、`content_sha256` 和白名单化的 `module_payload`。
  读取时始终校验 JSON 内容摘要。简报和事件变化还要求同批卡片的 `snapshot_html_sha256`。
  新的新闻文件省略此字段，读取已有新闻文件时仍校验该字段的格式。
- 投影只复用渲染前已加载的数据，不新增 SQL、模型调用、外部行情或后台任务。公开链接与
  来源名使用共享严格规则（`services/public_content.py`）：拒绝 URL 凭据、敏感查询参数、
  私网/回环/本地主机与疑似订阅地址；空链接不生成回退原文；仅历史 `jin10://` 协议按明确
  策略映射到金十公开首页。无可信 UUID 的事件 ID 输出 `null`，
  其事件版本不输出；新闻事件引用只采用去重解析后的规范 ID 与版本。
- 发布结果中的 `home_projection` 记录 `ok`、`failed`、`errors`、`skew_seconds` 和
  `artifact_state`。新闻写入失败时，Worker 将 `realtime` 任务标为失败，保留队列重试。
  简报和事件变化的 JSON 失败不影响已发布的 HTML，下一轮发布时重试。
  `artifact_state` 区分 `previous_preserved`（替换前失败，旧文件保留）与
  `new_visible_unconfirmed`（`os.replace` 已生效但目录同步失败，新文件可见但持久化未确认），
  不承诺所有 I/O 错误都保留旧文件。

## 读取行为

- `GET /api/v1/home` 无查询参数；任何查询字符串返回 `400`。只读已校验的 JSON 文件，
  不查询 SQLite、不调用模型、不读取或转发 Cookie / Authorization / API Key。
- 单模块缺失、损坏、版本或发布不匹配、内容摘要不符、`generated_at` 或 `published_at`
  晚于当前受控时钟、越界或公开链接/来源名不合规时该模块为 `unavailable`（`data: null`），
  其余模块继续返回；全部不可用时返回 `503`、同结构响应、`Retry-After: 30` 且
  `Cache-Control: no-store`。
- 按 `Asia/Shanghai` 与 `AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS`（或运行中已验证配置的
  `staleness_warn_seconds`）判断 `stale`；读取请求复用运行配置，不重新读取 YAML 或重算评分
  指纹，进程内 `config.reload()` 后阈值立即按新配置生效。事件摘要跨北京时间零点仍保留原
  `report_date`、`week` 与 `cutoff`，不改标为当天。`as_of` 取可用模块最新
  `generated_at`，全部不可用时为 `null`。
- 成功响应带强 `ETag`（由包含状态与内容的规范化响应计算）和短 `Cache-Control`
  （最长 10 秒，且不超过最近一次模块到期时间与下一个北京时间零点）。`If-None-Match`
  命中时返回 `304`；状态或内容变化会改变 ETag，不会误返 `304`。

## 内容校验

新闻测试从固定输入核对标题、链接、来源、时间、顺序、分组和计数。简报与事件变化
另与同批 HTML 对照，核对主题、代表稿和证据来源。事件变化优先输出后端
公开分类标签 `block_label`（要求澄清／问询 · 非否认、澄清／更正线索、待验证、推进、新增）、
`background_note`、`data_state_label`、`stale`，并把每条证据自己的 `sources[].observed_at`
与组内 `latest_at` 分开。简报的公开市场背景复用既有 `quant_context` 文字，共享指标格式
（如「美债10Y 4.1%」）、时间、数据质量与部分降级标记，缺少数据时不补零，不新增行情调用。
没有可信 UUID 的 `event_id` 输出为 `null`；缺失或非法公开链接、来源名、缺失可信时间的
投影会被拒绝并保留上次成功版，不泄露订阅地址、内部字段或原始模型输出。
