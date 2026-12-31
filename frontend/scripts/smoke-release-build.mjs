// Browser smoke test for the real API-only release artifact (dist-api).
// Uses only synthetic same-origin responses; no production data or credentials.
import { createServer } from "node:http"
import { createReadStream, existsSync, readFileSync, statSync } from "node:fs"
import { extname, join, resolve } from "node:path"
import { chromium } from "@playwright/test"

const root = resolve(import.meta.dirname, "..")
const dist = join(root, "dist-api")
const fixtures = join(root, "tests/fixtures/home")
const readyBody = JSON.parse(readFileSync(join(fixtures, "backend-home-ready.json"), "utf8"))
const unavailableBody = JSON.parse(readFileSync(join(fixtures, "unavailable-503.json"), "utf8"))
const EVENT_ID = "11111111-1111-4111-8111-111111111111"

if (!existsSync(join(dist, "index.html")) || !existsSync(join(dist, "config.js"))) {
  console.error("dist-api is missing; run npm run build:api first")
  process.exit(1)
}
const buildInfo = JSON.parse(readFileSync(join(dist, "build-info.json"), "utf8"))
if (buildInfo.data_source !== "api" || buildInfo.mode !== "api") {
  console.error("dist-api build-info does not describe the api build")
  process.exit(1)
}

const state = { config: "configured", api: "ready", quality: "ready" }
const contentTypes = {
  ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json; charset=utf-8",
}

function sendJson(response, status, body, headers = {}) {
  response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", ...headers })
  response.end(JSON.stringify(body))
}

function safeFile(pathname) {
  const candidate = resolve(dist, `.${pathname}`)
  return candidate.startsWith(dist + "/") ? candidate : null
}

