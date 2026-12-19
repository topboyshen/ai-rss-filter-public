# AI Filter 公开阅读端（Batch 03 集成版）

Vue 3 + TypeScript + Vite + Vue Router + Tailwind CSS 的独立 SPA。阅读原型覆盖今日 `/`、快讯 `/news`、
事件 `/events`、研究 `/research`；正式 API 构建（`build:api`）只调用同源 `GET /api/v1/home`，
移除全部模拟数据、样稿栏与合成事件详情，并把事件操作链接到原公开事件服务。仓库只包含通用实现、
部署样例、离线合成数据与合成测试，不包含生产配置、订阅地址、账号凭据或现场记录。

## 环境与版本

- 固定工具链：Node `22.22.3`、npm `10.9.8`（见 `.nvmrc`、`package.json`、`package-lock.json`）。
- 主要依赖（精确版本锁定）：`vue 3.5.48`、`vue-router 5.7.6`、`vite 8.4.4`、`@vitejs/plugin-vue 6.1.2`、
  `tailwindcss 4.3.5`、`@tailwindcss/vite 4.3.5`、`typescript 5.9.3`、`vue-tsc 3.4.3`、
  `vitest 5.1.2`、`@playwright/test 1.66.1`、`ajv 8.20.0`、`ajv-formats 3.0.1`。

```bash
cd frontend
npm ci
npm run typecheck
npm run lint
npm run test:unit
npm run build:api             # 正式 API 构建 -> dist-api（关闭 mock/样稿/合成场景）
npm run verify:release-build  # 检查 dist-api 无合成标记、同源脚本与 api 清单
npm run check:bundle          # dist-api 首屏 JS gzip 预算（含 /config.js 与 /theme-init.js）
npm run smoke:release         # 真实 dist-api 浏览器冒烟（合成同源 API/config）
npm run build                 # mock 构建 -> dist-mock，用于四浏览器回归
npx playwright install chromium firefox webkit   # 仅首次；测试环境需能启动浏览器
npm run test:e2e
npm run preview                                  # dist-mock: http://127.0.0.1:4173
```

`npm run build:api` 写入 `dist-api/`，`npm run build` 写入 `dist-mock/`，两者互不覆盖；各自生成
`build-info.json`（`mode`/`data_source`、提交 SHA、分支、Node 版本、`package-lock.json` SHA-256、产物清单与
聚合摘要）。正式构建在 `vite --mode api` 下把合成数据源、模拟会话、样稿组件和站内事件页替换为无操作桩或外链页，
并用 `__AI_FILTER_MOCK__` 编译期常量移除 mock 分支。数据源模式由 Vite mode 决定，外部 `VITE_DATA_SOURCE` 与
mode 冲突时构建直接失败；Playwright 明确预览 `dist-mock`。清单不包含运行时配置 `config.js`：它是部署自有文件，
构建时提供默认模板，发布后可按部署替换（详见 `deploy/frontend/README.md`）。

## 目录

```text
frontend/
  contracts/            首页 v1 JSON Schema、说明与示例
  src/
    api/                契约类型、运行时校验、HTTP 客户端、合成数据源
    components/         展示组件（页头、简报、事件变化、原文对话框等）
    composables/        共享首页数据流、主题、路由位置记忆、事件详情加载
    lib/                格式化、筛选、状态文案、公开配置、外部事件链接
    pages/              今日 / 快讯 / 事件（或外链页）/ 研究 / 404
    router/             路由表
    styles/main.css     Tailwind 4 入口与浅色/深色语义变量
    stubs/              正式构建使用的无操作/空数据桩
  public/config.js      同源运行时配置默认文件（部署时可覆盖）
  tests/unit/           Vitest：契约、筛选、轮询、竞态、对比度、外部链接等
  tests/e2e/            Playwright：桌面与手机阅读流程、异常、布局
  tests/fixtures/home/  合成契约正反例 JSON
  scripts/              构建信息、首屏体积、正式构建检查、发布包浏览器冒烟
```

部署样例（nginx 路由/CSP、灰度 Compose 覆盖、runtime `config.js`、静态发布与回退脚本）位于仓库根目录
[`deploy/frontend/`](../deploy/frontend/README.md)。

## 合成数据与模拟场景

`VITE_DATA_SOURCE` 未设置（默认）时为 `mock` 模式：数据来自 `src/api/synthetic/`，全部为虚构示例
（`*.example.invalid`）。顶部「交互样稿」状态栏只在 mock 模式渲染，可切换：

