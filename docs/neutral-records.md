# 查看保守处理记录

在主应用的后台首页 `/dashboard` 或运维面板 `/dashboard/ops` 点击**保守处理记录**，
也可以直接访问同一后台的 `/dashboard/neutral-records`。浏览器登录成功后会返回记录页。
程序访问使用 `X-API-Key` 请求头，密钥不要放进 URL。此接口不接受查询参数。

公开阅读站的 `/quality` 展示质量汇总。阅读站网关不开放 `/dashboard/*`，
请在[主应用入口](../README.md#web-入口和登录)查看单篇记录。

## 显示什么

- 只显示 `news_cache` 中符合当前评分契约、条目时间在近 24 小时内的保守中性和信息不足记录。
- 按缓存条目时间 `created_at` 倒序，最多显示 50 条。有更早的记录时页面会提示。
- 每条显示标题、主订阅源、北京时间和已记录的说明。条目时间优先取来源发布时间，
  其次取更新时间，两者都不可用时取本机写入时间。
- 原因仅来自 `safe_neutral_reason`。缺列、空值、未知值或与最终路径不一致时
  显示“具体原因未完整记录”，不根据标题、模型输出或历史路径补写原因。
- `theme`、`facts`、`contract` 分别表示主题关联、事实表述和输出格式校验。
  `initial` 表示初次中性且未记录细因。`insufficient` 表示输入信息不足，未执行事实校验。

缓存已清理的记录和其他契约下的记录不在本页范围。无匹配记录时页面显示空态。
读取失败时返回 HTTP 503，无法判断是否存在记录。

## 读取边界

后台匿名处理汇总按评分时间统计账本决策，与此页的时间和样本范围不同。
汇总分母和未接入状态见[模型质量说明](model-quality.md)。

[后台路由](../routes/neutral_records_routes.py)完成鉴权后才解析评分契约，并执行
[有时限的只读查询](../db/neutral_records.py)。页面返回 `no-store`。
查看记录不会创建数据库、迁移旧表或触发新闻刷新。

## 验证

[路由测试](../tests/test_neutral_records_routes.py)覆盖登录、鉴权和页面响应。
[查询测试](../tests/test_neutral_records_query.py)覆盖契约隔离、时间窗口和条数限制。
[只读契约测试](../tests/test_neutral_records_readonly_contract.py)核对旧库兼容性。
