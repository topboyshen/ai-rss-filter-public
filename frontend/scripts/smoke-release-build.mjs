// Browser smoke test for the real API-only release artifact (dist-api).
// Serves the static bundle with a synthetic same-origin /api/v1/home and
// runtime /config.js; no production data or credentials are involved.
import { createServer } from "node:http"
import { createReadStream, existsSync, readFileSync, statSync } from "node:fs"
import { extname, join, resolve } from "node:path"
import { chromium } from "@playwright/test"

const root = resolve(import.meta.dirname, "..")
const dist = join(root, "dist-api")
const fixtures = join(root, "tests/fixtures/home")
const readyBody = JSON.parse(readFileSync(join(fixtures, "backend-home-ready.json"), "utf8"))
const unavailableBody = JSON.parse(readFileSync(join(fixtures, "unavailable-503.json"), "utf8"))

if (!existsSync(join(dist, "index.html")) || !existsSync(join(dist, "config.js"))) {
  console.error("dist-api is missing; run npm run build:api first")
  process.exit(1)
}
const buildInfo = JSON.parse(readFileSync(join(dist, "build-info.json"), "utf8"))
if (buildInfo.data_source !== "api" || buildInfo.mode !== "api") {
  console.error("dist-api build-info does not describe the api build")
  process.exit(1)
}

const state = { config: "configured", api: "ready" }
const contentTypes = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".json": "application/json; charset=utf-8",
  ".ico": "image/x-icon",
  ".png": "image/png",
  ".woff2": "font/woff2",
}

function sendJson(response, status, body, headers = {}) {
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    ...headers,
  })
  response.end(JSON.stringify(body))
}

function safeFile(pathname) {
  const candidate = resolve(dist, `.${pathname}`)
  if (!candidate.startsWith(dist + "/")) return null
  return candidate
}

const server = createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1")
  const pathname = url.pathname
  if (request.method !== "GET" && request.method !== "HEAD") {
    response.writeHead(405)
    response.end()
    return
  }
  if (pathname === "/api/v1/home") {
    if (url.search) {
      sendJson(response, 400, { error: "unexpected_query" }, { "Cache-Control": "no-store" })
      return
    }
    if (state.api === "unavailable") {
      sendJson(response, 503, unavailableBody, { "Retry-After": "30", "Cache-Control": "no-store" })
      return
    }
    sendJson(response, 200, readyBody, {
      "Cache-Control": "public, max-age=1",
      ETag: '"smoke-ready"',
    })
    return
  }
  if (pathname === "/api/" || pathname.startsWith("/api/") || pathname.startsWith("/dashboard")) {
    sendJson(response, 404, { error: "not_found" })
    return
  }
  if (pathname === "/config.js") {
    const body = state.config === "configured"
      ? `window.__AI_FILTER_CONFIG__ = ${JSON.stringify({
          eventsExternalUrl: "https://events.example.invalid",
          researchUrl: "https://research.example.invalid",
          footerLinks: [],
        })};\n`
      : "window.__AI_FILTER_CONFIG__ = {};\n"
    response.writeHead(200, {
      "Content-Type": "application/javascript; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    })
    response.end(body)
    return
  }
  let file
  if (pathname === "/" || /^\/(?:news|events|research)\/?$/.test(pathname)) {
    file = join(dist, "index.html")
  } else {
    const candidate = safeFile(pathname)
    if (!candidate || !existsSync(candidate) || !statSync(candidate).isFile()) {
      response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" })
      response.end("not found")
      return
    }
    file = candidate
  }
  response.writeHead(200, {
    "Content-Type": contentTypes[extname(file)] || "application/octet-stream",
    "Cache-Control": file.includes("/assets/") ? "public, max-age=31536000, immutable" : "no-store",
  })
  if (request.method === "HEAD") response.end()
  else createReadStream(file).pipe(response)
})

const checks = []
function assert(condition, message) {
  if (!condition) throw new Error(message)
  checks.push(message)
}

