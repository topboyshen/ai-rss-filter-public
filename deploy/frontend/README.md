# 新版公开阅读端灰度样例（Batch 03）

本目录是**隔离环境样例**，不是生产配置。它演示新版公开 SPA 的正式 API 构建、同源静态路由、
独立 CSP、灰度来源与 `AI_FILTER_HOME_PROJECTION` 开关的显式模板映射。不得直接套用到生产；
所有地址使用 `*.example.invalid` 占位。

## 构建候选包

```bash
cd frontend
npm ci
npm run build:api             # 正式候选 -> dist-api：无模拟数据、样稿栏、模拟场景与合成原文
npm run verify:release-build  # 校验 dist-api 的 api 清单、关键文件与无合成/样稿标记
npm run check:bundle          # dist-api 首屏 JS gzip 预算（含 /config.js 与 /theme-init.js）
npm run smoke:release         # 用合成同源 API 对 dist-api 做浏览器冒烟（有/无配置、200/503/恢复）
# 原型/端到端回归使用模拟构建（独立输出目录，不覆盖 dist-api）：
npm run build                 # -> dist-mock
npm run test:e2e              # Playwright 明确预览 dist-mock
```

或从仓库根构建不可变前端镜像（构建上下文为仓库根）：

```bash
docker build -f deploy/frontend/Dockerfile -t ai-filter-frontend:gray-example .
```

`frontend/vite.config.ts` 由 Vite mode 决定数据源：`--mode api` 锁定 API 构建，默认构建为 mock；外部
`VITE_DATA_SOURCE` 与 mode 冲突时构建失败。`dist-api` 与 `dist-mock` 分离，`build-info.json` 记录
`mode`/`data_source`。Playwright 配置明确预览 `dist-mock`。

`deploy/frontend/Dockerfile` 在构建阶段执行 `build:api`、`verify:release-build`、`check:bundle`，只复制
`dist-api/` 到运行镜像，并通过 `GIT_COMMIT`/`GIT_BRANCH` 构建参数写入镜像标签与 `build-info.json`
（上下文排除 `.git`、`frontend/node_modules` 与所有 `dist*` 目录）。固定的基础镜像版本在实际部署前应改为
已审核 digest。

### 运行时 `config.js` 与清单范围

`build-info.json` 的不可变清单覆盖 `index.html`、`theme-init.js`、`assets/*`、`favicon.svg` 等应用文件，
**不包含运行时 `config.js`**。构建产物提供默认 `config.js` 模板；新发布目录会复制该默认文件，部署时可在发布后
替换目标发布目录中的 `config.js`（如 `releases/<digest>/config.js`）再切换流量。发布、复用目录和回退都会
校验清单文件与 `config.js` 为常规文件，但不把运行时 `config.js` 的替换判为制品损坏；运行时地址仍只接受公开
`http(s)` 配置，不放入任何密钥。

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
- 当前不启用 nginx `proxy_cache` 或请求合并；前端 `homeClient` 保留 `cache: "no-store"`，
  ETag/304 与短 `Cache-Control` 仅验证接口语义，不代表轮询复用共享缓存。后续若启用共享缓存，需另行实测
  同键并发回源次数、故障不缓存、模块过期与北京时间零点边界。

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
仅绑定 `127.0.0.1:${FRONTEND_PORT:-8088}`、加入 `ai-net` 且等待 `ai-filter-api` 健康的独立
`ai-filter-frontend` 服务。验证时只使用合成数据和独立快照目录，禁止修改生产 Compose：

```bash
# 仅做配置校验：.env.gray.example 中的 IMAGE_REF 是 example.invalid 占位值，
# 只用于满足主 Compose 的必填变量，不能直接拉取。
docker compose -f docker-compose.yml \
  -f deploy/frontend/docker-compose.gray.example.yml \
  --env-file deploy/frontend/.env.gray.example config --quiet
```

隔离实际运行时，用本仓库源码构建本地测试镜像（不要使用 `example.invalid` 引用），并在一次性环境覆盖
`IMAGE_REF` 与 `FRONTEND_IMAGE_REF`：

```bash
docker build -f deploy/frontend/Dockerfile \
  --build-arg GIT_COMMIT=$(git rev-parse HEAD) \
  --build-arg GIT_BRANCH=$(git rev-parse --abbrev-ref HEAD) \
  -t ai-filter-frontend:isolated .
docker build --build-arg AI_FILTER_BUILD_VERSION=isolated \
  --build-arg AI_FILTER_BUILD_GIT_SHA=$(git rev-parse HEAD) \
  -t ai-filter-backend:isolated .
# 之后在一次性环境变量中设置：
# IMAGE_REF=ai-filter-backend:isolated
# FRONTEND_IMAGE_REF=ai-filter-frontend:isolated
```

验证序列：默认关闭 → 无新 JSON、旧 HTML 卡片照常发布 → 开启 → Worker 自然发布生成三份 JSON
并确认旧 HTML 摘要绑定 → 关闭 → 旧 JSON 按原时间过期 → 重开恢复。记录每次自然发布耗时、
文件和旧端对照；不重启或修改生产服务。

## 静态发布与回退

`publish-static.sh <dist> <release-root>` 只接受 api 构建：先校验 `build-info.json` 模式、每个清单文件
字节数与 SHA-256、聚合摘要、关键文件（`index.html`、`theme-init.js`、`assets/`、`config.js`）及无合成/样稿标记，
再复制到 `releases/<digest>`；新目录和复用已有目录都会核对实际将被启用的目录，合并当前发布目录的哈希资源（并拒绝
冲突），然后原子切换 `current` 并保留 `previous` 与所有旧发布目录。mock 包、缺运行时配置或被篡改的目录都会被拒绝，
`current` 保持不变。

`rollback-static.sh <release-root>` 先核对待启用 `previous` 目录的清单、摘要和关键文件，再把当前发布目录的
哈希资源反向保留到目标目录（使回退前已打开的标签页仍能加载懒加载资源），验证后原子交换 `current` 与
`previous`；目标损坏或资源冲突时返回错误且 `current` 不变。清单文件、运行时 `config.js` 与 `assets/` 下受管旧资源
采用不同的校验规则。部署时可使用固定镜像回退或该静态目录切换，二者均不涉及数据库回滚或旧快照清理。

## 验证记录

Batch 03 在隔离环境完成：API 构建（无模拟标记、首屏 gzip 55,692 B，上限 184,320 B）、
构建目录分离与模拟包发布拒绝、运行时 `config.js` 与回退双向资源保留、同源代理与 CSP 行为、
模拟旧事件上游链接、失败降级，以及 F06/F07 原始测量。另在本地 Docker 运行时构建前端镜像并用合成数据
完成容器隔离联调：空快照 503、合格快照 200/304、API 容器重建后经同源入口恢复 200、静态首页 200，
以及开关 `关 → 开 → 关 → 重开` 下旧 HTML 持续更新、三份 JSON 出现/保留过期/恢复。原始数据只存于内部
证据目录，公开提交只含通用脚本、样例与合成测试。