const eventSummary = {
  event_id: EVENT_ID, title: "示例公司披露储能项目进展", event_type: "项目进展", direction: "利多",
  priority: 8.2, priority_label: "8.2", occurred_at: "2026-12-22T06:00:00+08:00",
  occurred_at_label: "2026-12-22 06:00", has_stocks: true, source_count: 1,
  stocks: [{ name: "示例公司", exchange: "SSE", ticker: "600000", relation_type: "direct", relation_label: "直接影响", direction: "看多", confidence: 0.7, relevance: 0.9 }],
}
const radarDetail = {
  event: eventSummary, canonical_event_id: EVENT_ID, requested_event_id: EVENT_ID, canonicalized: false,
  summary: "公开进展摘要", sources_truncated: false,
  sources: [{ publisher: "示例媒体", url: "https://example.com/evidence", claim_text: "来源声明", excerpt: "公开摘录", stance: "supports", stance_label: "支持", observed_at: "2026-12-22T06:00:00+08:00", observed_at_label: "2026-12-22 06:00", announcement_at_label: "发布时间 2026-12-22 06:00", observation_count: 1, has_stance_conflict: false }],
  stocks: [{ name: "示例公司", exchange: "SSE", ticker: "600000", industry: "示例行业", best_relevance: 0.9, best_confidence: 0.7, has_direction_conflict: false, relations: [{ relation_type: "direct", relation_label: "直接影响", direction: "看多", expected_gap: 2.0, confidence: 0.7, relevance: 0.9, name_evidence: true, evidence: [{ publisher: "示例媒体", url: "https://example.com/evidence", claim_text: "来源声明", excerpt: "公开摘录", stance: "supports", stance_label: "支持", observed_at: "2026-12-22T06:00:00+08:00", observed_at_label: "2026-12-22 06:00", announcement_at_label: "发布时间 2026-12-22 06:00", observation_count: 1, has_stance_conflict: false }] }] }],
  outcomes: [{ horizon: "T+1", security: { name: "示例公司", exchange: "SSE", ticker: "600000" }, relation_type: "direct", mapping_direction: "看多", gross_return: 0.0123, benchmark_return: 0.003, excess_return: 0.0093, mfe: 0.02, mae: -0.01, direction_hit: true, data_quality: 1, data_status: "complete_close_only", tradability_status: "trading", suspension_status: "trading", limit_status: "not_at_limit", sample_size: 10, independent_trading_days: 10, direction_hit_rate: 0.6, confidence_interval_low: 0.3, confidence_interval_high: 0.8, sample_sufficient: false }],
  outcomes_truncated: false, outcome_contract_state: "complete_close_only", outcome_contract_note: "公开口径说明",
  similar: { items: [{ event_id: "22222222-2222-4222-8222-222222222222", title: "历史相似事件", event_type: "项目进展", direction: "利多", priority: 7.1, occurred_at: null, occurred_at_label: "2026-11-01 10:00", similarity: 0.8, method: "title", common_securities: ["示例公司"] }], truncated: false, disclaimer: "相似性仅供回顾，不预测本次结果。" },
}
const dailyReport = {
  schema_version: 1, report_type: "daily", date: "2026-12-22", prev_date: null, next_date: null, min_date: "2026-10-01", max_date: "2026-12-22", is_today: false,
  cutoff: null, cutoff_label: "截止 2026-12-22 15:00", generated_at: null, generated_at_label: "生成于 2026-12-22 15:05",
  data_state: "ok", data_state_label: "", freshness: { latest_label: "12-22 14:00", age_label: "1 小时", stale: false },
  partial: false, is_historical: true, historical_note: "历史还原说明", coverage_label: "公开评分路径覆盖", notes: ["每个事件只归入一个板块。"],
  evidence_count: 3, event_group_count: 2, duplicate_groups_folded: 0, repeat_event_count: 0, display_min_priority: 6,
  pagination_block: null, pagination_notice: "固定快照不存在。",
  blocks: [{ key: "new", label: "新增", total: 1, hidden_low_priority: 0, hidden_overflow: 0, empty_label: "", pagination: { page: 1, page_count: 1, eligible_total: 1, start_index: 1, end_index: 1 }, entries: [{ block: "new", correction_kind: "", event_id: EVENT_ID, title: "示例公司披露储能项目进展", event_type: "项目进展", priority: 8.2, priority_label: "8.2", change: "新增变化", previous: null, earliest: null, sources: [{ publisher: "示例媒体", url: "https://example.com/evidence", claim_text: "来源声明", stance: "supports", correction_kind: "", same_link_previous: "", published_label: "发布 2026-12-22 06:00", observed_label: "入库 2026-12-22 06:00" }], sources_more: 0, report_count: 1, merged_group_count: 1, uncertainties: [], next_check: "下次核对", latest_at: null, companies: ["示例公司"], rule_association_count: 0 }] }],
}
const qualityBody = {
  schema_version: 1, state: "ready", generated_at: "2026-12-23T00:00:00Z", published_at: "2026-12-23T00:00:00Z",
  strategy_version: "score-test", mapping_version: "map-test",
  overview: { available: true, hours: 24, strategy_version: "score-test", observed_at: "2026-12-23T00:00:00Z", transport_attempts: 10, transport_succeeded: 8, transport_failed: 2, validation_attempts: 7, final_paths: { llm: 3, stage2: 1 } },
  explanation_quality: { status: "not_evaluated", label: "尚未评估", note: "未接入人工核对。" },
  score_backtest: { requested_days: 90, actual_start_date: "2026-09-24", actual_end_date: "2026-12-20", actual_window_days: 88, deduped_samples: 42, raw_samples: 50, unique_signal_days: 18, proxy_coverage: 85.7, theme_mapping_coverage: 90, theme_unknown_samples: 4, min_statistical_samples: 30, min_independent_result_days: 30, history_status: "ready", optimization: { stage: "insufficient", stage_label: "调参样本待积累", recommendation: "保持现行" }, buckets: [{ bucket: "8.0-8.9", samples: 12, avg_score: 8.4 }], theme_win_rates: {} },
  mapping_validation: { status: "collecting", status_label: "数据积累中", selected_signals: 12, formal_pairs: 10, directional_pairs: 9, evidence_coverage: 77.8, formal_mapping_coverage: 83.3, unique_events: 8, unique_securities: 7, min_mapping_samples: 200, min_independent_events: 20, min_independent_result_days: 30, min_securities: 30, optimization: { stage: "insufficient", stage_label: "样本不足", recommendation: "保持现行" }, horizons: [], relation_rows: [], historical_contracts: [] },
}

