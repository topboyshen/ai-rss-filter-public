import { afterEach, describe, expect, it, vi } from "vitest"
import { createMemoryHistory, createRouter } from "vue-router"
import { nextTick } from "vue"
import {
  clearRouteMemory,
  installRouteMemory,
  rememberFocus,
  saveCurrentPosition,
  saveRoutePosition,
  takeRoutePosition,
} from "@/composables/routeMemory"

describe("route position memory", () => {
  afterEach(() => {
    clearRouteMemory()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    document.body.replaceChildren()
  })

  it("stores and consumes a saved position per full route", () => {
    saveRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8", 420, "news-link-abc")
    const saved = takeRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")
    expect(saved).toEqual({ y: 420, focusId: "news-link-abc" })
    expect(takeRoutePosition("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")).toBeNull()
  })

  it("evicts the oldest filter after 40 routes and refreshes recently saved entries", () => {
    for (let i = 0; i < 40; i++) saveRoutePosition("/news?q=" + i, i, null)
    saveRoutePosition("/news?q=0", 98, null)
    saveRoutePosition("/news?q=40", 100, null)
    expect(takeRoutePosition("/news?q=1")).toBeNull()
    expect(takeRoutePosition("/news?q=0")?.y).toBe(98)
    expect(takeRoutePosition("/news?q=40")?.y).toBe(100)
  })

  it("restores the same story and disclosure after reordering, even with a reused ID", async () => {
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {})
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => cb(0))
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/news", component: { template: "<p/>" } }],
    })
    installRouteMemory(router)
    Object.defineProperty(window, "scrollY", { value: 80, configurable: true })
    const article = document.createElement("article")
    article.dataset.readingKey = "a"
    article.innerHTML = '<a id="old" href="/events" data-reading-action="title">A</a><details open></details>'
    document.body.append(article)
    const link = article.querySelector("a")!
    vi.spyOn(link, "getBoundingClientRect").mockReturnValue({ top: 70 } as DOMRect)
    saveRoutePosition("/news?score=8", 80, "old")
    const inserted = article.cloneNode(true) as HTMLElement
    inserted.dataset.readingKey = "b"
    document.body.prepend(inserted)
    link.id = "new"
    article.querySelector("details")!.open = false
    vi.mocked(link.getBoundingClientRect).mockReturnValue({ top: 130 } as DOMRect)
    await router.push("/news?score=8")
    await nextTick()
    expect(scroll).toHaveBeenLastCalledWith(0, 140)
    expect(document.activeElement).toBe(link)
    expect(article.querySelector("details")?.open).toBe(true)
    expect(inserted.querySelector("details")?.open).toBe(false)
  })

  it("never transfers focus or a reason to the next story in a reused slot", async () => {
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {})
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => cb(0))
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<p/>" } },
        { path: "/events", component: { template: "<p/>" } },
      ],
    })
    installRouteMemory(router)
    await router.push("/events")
    const article = document.createElement("article")
    article.dataset.readingKey = "a"
    article.innerHTML = '<a id="lead-event-link" href="/events" data-reading-action="event">A</a><details open></details>'
    document.body.append(article)
    saveRoutePosition("/", 123, "lead-event-link")
    article.dataset.readingKey = "b"
    await router.push("/")
    await nextTick()
    expect(scroll).toHaveBeenLastCalledWith(0, 123)
    expect(document.activeElement).not.toBe(article.querySelector("a"))
    expect(article.querySelector("details")?.open).toBe(false)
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
