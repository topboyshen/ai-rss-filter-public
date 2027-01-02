import { nextTick } from "vue"
import type { Router } from "vue-router"

export interface SavedRoutePosition {
  y: number
  focusId: string | null
  expandedReasons?: string[]
  story?: { key: string; action: "title" | "event"; top: number }
}

const MAX_POSITIONS = 40
const STORY = "article[data-reading-key]"
const savedPositions = new Map<string, SavedRoutePosition>()
let pendingFocusId: string | null = null

export function rememberFocus(id: string): void {
  pendingFocusId = id
}

export function saveRoutePosition(fullPath: string, y: number, focusId: string | null): void {
  const saved: SavedRoutePosition = { y, focusId }
  if (typeof document !== "undefined") {
    const element = focusId ? document.getElementById(focusId) : null
    const key = element?.closest<HTMLElement>(STORY)?.dataset.readingKey
    const action = element?.dataset.readingAction
    if (key && element && (action === "title" || action === "event")) {
      saved.story = { key, action, top: element.getBoundingClientRect().top }
    }
    const expanded = Array.from(document.querySelectorAll<HTMLElement>(STORY))
      .filter((article) => article.querySelector("details[open]"))
      .map((article) => article.dataset.readingKey)
      .filter((key): key is string => Boolean(key))
    if (expanded.length) saved.expandedReasons = expanded
  }
  savedPositions.delete(fullPath)
  savedPositions.set(fullPath, saved)
  if (savedPositions.size > MAX_POSITIONS) {
    const oldest = savedPositions.keys().next().value
    if (oldest !== undefined) savedPositions.delete(oldest)
  }
}

export function saveCurrentPosition(fullPath: string): void {
  const active = typeof document !== "undefined" ? document.activeElement : null
  const activeId = active instanceof HTMLElement && active.id ? active.id : null
  const focusId = pendingFocusId ?? activeId
  pendingFocusId = null
  saveRoutePosition(fullPath, typeof window !== "undefined" ? window.scrollY : 0, focusId)
}

export function takeRoutePosition(fullPath: string): SavedRoutePosition | null {
  const value = savedPositions.get(fullPath) ?? null
  if (value) savedPositions.delete(fullPath)
  return value
}

export function clearRouteMemory(): void {
  savedPositions.clear()
  pendingFocusId = null
}

function isMobileViewport(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(max-width: 1023px)").matches
    : false
}

function restorePosition(saved: SavedRoutePosition, isCurrent: () => boolean): void {
  const apply = () => {
    if (!isCurrent()) return
    // A disclosure above the current story changes its vertical position.
    // Only restore a reason on the same article, even if the feed was reordered.
    let element = !saved.story && saved.focusId ? document.getElementById(saved.focusId) : null
    const expanded = new Set(saved.expandedReasons)
    for (const article of document.querySelectorAll<HTMLElement>(STORY)) {
      const key = article.dataset.readingKey
      if (!key) continue
      const detail = article.querySelector("details")
      if (detail) detail.open = expanded.has(key)
      if (saved.story?.key === key) {
        element = article.querySelector<HTMLElement>(`[data-reading-action="${saved.story.action}"]`)
      }
    }
    // A refresh can move a story or reuse an event ID for another article.
    const top = element && saved.story
      ? window.scrollY + element.getBoundingClientRect().top - saved.story.top
      : saved.y
    window.scrollTo(0, top)
    element?.focus({ preventScroll: true })
  }
  void nextTick(() => {
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(apply)
    else apply()
  })
}

/**
 * Remembers scroll position and focused control per full route (including
 * filters), and restores them when the reader navigates back.
 */
export function installRouteMemory(router: Router, options: { isMobile?: () => boolean } = {}): void {
  const mobile = options.isMobile ?? isMobileViewport
  router.beforeEach((to, from) => {
    if (from.matched.length > 0 && to.fullPath !== from.fullPath) {
      saveCurrentPosition(from.fullPath)
    }
  })
  router.afterEach((to, from, failure) => {
    if (failure || to.fullPath === from.fullPath) return
    const saved = takeRoutePosition(to.fullPath)
    if (saved) {
      restorePosition(saved, () => router.currentRoute.value === to)
      return
    }
    if (to.path === from.path) {
      if (to.path === "/events" && !from.query.id && to.query.id && mobile()) {
        window.scrollTo(0, 0)
      }
      return
    }
    window.scrollTo(0, 0)
  })
}
