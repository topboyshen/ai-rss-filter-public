import { describe, expect, it } from "vitest"
import {
  buildExternalEventDetailUrl,
  buildExternalEventsListUrl,
  buildExternalEventsTodayUrl,
  normalizeEventsRouteQuery,
  resolveEventsRootUrl,
} from "@/lib/events"

const EVENT_ID = "11111111-1111-4111-8111-111111111111"

describe("external public event URLs", () => {
  it("builds old public radar links without rewriting daily/weekly routes", () => {
    const origin = "https://events.example.invalid/"
    expect(resolveEventsRootUrl(origin)).toBe("https://events.example.invalid")
    expect(buildExternalEventsListUrl(origin)).toBe("https://events.example.invalid/dashboard/events")
    expect(buildExternalEventsTodayUrl(origin)).toBe("https://events.example.invalid/dashboard/events/today")
    expect(buildExternalEventDetailUrl(origin, EVENT_ID))
      .toBe(`https://events.example.invalid/dashboard/events?event_id=${EVENT_ID}&tab=overview#event-detail`)
    expect(buildExternalEventDetailUrl(`${origin}dashboard/events`, EVENT_ID, "reaction"))
      .toBe(`https://events.example.invalid/dashboard/events?event_id=${EVENT_ID}&tab=reaction#event-detail`)
    expect(buildExternalEventDetailUrl(origin, EVENT_ID, "other"))
      .toBe(`https://events.example.invalid/dashboard/events?event_id=${EVENT_ID}&tab=overview#event-detail`)
  })

  it("uses a structured configured URL and ignores query or fragment suffixes", () => {
    expect(resolveEventsRootUrl("https://events.example.invalid/?utm=1#frag"))
      .toBe("https://events.example.invalid")
    expect(buildExternalEventsListUrl("https://events.example.invalid/base/?x=1#top"))
      .toBe("https://events.example.invalid/base/dashboard/events")
    expect(buildExternalEventDetailUrl("https://events.example.invalid/dashboard/events?x=1#y", EVENT_ID))
      .toBe(`https://events.example.invalid/dashboard/events?event_id=${EVENT_ID}&tab=overview#event-detail`)
    expect(resolveEventsRootUrl("https://user:pass@events.example.invalid")).toBeNull()
  })

  it("rejects invalid ids, multiple ids and unknown query parameters", () => {
    expect(buildExternalEventDetailUrl("https://events.example.invalid", "abc")).toBeNull()
    expect(buildExternalEventDetailUrl("https://events.example.invalid", null)).toBeNull()
    expect(buildExternalEventDetailUrl("https://events.example.invalid", "")).toBeNull()
    expect(buildExternalEventsListUrl("javascript:alert(1)")).toBeNull()
    expect(normalizeEventsRouteQuery({ id: [EVENT_ID], tab: "reaction", extra: "x" })).toEqual({})
    expect(normalizeEventsRouteQuery({ id: "abc", tab: "reaction" })).toEqual({})
    expect(normalizeEventsRouteQuery({ id: EVENT_ID, tab: "reaction", extra: "x" }))
      .toEqual({ id: EVENT_ID, tab: "reaction" })
    expect(normalizeEventsRouteQuery({ id: EVENT_ID, tab: "bad", extra: "x" }))
      .toEqual({ id: EVENT_ID })
    expect(normalizeEventsRouteQuery({ extra: "x" })).toEqual({})
  })
})
