# AI Filter 公开阅读端

这是基于 Vue 3、TypeScript、Vite、Vue Router 和 Tailwind CSS 的独立阅读站。
本地体验可在 `frontend/` 下运行 `npm ci` 和 `npm run dev`，打开 `http://127.0.0.1:5173/` 查看合成数据。
如需接入真实服务，请使用 `npm run build:api` 并参考[同源代理与部署样例](../deploy/frontend/README.md)。

| 页面 | 站内路径 | 正式构建使用的同源只读接口 |
|---|---|---|
| 今日、快讯 | `/`、`/news` | `GET /api/v1/home` |
| 事件列表与详情 | `/events` | `GET /api/v1/radar` |
| 研究 | `/research` | `GET /api/v1/reports/daily`、`GET /api/v1/reports/weekly` |
| 模型质量 | `/quality` | `GET /api/v1/quality` |

以上路径相对于站点挂载点。挂载在 `/reading/` 时，事件页为 `/reading/events`，接口仍从 `/api/v1/` 访问。
入口见[路由表](src/router/index.ts)、[首页客户端](src/api/homeClient.ts)和[事件、研究与质量客户端](src/api/reading.ts)。
首页契约见[接口说明](../docs/home-api.md)与 [JSON Schema](contracts/home.v1.schema.json)。

## 环境与版本

- CI 与容器构建使用 Node `22.22.3`，本地可用 `nvm use` 切换到 [`.nvmrc`](.nvmrc) 中的版本。
- 本地开发需 Node `>=22.22.2 <23` 和 npm `>=10.9.0 <11`。推荐使用 npm `10.9.8`。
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
npx playwright install chromium firefox webkit   # 首次运行浏览器测试前安装
npm run smoke:release         # 真实 dist-api 浏览器冒烟（合成同源 API/config）
npm run build                 # mock 构建 -> dist-mock，用于桌面和手机回归
npm run test:e2e
npm run preview                                  # dist-mock: http://127.0.0.1:4173
```

[Vite 配置](vite.config.ts)依据构建模式选择数据源。通常可以留空 `VITE_DATA_SOURCE`。
该变量仅用于校验，与构建模式冲突时会报错。

- `npm run build:api` 指定 `--mode api`，保留站内事件、研究和质量页，移除模拟数据与样稿组件。
  `npm run smoke:release` 使用 Chromium 和合成接口验证 `dist-api/`。
- `npm run build` 使用合成数据，`npm run test:e2e` 和 `npm run preview` 读取 `dist-mock/`。

两种构建的输出互不覆盖。各自的 `build-info.json` 记录模式、数据源、提交、分支、Node 版本、
依赖锁文件摘要、产物清单和聚合摘要。可替换的 `config.js` 单独管理。

## 目录

```text
frontend/
  contracts/            首页 v1 JSON Schema、说明与示例
  src/
    api/                契约类型、运行时校验、HTTP 客户端、合成数据源
    components/         展示组件（页头、简报、事件变化、原文对话框等）
    composables/        共享首页数据流、主题、路由位置记忆、事件详情加载
    lib/                格式化、筛选、状态文案、公开配置、事件路由参数
    pages/              今日 / 快讯 / 事件 / 研究 / 模型质量 / 404
    router/             路由表
    styles/main.css     Tailwind 4 入口与浅色/深色语义变量
    stubs/              正式构建使用的无操作/空数据桩
  public/config.js      同源运行时配置默认文件（部署时可覆盖）
  tests/unit/           Vitest：契约、筛选、轮询、竞态、对比度、外部链接等
  tests/e2e/            Playwright：桌面与手机阅读流程、异常、布局
  tests/fixtures/home/  合成契约正反例 JSON
  scripts/              构建信息、首屏体积、正式构建检查、发布包浏览器冒烟
```

## 合成数据与模拟场景

本地开发和 mock 构建使用 `src/api/synthetic/` 中的虚构示例。
顶部「交互样稿」状态栏只在 mock 模式显示，可切换以下场景。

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

## 运行时配置

- `window.__AI_FILTER_CONFIG__.footerLinks`：`[{ label, href }]`，用于保留现有项目主页与备案链接，位于文档流末尾。
  链接只接受 `http(s)`，且不包含凭据；无配置时不渲染占位链接。
- `/config.js` 是同源外部脚本，在 `index.html` 中先于主题初始化加载；默认文件不包含任何地址或密钥。
  发布后替换规则见[部署样例](../deploy/frontend/README.md)。只填写公开信息，勿放入私有订阅地址或凭据。

## 关键行为

- 主题：浅色默认；切换后写入本机 `localStorage("ai-filter-theme")`，首帧前由 `/theme-init.js` 应用。
- 快讯筛选：来源与最低分取交集；排序不改变入选集合；清空恢复服务端原序；地址栏只保留白名单参数，
  重复、数组、空值与未知参数在数据到达前即清理；列表逐条显示服务端 `section` 分组。
- 今日页沿用服务端顺序与四组 `section`。头条遇到完整的长括号标题和后续导语时分行排版，原文操作仍使用完整标题。
- 手机可以直接跳到更多新闻、简报或事件变化。简报每个主题默认展示首篇报道与来源说明，其余报道可逐个主题展开。
- 事件：桌面 35:65 双栏；手机列表 → 独立详情；标签切换使用 `replace` 不堆积历史；迟到的 A 响应不会覆盖 B；
  返回时恢复筛选、滚动位置与焦点；从列表进入详情时返回使用历史回退，直接打开详情时用替换返回列表。
- 事件变化：优先显示后端 `block_label` 分类；保留 `background_note`；证据来源与 `observed_at` 单独展示，
  不把组内 `latest_at` 冒充原文时间；证据不足/过期/不可用状态即时提示，旧正文留存时明确标记。
- 轮询：共享单请求；可见时最快 30 秒一次；自动重试不早于上次请求加 30 秒且不早于 `Retry-After`，
  手动重试尊重限流等待；隐藏暂停；仅新增可读正文进入待确认版本，模块失效/过期/采集状态立即提示。
- 无障碍：跳过正文链接、可见焦点、44px 手机触控目标、减少动效、320px 无横向溢出；颜色对比度由单元测试检查。