| 场景 | 行为 |
|---|---|
| 正常阅读 | 6 条快讯、4 个简报主题（默认展开前 3 个）、3 条重点 + 1 条澄清 |
| 有新版本 | 下一次响应增加 1 条快讯（15:36）；当前内容保持不动，底部出现「查看新版」 |
| 跨日过期 | 模块 `state=stale`；保留 12 月 18 日原日期与周，提示旧版快照 |
| 简报缺失 | `briefing` 模块 `unavailable`；新闻与事件变化继续可读 |
| 采集不完整 | `ingestion_state=incomplete`；提示部分采集 |
| 无采集任务 | `ingestion_state=noop`；状态显示「未采集」 |
| 本版暂无内容 | 各模块 `ready` 但集合为空，显示明确空态 |
| 四组新闻分组 | 同一版包含 `fresh_strong` / `fresh_observe` / `fallback_strong` / `fallback_observe` 四组与多条强信号 |
| 仅回看分组 | 仅包含 `fallback_strong` 与 `fallback_observe` 的 12–48 小时回看版面 |
| 全部不可用 503 | 全页降级 + 自动重试提示 + 「立即重试」 |
| 限流 429 / 数据损坏 / 断网 | 保留已显示内容并标注「本地留存内容」 |
| 有新版本（直达） | `/?scenario=update` 首次加载基线，约 0.7 秒后模拟收到新版 |

`VITE_DATA_SOURCE=api`（或 `vite --mode api` / `npm run build:api`）会启用同源 `GET /api/v1/home`
客户端并关闭 mock 模式；顶部「交互样稿」状态栏与合成数据源只在 mock 模式挂载，正式构建中由
`verify:release-build` 检查不残留合成/样稿标记。Playwright 回归与 `npm run preview` 使用 mock 构建。

## 公开入口配置

不配置时不显示对应入口，不生成死链接：

- `VITE_RESEARCH_URL` 或运行时 `window.__AI_FILTER_CONFIG__.researchUrl`：研究外部入口。
- `VITE_EVENTS_EXTERNAL_URL` 或运行时 `window.__AI_FILTER_CONFIG__.eventsExternalUrl`：原公开事件站点根地址。
  正式 API 构建导航「事件」、今日头条/快讯标题与「事件详情」按钮指向列表
  `/dashboard/events` 或详情 `/dashboard/events?event_id=…&tab=overview#event-detail`，不改写旧
  `daily` / `weekly` 路径；未配置时隐藏事件操作并显示明确空态。
- `window.__AI_FILTER_CONFIG__.footerLinks`：`[{ label, href }]`，用于保留现有备案链接，位于文档流末尾。
  链接只接受 `http(s)`，无配置时不渲染占位链接。
- `/config.js` 是同源外部脚本，在 `index.html` 中先于主题初始化加载；默认文件不包含任何地址或密钥。
  运行时配置不属于不可变构建摘要，发布后替换规则见 `deploy/frontend/README.md`。

## 关键行为

- 主题：浅色默认；切换后写入本机 `localStorage("ai-filter-theme")`，首帧前由 `/theme-init.js` 应用。
- 快讯筛选：来源与最低分取交集；排序不改变入选集合；清空恢复服务端原序；地址栏只保留白名单参数，
  重复、数组、空值与未知参数在数据到达前即清理；列表逐条显示服务端 `section` 分组。
- 新闻分组：今日页按服务端顺序与四组 `section` 展示，不在前端重算分组或头条算法。
- 事件：桌面 35:65 双栏；手机列表 → 独立详情；标签切换使用 `replace` 不堆积历史；迟到的 A 响应不会覆盖 B；
  返回时恢复筛选、滚动位置与焦点；从列表进入详情时返回使用历史回退，直接打开详情时用替换返回列表。
- 事件变化：优先显示后端 `block_label` 分类；保留 `background_note`；证据来源与 `observed_at` 单独展示，
  不把组内 `latest_at` 冒充原文时间；证据不足/过期/不可用状态即时提示，旧正文留存时明确标记。
- 轮询：共享单请求；可见时最快 30 秒一次；自动重试不早于上次请求加 30 秒且不早于 `Retry-After`，
  手动重试尊重限流等待；隐藏暂停；仅新增可读正文进入待确认版本，模块失效/过期/采集状态立即提示。
- 无障碍：跳过正文链接、可见焦点、44px 手机触控目标、减少动效、320px 无横向溢出；颜色对比度由单元测试检查。

## 已知范围（Batch 03）

- 正式 API 构建读取同源 `GET /api/v1/home`，不包含后端、生产数据库或生产配置；接口契约见
  [`docs/home-api.md`](../docs/home-api.md) 与 `contracts/`。
- mock 模式的事件详情仍使用合成演示数据，不是真实雷达 API；正式 API 构建将事件入口链接到既有公开事件站点。
- 部署样例与灰度 Compose 覆盖只用于隔离环境演示，不代表生产部署已经执行；不得直接套用到生产。
- 私有 feed URL、账号凭据与生产配置未进入本目录。合成截图仅作内部审核附件，不随源码提交宿主证据。
