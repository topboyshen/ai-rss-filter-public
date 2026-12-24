import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, it, vi } from "vitest"
import { createRouter, createWebHistory, type Router } from "vue-router"
import EventsPage from "../../src/pages/EventsPage.vue"

const A = "11111111-1111-4111-8111-111111111111"
const B = "22222222-2222-4222-8222-222222222222"
const C = "33333333-3333-4333-8333-333333333333"
const ALIAS = "44444444-4444-4444-8444-444444444444"

const listEvent = (eventId: string, title: string) => ({
  event_id: eventId, title, event_type: "事件", direction: "利好", priority: 8.5,
  priority_label: "8.5", occurred_at: "2026-12-23T00:00:00+08:00",
  occurred_at_label: "12月23日", has_stocks: true, source_count: 1,
  stocks: [{ name: "示例公司", exchange: "SH", ticker: "600000", relation_type: "direct",
    relation_label: "直接影响", direction: "利好", confidence: 0.9, relevance: 0.9 }],
})
const detailEvent = (canonical: string) => ({
  event: listEvent(canonical, `事件-${canonical.slice(0, 4)}`),
  canonical_event_id: canonical, requested_event_id: canonical, canonicalized: false,
  summary: "摘要", sources: [], sources_truncated: false, stocks: [], outcomes: [],
  outcomes_truncated: false, outcome_contract_state: "", outcome_contract_note: "",
  similar: { items: [], truncated: false, disclaimer: "仅供回顾" },
})

let calls: string[] = []
let active: ReturnType<typeof mount> | null = null

function installFetch() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    calls.push(url)
    const parsed = new URL(url, "http://127.0.0.1")
    if (parsed.searchParams.has("event_id")) {
      const requested = parsed.searchParams.get("event_id") || A
      const canonical = requested === ALIAS ? C : requested
      const payload = {
        schema_version: 1, scope: "all", events: [listEvent(A, "甲")],
        pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false },
        filters: { has_stocks: false }, tab: parsed.searchParams.get("tab") || "overview",
        selected_event_id: canonical, read_at: "2026-12-23T00:00:00+08:00",
        detail: { ...detailEvent(canonical), canonicalized: canonical !== requested },
      }
      return { ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload) } as Response
    }
    const mapped = parsed.searchParams.get("scope") === "mapped"
    const payload = {
      schema_version: 1, scope: mapped ? "mapped" : "all",
      events: mapped ? [listEvent(A, "甲")] : [listEvent(A, "甲"), listEvent(B, "乙")],
      pagination: { limit: 30, cursor: "", next_cursor: null, has_more: false },
      filters: mapped ? { has_stocks: true, min_priority: 6 } : { has_stocks: parsed.searchParams.get("has_stocks") === "1" },
      read_at: "2026-12-23T00:00:00+08:00",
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

async function mountAt(path: string, desktop = false): Promise<Router> {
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
    routes: [
      { path: "/", name: "today", component: { template: "<div>today</div>" } },
      { path: "/events", name: "events", component: EventsPage },
    ],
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

describe("EventsPage request canonicalization and reuse", () => {
  it.each([
    ["/events?scope=mapped&cursor=abc123", "/events?scope=mapped", "scope=mapped&limit=30&has_stocks=1"],
    ["/events?scope=mapped&stocks=1", "/events?scope=mapped", "scope=mapped&limit=30&has_stocks=1"],
    ["/events?cursor=abc!", "/events", "scope=all&has_stocks=0&limit=30"],
  ])("issues one canonical list request for %s", async (path, expectedPath, expectedQuery) => {
    installFetch()
    const router = await mountAt(path, false)
    const listCalls = calls.filter((url) => !url.includes("event_id="))
    expect(router.currentRoute.value.fullPath).toBe(expectedPath)
    expect(listCalls).toHaveLength(1)
    expect(listCalls[0]).toContain(`/api/v1/radar?${expectedQuery}`)
  })

  it("reuses the canonical detail response without a second event_id request", async () => {
    installFetch()
    const router = await mountAt(`/events?id=${ALIAS}&tab=overview`, false)
    await settle()
    const detailCalls = calls.filter((url) => url.includes("event_id="))
    expect(detailCalls).toHaveLength(1)
    expect(detailCalls[0]).toContain(`event_id=${ALIAS}`)
    expect(router.currentRoute.value.query.id).toBe(C)
    expect(active?.text()).toContain("事件-3333")
  })

  it("requests one detail response per tab change", async () => {
    installFetch()
    const router = await mountAt(`/events?id=${A}&tab=overview`, false)
    calls = []
    await router.replace(`/events?id=${A}&tab=reaction`)
    await settle()
    const detailCalls = calls.filter((url) => url.includes("event_id="))
    expect(detailCalls).toHaveLength(1)
    expect(detailCalls[0]).toContain("tab=reaction")
  })
})
