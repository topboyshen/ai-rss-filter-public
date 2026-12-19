# 首页只读接口与公开 JSON 投影（Batch 02）

本文说明 `GET /api/v1/home` 的发布与读取边界。契约结构见前端
[`frontend/contracts/home.v1.schema.json`](../frontend/contracts/home.v1.schema.json) 和
[`frontend/contracts/home.v1.md`](../frontend/contracts/home.v1.md)。

## 开关与产物

- 新投影由独立环境开关 `AI_FILTER_HOME_PROJECTION` 控制，默认关闭（仅 `1/true/yes/on` 开启）。
  关闭时 Worker 停止生成新 JSON，已有 JSON 仍按自身 `generated_at` 过期；旧 HTML
  快照信封、任务名、卡片集合、完成判定和刷新频率不变。
- Worker 在原有卡片发布成功后，按模块原子写入独立文件：
  `home_news.v1.json`、`home_briefing.v1.json`、`home_event_changes.v1.json`。
  文件与现有卡片快照位于同一 `AI_FILTER_DASHBOARD_SNAPSHOT_DIR`，保持 0600 文件、
  0700 目录、临时文件 + `fsync` + `os.replace`。
- 每个 JSON 信封记录 `schema`、`kind`、`module`、`schema_version`、`release_version`、
  `generated_at`、`published_at`、`snapshot_html_sha256`、`content_sha256` 和白名单化的
  `module_payload`。`snapshot_html_sha256` 是写入时关联到同批 HTML 卡片的记录；读取端校验
  其格式与 JSON 内容摘要，不会逐次比对当前 HTML，因此允许最新 HTML 成功而 JSON 保留上一
  版，不因比对误删上一版。
- 投影只复用渲染前已加载的数据，不新增 SQL、模型调用、外部行情或后台任务。公开链接与
  来源名使用共享严格规则（`services/public_content.py`）：拒绝 URL 凭据、敏感查询参数、
  私网/回环/本地主机与疑似订阅地址；空链接不生成回退原文；仅历史 `jin10://` 协议按明确
  策略映射到金十公开首页；旧 HTML 输出行为不变。无可信 UUID 的事件 ID 输出 `null`，
  其事件版本不输出；新闻事件引用只采用去重解析后的规范 ID 与版本。
- 旧 HTML 发布失败时不写 JSON；JSON 投影或写入失败时保留上次成功版，
  `build_*_dashboard_snapshots()` 的结果额外记录 `home_projection`（`ok` / `failed` /
  `errors` / `skew_seconds` / `artifact_state`），旧卡片仍为成功并在下次自然发布重试。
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

## 与旧卡片的一致性

差异测试在冻结输入下同时生成旧 HTML 卡片与 JSON 模块，核对标题、链接、来源、
时间、顺序、分组、计数、主题与代表稿、事件变化条目与证据来源。事件变化优先输出后端
公开分类标签 `block_label`（要求澄清／问询 · 非否认、澄清／更正线索、待验证、推进、新增）、
`background_note`、`data_state_label`、`stale`，并把每条证据自己的 `sources[].observed_at`
与组内 `latest_at` 分开。简报的公开市场背景复用既有 `quant_context` 文字，共享指标格式
（如「美债10Y 4.1%」）、时间、数据质量与部分降级标记，缺少数据时不补零，不新增行情调用。
没有可信 UUID 的 `event_id` 输出为 `null`；缺失或非法公开链接、来源名、缺失可信时间的
投影会被拒绝并保留上次成功版，不泄露订阅地址、内部字段或原始模型输出。