const server = createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1")
  const originalPathname = url.pathname
  let pathname = originalPathname
  let publicReadingMount = false
  if (pathname === "/reading" || pathname.startsWith("/reading/")) {
    publicReadingMount = true
    if (pathname === "/reading") { response.writeHead(308, { Location: "/reading/" }); response.end(); return }
    pathname = pathname.slice("/reading".length) || "/"
  }
  if (request.method !== "GET" && request.method !== "HEAD") {
    response.writeHead(405); response.end(); return
  }
  if (pathname === "/api/v1/home") {
    if (url.search) { sendJson(response, 400, { error: "unexpected_query" }); return }
    if (state.api === "unavailable") { sendJson(response, 503, unavailableBody, { "Retry-After": "30" }); return }
    sendJson(response, 200, readyBody, { "Cache-Control": "public, max-age=1", ETag: "\"smoke-ready\"" }); return
  }
  if (pathname === "/api/v1/radar") {
    const eventId = url.searchParams.get("event_id")
    const scope = url.searchParams.get("scope") === "mapped" ? "mapped" : "all"
    if (eventId) {
      const detail = eventId === EVENT_ID ? radarDetail : null
      if (!detail) { sendJson(response, 404, { error: "event_not_found", status: 404 }); return }
      sendJson(response, 200, { schema_version: 1, scope, events: [eventSummary], pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false }, filters: { has_stocks: false }, tab: url.searchParams.get("tab") === "reaction" ? "reaction" : url.searchParams.get("tab") === "similar" ? "similar" : "overview", selected_event_id: EVENT_ID, read_at: "2026-12-23T00:00:00+08:00", detail })
      return
    }
    sendJson(response, 200, { schema_version: 1, scope, events: [eventSummary], pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false }, filters: { has_stocks: url.searchParams.get("has_stocks") === "1", min_priority: scope === "mapped" ? 6 : undefined }, read_at: "2026-12-23T00:00:00+08:00" })
    return
  }
  if (pathname === "/api/v1/reports/daily") { sendJson(response, 200, dailyReport); return }
  if (pathname === "/api/v1/reports/weekly") {
    sendJson(response, 200, { ...dailyReport, report_type: "weekly", week: "2026-12-21", start_date: "2026-12-21", end_date: "2026-12-27", prev_week: "2026-12-14", next_week: null, min_week: "2026-10-06", max_week: "2026-12-21", is_current_week: true, coverage_complete: false, coverage_days: [{ date: "2026-12-21", has_evidence: true, partial: false, evidence_count: 3 }], missing_dates: [], highlights: [], highlights_label: "本周关注条目", date: undefined, prev_date: undefined, next_date: undefined, min_date: undefined, max_date: undefined, is_today: undefined })
    return
  }
  if (pathname === "/api/v1/quality") {
    if (state.quality === "unavailable") { sendJson(response, 503, { error: "model_quality_unavailable", status: 503 }); return }
    sendJson(response, 200, qualityBody); return
  }
  if (pathname === "/api/" || pathname.startsWith("/api/") || pathname.startsWith("/dashboard")) {
    sendJson(response, 404, { error: "not_found" }); return
  }
  if (pathname === "/config.js") {
    const body = state.config === "configured"
      ? `window.__AI_FILTER_CONFIG__ = ${JSON.stringify({ footerLinks: [{ label: "备案样例", href: "https://beian.example.invalid/record" }] })};\n`
      : "window.__AI_FILTER_CONFIG__ = {};\n"
    response.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" }); response.end(body); return
  }
  let file
  if (pathname === "/" || /^\/(?:news|events|research|quality)\/?$/.test(pathname)) {
    if (publicReadingMount) {
      const entry = readFileSync(join(dist, "index.html"), "utf8").replace("<head>", '<head>\n    <base href="/reading/">')
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" })
      if (request.method === "HEAD") response.end(); else response.end(entry)
      return
    }
    file = join(dist, "index.html")
  } else {
    const candidate = safeFile(pathname)
    if (!candidate || !existsSync(candidate) || !statSync(candidate).isFile()) { response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" }); response.end("not found"); return }
    file = candidate
  }
  response.writeHead(200, { "Content-Type": contentTypes[extname(file)] || "application/octet-stream", "Cache-Control": file.includes("/assets/") ? "public, max-age=31536000, immutable" : "no-store" })
  if (request.method === "HEAD") response.end(); else createReadStream(file).pipe(response)
})

const checks = []
function assert(condition, message) {
  if (!condition) throw new Error(message)
  checks.push(message)
}

