import { describe, expect, it } from "vitest"
import {
  buildExternalEventDetailUrl,
  buildExternalEventsListUrl,
  buildExternalEventsTodayUrl,
  resolveEventsRootUrl,
} from "@/lib/events"

describe("external public event URLs", () => {
  it("builds old public radar links without rewriting daily/weekly routes", () => {
    const origin = "https://events.example.invalid/"
    expect(resolveEventsRootUrl(origin)).toBe("https://events.example.invalid")
    expect(buildExternalEventsListUrl(origin)).toBe("https://events.example.invalid/dashboard/events")
    expect(buildExternalEventsTodayUrl(origin)).toBe("https://events.example.invalid/dashboard/events/today")
    expect(buildExternalEventDetailUrl(origin, "11111111-1111-4111-8111-111111111111"))
      .toBe("https://events.example.invalid/dashboard/events?event_id=11111111-1111-4111-8111-111111111111&tab=overview#event-detail")
    expect(buildExternalEventDetailUrl(`${origin}dashboard/events`, "abc", "reaction"))
      .toBe("https://events.example.invalid/dashboard/events?event_id=abc&tab=reaction#event-detail")
    expect(buildExternalEventDetailUrl(origin, "abc", "other"))
      .toBe("https://events.example.invalid/dashboard/events?event_id=abc&tab=overview#event-detail")
  })

  it("hides unconfigured or unsafe entries and missing event ids", () => {
    expect(buildExternalEventsListUrl(null)).toBeNull()
    expect(buildExternalEventsListUrl("javascript:alert(1)")).toBeNull()
    expect(buildExternalEventDetailUrl("https://events.example.invalid", null)).toBeNull()
    expect(buildExternalEventDetailUrl("https://events.example.invalid", "")).toBeNull()
  })
})
