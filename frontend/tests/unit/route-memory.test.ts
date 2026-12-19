import { afterEach, describe, expect, it } from "vitest"
import {
  clearRouteMemory,
  rememberFocus,
  saveCurrentPosition,
  saveRoutePosition,
  takeRoutePosition,
} from "@/composables/routeMemory"

describe("route position memory", () => {
  afterEach(() => {
    clearRouteMemory()
  })

  it("stores and consumes a saved position per full route", () => {
    saveRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8", 420, "news-link-abc")
    const saved = takeRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")
    expect(saved).toEqual({ y: 420, focusId: "news-link-abc" })
    expect(takeRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")).toBeNull()
  })

  it("captures the explicitly remembered focus target and scroll position", () => {
    Object.defineProperty(window, "scrollY", { value: 260, configurable: true })
    rememberFocus("choice-event-1")
    saveCurrentPosition("/events")
    expect(takeRoutePosition("/events")).toEqual({ y: 260, focusId: "choice-event-1" })
  })

  it("falls back to the focused element id when none is remembered", () => {
    Object.defineProperty(window, "scrollY", { value: 10, configurable: true })
    const button = document.createElement("button")
    button.id = "tab-overview"
    document.body.appendChild(button)
    button.focus()
    saveCurrentPosition("/events?id=1&tab=overview")
    const saved = takeRoutePosition("/events?id=1&tab=overview")
    expect(saved?.focusId).toBe("tab-overview")
    button.remove()
  })
})
