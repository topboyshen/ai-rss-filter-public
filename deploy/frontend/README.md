# 新版公开阅读端灰度样例（Batch 03）

本目录是**隔离环境样例**，不是生产配置。它演示新版公开 SPA 的正式 API 构建、同源静态路由、
独立 CSP、灰度来源与 `AI_FILTER_HOME_PROJECTION` 开关的显式模板映射。不得直接套用到生产；
所有地址使用 `*.example.invalid` 占位。

## 构建候选包

```bash
cd frontend
npm ci
npm run build:api             # 生产候选：无模拟数据、样稿栏、模拟场景与合成原文
npm run verify:release-build  # 拒绝 dist 中的合成/样稿标记，要求本地脚本样式
npm run check:bundle          # 首屏 JS gzip 预算（含 /config.js 与 /theme-init.js）
# 原型/端到端回归使用模拟构建：
npm run build
npm run test:e2e
```

或从仓库根构建不可变前端镜像（构建上下文为仓库根）：

```bash
docker build -f deploy/frontend/Dockerfile -t ai-filter-frontend:gray-example .
```

`Dockerfile` 固定的基础镜像版本在实际部署前应改为已审核 digest。产物清单与聚合摘要记录在
`dist/build-info.json`。

## 同源路由与 CSP（`nginx.server.conf`）

- 仅代理精确的 `GET/HEAD /api/v1/home` 到 `ai-filter-api:5000`；剥离 `Cookie`、`Authorization`、
  `X-API-Key`、转发地址和请求体，隐藏 `Set-Cookie`，方法不符返回 `405`。
- `/api/` 其余路径与 `/dashboard*` 返回真实 `404`，绝不回退 SPA。
- 只有 `/`、`/news`、`/events`、`/research`（可选尾斜杠）回退 `/index.html`；未知路径与缺失资源
  返回真实 `404`。
- `/assets/` 内容哈希资源长缓存（`expires 365d`，不可变）；`/`, `index.html`, `/config.js`,
  `/theme-init.js` 使用 `expires -1` 每次重新验证。上一版发布保留在 `releases/` 中，发布脚本会把
  上一版 `assets/` 一并保留在当前发布目录，避免已打开标签页的旧哈希资源 404。
- 独立 CSP 仅允许本地脚本/样式/连接：`default-src 'self'; script-src 'self'; style-src 'self';
  img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self';
  form-action 'self'; frame-ancestors 'none'`。无运行期外部字体、分析脚本、内联脚本或密钥。
- 不修改全站 CORS、旧管理端 CSP 或登录托管；旧登录与 `/dashboard/*` 留在受保护来源。

## 旧入口与运行时配置

- 正式 API 构建中导航「事件」、新闻标题与「事件详情」按钮指向 `/config.js` 配置的
  `eventsExternalUrl`：列表 `/dashboard/events`，详情
  `/dashboard/events?event_id=…&tab=overview#event-detail`（旧服务保留 308/404/503 语义）。
- 未配置 `eventsExternalUrl` 或 `researchUrl` 时隐藏对应导航/事件操作并显示清晰空态，不生成死链接；
  研究入口 `/research` 仍可显示空态或跨站入口。`footerLinks` 保留备案链接。
- `/config.js` 是同源外部脚本（CSP 允许），默认文件不包含任何地址；部署时用
  `config.example.js` 的结构替换，可设置 `eventsExternalUrl`、`researchUrl`、`footerLinks`。
  也可在构建时使用 `VITE_EVENTS_EXTERNAL_URL` / `VITE_RESEARCH_URL`。禁止从 Host、内网地址、
  请求参数或前端密钥推导来源。
- 旧 Glance/Today/日报/周报入口保持不变；新版事件入口仅链接到既有公开事件服务（如
  `ops/public_events`）。无参 `GET /dashboard/events/today`、`daily`、`weekly` 由旧服务继续提供；
  新版不改写它们的路径或查询参数。

## 灰度覆盖与开关（`docker-compose.gray.example.yml`）

先在隔离副本中使用覆盖文件；它会显式向 `ai-filter-worker` 传入
`AI_FILTER_HOME_PROJECTION=${AI_FILTER_HOME_PROJECTION:-0}`（默认关闭），并添加只读、去掉能力、
仅绑定 `127.0.0.1:${FRONTEND_PORT:-8088}` 的独立 `ai-filter-frontend` 服务。验证时只使用合成数据
和独立快照目录，禁止修改生产 Compose：

```bash
docker compose -f docker-compose.yml \
  -f deploy/frontend/docker-compose.gray.example.yml \
  --env-file deploy/frontend/.env.gray.example config --quiet
```

验证序列：默认关闭 → 无新 JSON、旧 HTML 卡片照常发布 → 开启 → Worker 自然发布生成三份 JSON
并确认旧 HTML 摘要绑定 → 关闭 → 旧 JSON 按原时间过期 → 重开恢复。记录每次自然发布耗时、
文件和旧端对照；不重启或修改生产服务。

## 静态发布与回退

`publish-static.sh <dist> <release-root>` 先校验 `build-info.json` 中每个文件字节数与 SHA-256
及聚合摘要，再复制到 `releases/<digest>`、合并上一版哈希资源、原子切换 `current` 并保留
`previous` 与所有旧发布目录；`rollback-static.sh <release-root>` 原子切回 `previous`。
部署时可使用固定镜像回退或该静态目录切换，二者均不涉及数据库回滚或旧快照清理。

## 验证记录

Batch 03 在隔离环境完成：API 构建（无模拟标记、首屏 gzip 54,941 B）、同源代理与 CSP 行为、
模拟旧事件上游链接、失败降级，以及 F06/F07 原始测量。原始数据只存于内部证据目录，
公开提交只含通用脚本、样例与合成测试。
