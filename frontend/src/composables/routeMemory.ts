import { nextTick } from "vue"
import type { Router } from "vue-router"

export interface SavedRoutePosition {
  y: number
  focusId: string | null
}

const savedPositions = new Map<string, SavedRoutePosition>()
let pendingFocusId: string | null = null

export function rememberFocus(id: string): void {
  pendingFocusId = id
}

export function saveRoutePosition(fullPath: string, y: number, focusId: string | null): void {
  savedPositions.set(fullPath, { y, focusId })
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

function restorePosition(saved: SavedRoutePosition): void {
  const apply = () => {
    window.scrollTo(0, saved.y)
    if (saved.focusId) {
      const element = document.getElementById(saved.focusId)
      if (element instanceof HTMLElement) element.focus({ preventScroll: true })
    }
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
  router.afterEach((to, from) => {
    if (to.fullPath === from.fullPath) return
    const saved = takeRoutePosition(to.fullPath)
    if (saved) {
      restorePosition(saved)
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