await new Promise((resolveReady) => server.listen(0, "127.0.0.1", resolveReady))
const port = server.address().port
const base = `http://127.0.0.1:${port}`
let browser
try {
  browser = await chromium.launch({ headless: true })
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })

  // Configured state: homepage, news, events and research entries from dist-api.
  state.config = "configured"
  state.api = "ready"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert((await page.locator("#lead-link").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events?event_id=11111111-1111-4111-8111-111111111111&tab=overview#event-detail",
  "configured homepage links headline to external event detail")
  assert((await page.getByTestId("nav-events-external").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events", "configured nav events link")
  assert((await page.getByTestId("nav-research").getAttribute("href")) ===
    "https://research.example.invalid/", "configured nav research link")
  assert((await page.textContent("body"))?.includes("储能项目进展"), "configured homepage renders briefing theme")
  await page.goto(`${base}/news`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("filter-counts").textContent())?.includes("本版入选 1 条"),
    "configured news page renders backend news")
  await page.goto(`${base}/events`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("external-events-link").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events", "configured events page links public event list")
  await page.goto(`${base}/events?id=11111111-1111-4111-8111-111111111111&tab=reaction&extra=1`, { waitUntil: "networkidle" })
  await page.waitForFunction(() => window.location.search === "?id=11111111-1111-4111-8111-111111111111&tab=reaction")
  assert((await page.getByTestId("external-events-link").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events?event_id=11111111-1111-4111-8111-111111111111&tab=reaction#event-detail",
  "configured events page maps valid event id and tab and cleans unknown params")
  await page.goto(`${base}/events?id=abc&tab=reaction&extra=1`, { waitUntil: "networkidle" })
  await page.waitForFunction(() => window.location.pathname === "/events" && window.location.search === "")
  assert((await page.getByTestId("external-events-link").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events", "invalid event id falls back to configured list")
  await page.goto(
    `${base}/events?id=11111111-1111-4111-8111-111111111111&id=22222222-2222-4222-8222-222222222222&tab=reaction`,
    { waitUntil: "networkidle" },
  )
  await page.waitForFunction(() => window.location.pathname === "/events" && window.location.search === "")
  assert((await page.getByTestId("external-events-link").getAttribute("href")) ===
    "https://events.example.invalid/dashboard/events", "multiple event ids fall back to configured list")
  await page.goto(`${base}/research`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("research-link").getAttribute("href")) ===
    "https://research.example.invalid/", "configured research page links external research entry")

  // Unconfigured state: hide nav/actions and keep clear empty states.
  state.config = "unconfigured"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert(await page.getByTestId("nav-events-external").count() === 0, "unconfigured nav hides events link")
  assert(await page.getByTestId("nav-research").count() === 0, "unconfigured nav hides research link")
  assert((await page.locator("#lead-link").getAttribute("href")) ===
    "https://news.example/Annual%20Report.pdf", "unconfigured headline falls back to original article")
  await page.goto(`${base}/events`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("events-unconfigured").textContent())?.includes("事件入口尚未配置"),
    "unconfigured events page shows empty state")
  await page.goto(`${base}/research`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("research-unconfigured").textContent())?.includes("研究入口尚未配置"),
    "unconfigured research page shows empty state")

  // 503 contract response then recovery to 200.
  state.config = "configured"
  state.api = "unavailable"
  await page.goto(`${base}/`, { waitUntil: "networkidle" })
  assert((await page.getByTestId("initial-state").textContent())?.includes("本版内容暂时不可用"),
    "503 all-unavailable response shows initial unavailable state")
  assert(await page.getByTestId("initial-retry").isVisible(), "503 state exposes retry action")
  assert(await page.getByTestId("edition-stamp").count() === 0, "503 state does not render empty success page")
  state.api = "ready"
  await page.reload({ waitUntil: "networkidle" })
  await page.locator("#lead-link").waitFor()
  assert((await page.getByTestId("edition-stamp").textContent())?.length > 0, "200 response recovers homepage")
  assert((await page.textContent("body"))?.includes("澄川材料披露储能新线试产进度"), "recovered page renders backend news")

  console.log(JSON.stringify({
    ok: true,
    artifact_digest: buildInfo.artifact_digest,
    data_source: buildInfo.data_source,
    checks,
  }))
} finally {
  if (browser) await browser.close()
  await new Promise((resolveClose) => server.close(resolveClose))
}
