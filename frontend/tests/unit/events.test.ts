import { describe, expect, it } from "vitest"
import {
  EVENT_TAB_LABELS,
  eventDetailRoute,
  hasInvalidEventsQuery,
  isEventTab,
  isValidEventId,
  normalizeEventsRouteQuery,
} from "@/lib/events"

const EVENT_ID = "11111111-1111-4111-8111-111111111111"

describe("in-app event route helpers", () => {
  it("builds in-app detail links using id and tab", () => {
    expect(eventDetailRoute(EVENT_ID)).toEqual({ path: "/events", query: { id: EVENT_ID, tab: "overview" } })
    expect(eventDetailRoute(EVENT_ID, "reaction")).toEqual({ path: "/events", query: { id: EVENT_ID, tab: "reaction" } })
    expect(eventDetailRoute(EVENT_ID, "similar")).toEqual({ path: "/events", query: { id: EVENT_ID, tab: "similar" } })
    expect(eventDetailRoute("abc")).toBeNull()
    expect(eventDetailRoute(null)).toBeNull()
    expect(eventDetailRoute("")).toBeNull()
  })

  it("validates tabs and ids", () => {
    expect(isEventTab("overview")).toBe(true)
    expect(isEventTab("reaction")).toBe(true)
    expect(isEventTab("market")).toBe(false)
    expect(isValidEventId(EVENT_ID.toUpperCase())).toBe(true)
    expect(isValidEventId("abc")).toBe(false)
    expect(EVENT_TAB_LABELS).toEqual({ overview: "概览", reaction: "市场反应", similar: "历史相似" })
  })

  it("normalizes only supported event selectors and rejects ambiguous shapes", () => {
    expect(normalizeEventsRouteQuery({ id: [EVENT_ID], tab: "reaction", extra: "x" })).toEqual({})
    expect(normalizeEventsRouteQuery({ id: "abc", tab: "reaction" })).toEqual({})
    expect(normalizeEventsRouteQuery({ id: EVENT_ID, tab: "reaction", extra: "x", scope: "mapped" }))
      .toEqual({ id: EVENT_ID, tab: "reaction", scope: "mapped" })
    expect(normalizeEventsRouteQuery({ id: EVENT_ID, tab: "bad", extra: "x", stocks: "1" }))
      .toEqual({ id: EVENT_ID, stocks: "1" })
    expect(normalizeEventsRouteQuery({ scope: "other", stocks: "0", cursor: "bad cursor", extra: "x" })).toEqual({})
    expect(normalizeEventsRouteQuery({ scope: "mapped", cursor: "abc_DEF-123" })).toEqual({ scope: "mapped", cursor: "abc_DEF-123" })
    expect(hasInvalidEventsQuery({ id: [EVENT_ID] })).toBe(true)
    expect(hasInvalidEventsQuery({ id: EVENT_ID, tab: "overview", stocks: "1", look: "x" })).toBe(true)
    expect(hasInvalidEventsQuery({ id: EVENT_ID, tab: "overview", stocks: "1" })).toBe(false)
  })
})
