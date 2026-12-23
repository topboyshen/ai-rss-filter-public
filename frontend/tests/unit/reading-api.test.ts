import { afterEach, describe, expect, it, vi } from "vitest"
import { fetchDailyReport, fetchQuality, fetchRadarDetail, fetchRadarList, fetchWeeklyReport, ReadingApiError } from "@/api/reading"

const EVENT_ID = "11111111-1111-4111-8111-111111111111"

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } })
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe("read-only public reading API client", () => {
  it("uses same-origin GET with credentials omitted and validates radar list/detail", async () => {
    const calls: Array<{ url: string; init: RequestInit }> = []
    vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, init })
      const parsed = new URL(url, "http://localhost")
      if (parsed.searchParams.has("event_id")) {
        return jsonResponse({
          schema_version: 1, scope: "all", events: [], pagination: { limit: 30, next_cursor: null, has_more: false },
          filters: { has_stocks: false }, tab: "overview", selected_event_id: EVENT_ID, read_at: null,
          detail: {
            event: { event_id: EVENT_ID, title: "事件" }, canonical_event_id: EVENT_ID, requested_event_id: EVENT_ID,
            canonicalized: false, summary: "", sources: [], sources_truncated: false, stocks: [], outcomes: [],
            outcomes_truncated: false, outcome_contract_state: "", outcome_contract_note: "",
            similar: { items: [], truncated: false, disclaimer: "" },
          },
        })
      }
      return jsonResponse({
        schema_version: 1, scope: parsed.searchParams.get("scope") === "mapped" ? "mapped" : "all",
        events: [{ event_id: EVENT_ID, title: "事件" }], pagination: { limit: 30, next_cursor: null, has_more: false },
        filters: { has_stocks: true }, read_at: null,
      })
    }))
    const list = await fetchRadarList({ scope: "mapped" })
    expect(list.events[0]!.event_id).toBe(EVENT_ID)
    expect(calls[0]!.url).toBe("/api/v1/radar?scope=mapped&limit=30&has_stocks=1")
    expect(calls[0]!.init.method).toBe("GET")
    expect(calls[0]!.init.credentials).toBe("omit")
    expect(calls[0]!.init.cache).toBe("no-store")
    const all = await fetchRadarList({ scope: "all", hasStocks: true, cursor: "abc_DEF-1" })
    expect(all.events).toHaveLength(1)
    expect(calls[1]!.url).toBe("/api/v1/radar?scope=all&has_stocks=1&cursor=abc_DEF-1&limit=30")
    const detail = await fetchRadarDetail({ eventId: EVENT_ID, tab: "reaction" })
    expect(detail.detail?.event.event_id).toBe(EVENT_ID)
    expect(calls[2]!.url).toBe(`/api/v1/radar?event_id=${EVENT_ID}&tab=reaction`)
  })

  it("maps report/quality API errors to ReadingApiError with retry and invalid response", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ error: "rate_limited" }, 429, { "Retry-After": "5" })))
    await expect(fetchDailyReport({ date: "2026-12-22" })).rejects.toMatchObject({ status: 429, code: "rate_limited", retryAfterSeconds: 5 })
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ schema_version: 1, report_type: "wrong" }, 200)))
    await expect(fetchWeeklyReport({ week: "2026-12-21" })).rejects.toBeInstanceOf(ReadingApiError)
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ error: "model_quality_invalidated" }, 503)))
    await expect(fetchQuality()).rejects.toMatchObject({ status: 503, code: "model_quality_invalidated" })
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({
      schema_version: 1, state: "stale", generated_at: "x", published_at: "x",
      strategy_version: "s", mapping_version: "m", overview: {}, explanation_quality: {}, score_backtest: {}, mapping_validation: {},
    })))
    await expect(fetchQuality()).resolves.toMatchObject({ state: "stale" })
  })

  it("returns network errors without exposing request details", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("offline") }))
    await expect(fetchQuality()).rejects.toMatchObject({ status: 0, code: "network" })
  })
})