await new Promise((ready) => server.listen(0, "127.0.0.1", ready))
const port = server.address().port
const base = `http://127.0.0.1:${port}`
let browser
try {
  browser = await chromium.launch({ headless: true })
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })

  state.config = "configured"; state.api = "ready"; state.quality = "ready"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert((await page.locator("#lead-link").getAttribute("href")) === `/events?id=${EVENT_ID}&tab=overview`, "configured homepage links headline to in-app event detail")
  assert((await page.getByTestId("nav-events").getAttribute("href")) === "/events", "nav events is in-app")
  assert((await page.getByTestId("nav-research").getAttribute("href")) === "/research", "nav research is in-app")
  assert((await page.getByTestId("nav-quality").getAttribute("href")) === "/quality", "nav quality is in-app")
  assert((await page.textContent("body"))?.includes("储能项目进展"), "configured homepage renders briefing theme")
  assert((await page.getByTestId("footer").textContent())?.includes("备案样例"), "configured footer keeps runtime filing link")

  await page.goto(`${base}/reading/events?scope=mapped`, { waitUntil: "networkidle" })
  await page.getByTestId("event-list").waitFor()
  assert((await page.getByTestId("event-list").textContent())?.includes("示例公司披露储能项目进展"), "public /reading/ mount loads lazy events page and its CSS")
  assert((await page.getByTestId("nav-research").getAttribute("href")) === "/reading/research", "public /reading/ mount keeps links under its base")
  await page.goto(`${base}/reading/`, { waitUntil: "networkidle" })
  await page.locator("#lead-link").click()
  await page.getByTestId("tab-overview").waitFor()
  assert((await page.locator("#event-back").getAttribute("href")) === "/reading/", "event return link also targets the mounted home in a new tab")
  await page.locator("#event-back").click()
  await page.locator("#lead-link").waitFor()
  assert(page.url() === `${base}/reading/`, "event return action restores the mounted home")
  await page.goto(`${base}/reading/quality`, { waitUntil: "networkidle" })
  await page.getByTestId("quality-state").waitFor()
  assert((await page.textContent("body"))?.includes("处理概览"), "public /reading/ mount loads lazy quality page")

  await page.goto(`${base}/news`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("filter-counts").textContent())?.includes("本版入选 1 条"), "configured news page renders backend news")

  await page.goto(`${base}/events?scope=mapped`, { waitUntil: "networkidle" })
  await page.getByTestId("event-list").waitFor()
  assert((await page.getByTestId("event-list").textContent())?.includes("示例公司披露储能项目进展"), "mapped events page renders API list")
  assert((await page.getByTestId("scope-mapped").getAttribute("href")) === "/events?scope=mapped", "mapped scope selector is enum-only")
  await page.goto(`${base}/events?id=${EVENT_ID}&tab=reaction`, { waitUntil: "networkidle" })
  await page.getByTestId("tab-reaction").waitFor()
  assert((await page.getByTestId("tab-reaction").textContent())?.includes("毛收益"), "event detail reaction tab renders outcomes")
  await page.goto(`${base}/events?id=abc&tab=reaction&extra=1`, { waitUntil: "networkidle" })
  await page.waitForFunction((id) => window.location.pathname === "/events" && window.location.search === `?id=${id}&tab=overview`, EVENT_ID)
  assert(true, "invalid events query is cleaned and desktop selects canonical first event")

  await page.goto(`${base}/research`, { waitUntil: "networkidle" })
  await page.getByTestId("block-new").waitFor()
  assert((await page.textContent("body"))?.includes("新增变化"), "research daily report renders API content")
  await page.getByTestId("research-weekly").click()
  await page.getByTestId("weekly-coverage").waitFor()
  assert((await page.textContent("body"))?.includes("逐日覆盖"), "research weekly report renders coverage")

  await page.goto(`${base}/quality`, { waitUntil: "networkidle" })
  await page.getByTestId("quality-state").waitFor()
  assert((await page.getByTestId("quality-state").textContent())?.includes("当前有效"), "quality page renders ready state")
  assert((await page.getByTestId("quality-research").getAttribute("open")) === null, "quality research section starts collapsed")
  assert((await page.textContent("body"))?.includes("处理概览"), "quality page renders overview")
  state.quality = "unavailable"
  await page.goto(`${base}/quality`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("quality-unavailable").textContent())?.includes("暂不可用"), "quality outage shows clear unavailable state")

  state.config = "unconfigured"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert((await page.getByTestId("footer").textContent())?.includes("备案样例") === false, "unconfigured footer hides absent filing links")

  state.api = "unavailable"; state.quality = "ready"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("initial-state").textContent())?.includes("本版内容暂时不可用"), "503 all-unavailable response shows initial unavailable state")
  assert(await page.getByTestId("initial-retry").isVisible(), "503 state exposes retry action")
  state.api = "ready"
  await page.reload({ waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert((await page.getByTestId("edition-stamp").textContent())?.length > 0, "200 response recovers homepage")

  console.log(JSON.stringify({ ok: true, artifact_digest: buildInfo.artifact_digest, data_source: buildInfo.data_source, checks }))
} finally {
  if (browser) await browser.close()
  await new Promise((closed) => server.close(closed))
}
