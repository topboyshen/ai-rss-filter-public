# Home API v1 契约（`GET /api/v1/home`）

本文件描述 `contracts/home.v1.schema.json`（JSON Schema Draft 2020-12）和前端运行时校验器
`src/api/validateHome.ts` 的约定。两个实现随附正反例测试；测试保证它们对正例与反例结论一致。

## 请求

- 方法与路径：`GET /api/v1/home`，同源，无查询参数。
- 浏览器不发送 Cookie、Authorization 或 API Key（`credentials: "omit"`），不使用 HTTP 缓存
  （`cache: "no-store"`）。
- 只接受 `200` 的有效契约 JSON；`503` 使用同一结构并附 `Retry-After`；`429` 按 `Retry-After` 退避。

## 顶层

| 字段 | 类型 | 规则 |
|---|---|---|
| `schema_version` | `1` | 其他版本拒绝使用 |
| `as_of` | ISO 8601 含时区或 `null` | 必须等于可用模块 `generated_at` 的最大值；全部模块不可用时为 `null` |
| `modules` | object | 仅允许 `news`、`briefing`、`event_changes`，三者必填 |

时间使用带显式时区偏移的 ISO 8601（例如 `2026-12-18T15:29:53+08:00` 或 `Z`）。展示与跨日按
`Asia/Shanghai`。无时区、非法日期或缺失时区的时间视为损坏。

## 模块通用字段

| 字段 | 类型 | 规则 |
|---|---|---|
| `state` | `ready` / `stale` / `unavailable` | `unavailable` 时 `data` 必须为 `null` |
| `generated_at` | ISO 8601 或 `null` | `ready` 与 `stale` 必须为有效时间 |
| `ingestion_state` | `complete` / `incomplete` / `noop` / `unknown` / `null` | 独立于 `state`，不得从 `ready` 推断为完整 |
| `data` | object 或 `null` | `ready` / `stale` 必须为有效对象 |

- `ready` 允许空集合。
- `stale` 保留最近成功内容；`event_changes.report_date`、`week`、`cutoff` 保持原始值，前端不得改标为当天。
- 单模块不可用时其余模块继续返回；全部不可用时使用 HTTP `503` + 同一结构 + `Retry-After`，故障响应不缓存。

## `news`

`data`：`fresh_count`（非负整数）、`fallback_count`（非负整数）、`items`（最多 15 条，保持服务端顺序）。
条目字段：`event_id`（UUID 或 `null`）、`title`、`url`（公开 `http(s)` 链接）、`source`（公开来源名）、
`first_seen_at`、`importance_score`（0–10）、`direction`、`section`（服务端分组
`fresh_strong` / `fresh_observe` / `fallback_strong` / `fallback_observe`），以及可选字段：

- `event_version`（非负整数或 `null`，可选）：与去重解析后的规范 `event_id` 配对的版本。
- `reason`（string 或 `null`，可选）：评分理由，前端默认折叠显示。
- `uncertainty`（string 或 `null`，可选）：公开的不确定性说明，默认折叠显示。

`event_id` 为 `null` 时前端只提供原文链接，不伪造站内事件入口。公开链接与来源名按后端共享的严格公开规则
校验：拒绝 URL 凭据、临时签名/令牌等敏感查询参数、私网/回环/本地主机地址与疑似订阅地址的来源名；
合法业务查询参数保留原值。用户地址栏只保留白名单筛选参数。

## `briefing`

`data`：`period_hours`（0–720）、`themes`。每个主题：`theme_display_name`、`importance`（0–10）、
`direction`、`source_confirmation`、`articles`（至少 1 条代表稿，同文章引用字段）。
可选字段 `market_background`：`label` 必填，`value`、`change_pct`、`direction`（`up`/`down`/`flat`/`null`）、
`note` 可选。缺失行情显示「暂无行情」，不得显示 `0%`；涨跌必须同时有方向符号与文字；
只有 `value` 与 `note` 而没有 `change_pct`/`direction` 的条目按定性背景文本展示，不伪造涨跌。

## `event_changes`

`data`：`report_date`（`YYYY-MM-DD`）、`week`（`YYYY-MM-DD`）、`cutoff`、`data_state`，
可选 `data_state_label`（后端提供的证据不足/覆盖限制说明文本）与 `stale`（布尔，报告数据是否过期），
`highlights`（最多 3 条）、`corrections`（最多 2 条）。条目字段：`event_id`（UUID 或 `null`）、`title`、
`block`、`correction_kind`、`change`、`priority`（0–10）、`latest_at`（组内最新入库时间）、`companies`、
`sources`（至少 1 条可见证据），以及可选字段：

- `block_label`（非空字符串）：后端公开分类标签，如「要求澄清／问询 · 非否认」「澄清／更正线索」
  「待验证」「推进」「新增」；旧数据缺失时前端按 `correction_kind` / `block` 对齐同一规则。
- `background_note`（字符串）：历史否认/更正的背景限定语（例如「此前已有否认／更正，新增报道不代表推翻」）。
- `sources[].observed_at`（时间戳）：该条证据自己的入库时刻；与条目的 `latest_at` 分开保存，前端不得用
  `latest_at` 冒充原文入库时间。
- `sources` 的 `url` 与 `publisher` 同样遵循严格公开链接与公开来源名规则。

`data_state` 不等于 `ok`（无入库、尚未覆盖、超限或数据陈旧）时必须显示 `data_state_label` 或明确的
证据不足文案，不得显示英文状态码或「暂无事件变化」；仅 `data_state == "ok"` 且未过期时使用
「暂无达到首页展示门槛的事件变化，更多内容见日报」。

## 未知字段与泄漏防护

- 任意对象出现契约外字段即判定损坏（`additionalProperties: false`）；服务端读取产物时同样校验。
- 链接只允许公开 `http(s)`：拒绝 `javascript:`、`data:`、相对路径、URL 凭据、敏感查询参数
  （`key`/`sig`/`auth`/`token`/`signature`/`password` 等及编码变体）与私网、回环、本地主机地址。
  来源名拒绝 URL、凭据或内部地址样式。前端做防御性同规则校验，公开边界由后端负责。
- 浏览器地址栏只保留白名单筛选参数（快讯 `source` / `score` / `sort`，事件 `id` / `tab` / `stocks`）；
  重复、数组、空值与未知参数在拿到数据前即清理，私有 feed URL 等不会保留。

## 前端读取策略

- 同一标签页内首页与快讯共享一个在途请求。
- 可见时正常刷新不快于 30 秒；自动重试不早于上次请求加 30 秒，也不早于 `Retry-After` 给出的时刻；
  手动重试尊重限流等待；页面隐藏时暂停轮询，恢复时去重。
- `429` / 失败按 `Retry-After` 给出的服务端最早重试时间等待（不设一小时上限）；没有 `Retry-After` 时使用有上限指数退避（30s → 60s → 120s → 240s → 300s 封顶）。
- 仅真正新增的可读正文成为待确认版本；用户点击「查看新版」前不替换当前正文，也不改变阅读位置。
  模块失效、过期与采集状态变化立即提示，旧正文可保留并明确标记；已失效的待确认版本会撤销。
- 仅事件 `report_date` 确实跨日时提示跨日；同日超龄使用该模块原生成时间。混合 `noop` 与 `complete`
  不得笼统显示「采集完整」。
- 刷新失败但已有内容时保留并标注「本地留存内容」及上次可核实时间。
