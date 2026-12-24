import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, expect, it, vi } from "vitest"
import { createRouter, createWebHistory, type Router } from "vue-router"
import EventsPage from "../../src/pages/EventsPage.vue"

const A = "11111111-1111-4111-8111-111111111111"
const B = "22222222-2222-4222-8222-222222222222"

const listEvent = (eventId: string, title: string, hasStocks: boolean) => ({
  event_id: eventId, title, event_type: "事件", direction: "利好", priority: 8.5,
  priority_label: "8.5", occurred_at: "2026-12-23T00:00:00+08:00",
  occurred_at_label: "12月23日", has_stocks: hasStocks, source_count: 1,
  stocks: hasStocks ? [{ name: "示例公司", exchange: "SH", ticker: "600000", relation_type: "direct",
    relation_label: "直接影响", direction: "利好", confidence: 0.9, relevance: 0.9 }] : [],
})
const detailEvent = (canonical: string, hasStocks: boolean) => ({
  event: listEvent(canonical, `事件-${canonical.slice(0, 4)}`, hasStocks),
  canonical_event_id: canonical, requested_event_id: canonical, canonicalized: false,
  summary: "摘要", sources: [], sources_truncated: false, stocks: [], outcomes: [],
  outcomes_truncated: false, outcome_contract_state: "", outcome_contract_note: "",
  similar: { items: [], truncated: false, disclaimer: "仅供回顾" },
})

let calls: string[] = []
let active: ReturnType<typeof mount> | null = null
let resume!: () => void

function installFetch() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    calls.push(url)
    const parsed = new URL(url, "http://127.0.0.1")
    if (parsed.searchParams.has("event_id")) {
      const requested = parsed.searchParams.get("event_id") || A
      const payload = {
        schema_version: 1, scope: "all", events: [listEvent(A, "甲", false)],
        pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false },
        filters: { has_stocks: false }, tab: parsed.searchParams.get("tab") || "overview",
        selected_event_id: requested, read_at: "2026-12-23T00:00:00+08:00",
        detail: detailEvent(requested, requested === B),
      }
      return { ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload) } as Response
    }
    const filtered = parsed.searchParams.get("has_stocks") === "1"
    if (filtered) await new Promise<void>((resolve) => { resume = resolve })
    const payload = {
      schema_version: 1, scope: "all",
      events: filtered ? [listEvent(B, "乙", true)] : [listEvent(A, "甲", false), listEvent(B, "乙", true)],
      pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false },
      filters: { has_stocks: filtered }, read_at: "2026-12-23T00:00:00+08:00",
    }
    return { ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload) } as Response
  }))
}

async function settle() {
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 5))
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 5))
  await flushPromises()
}

async function mountAt(path: string, desktop = true): Promise<Router> {
  window.matchMedia = ((query: string) => ({
    matches: desktop ? query.includes("min-width: 1024px") : false,
    media: query, onchange: null,
    addListener: () => {}, removeListener: () => {},
    addEventListener: () => {}, removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  window.history.replaceState(null, "", path)
  const router = createRouter({
    history: createWebHistory(),
    routes: [{ path: "/", component: { template: "<div>today</div>" } }, { path: "/events", component: EventsPage }],
  })
  await router.push(path)
  await router.isReady()
  active = mount(EventsPage, { global: { plugins: [router] } })
  await settle()
  return router
}

afterEach(() => {
  active?.unmount()
  active = null
  calls = []
  vi.unstubAllGlobals()
})

it("waits for the filtered list before desktop auto-selection", async () => {
  installFetch()
  const router = await mountAt("/events")
  expect(router.currentRoute.value.query.id).toBe(A)
  const nav: string[] = []
  router.beforeEach((to) => { nav.push(to.fullPath); return nav.length <= 10 })
  calls = []
  await active!.get("button[aria-pressed]").trigger("click")
  await settle()
  expect(nav.filter((path) => path.includes(A))).toHaveLength(0)
  expect(nav).toHaveLength(1)
  resume()
  await settle()
  const details = calls.filter((call) => call.includes("event_id="))
  expect(details.filter((call) => call.includes(A))).toHaveLength(0)
  expect(details).toHaveLength(1)
  expect(router.currentRoute.value.query.id).toBe(B)
})
