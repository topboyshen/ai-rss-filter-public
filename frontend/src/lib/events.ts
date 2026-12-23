const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export const EVENT_TABS = ["overview", "reaction", "similar"] as const
export type EventTab = (typeof EVENT_TABS)[number]
export const EVENT_TAB_LABELS: Record<EventTab, string> = {
  overview: "概览",
  reaction: "市场反应",
  similar: "历史相似",
}

export function isValidEventId(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value)
}

export function isEventTab(value: unknown): value is EventTab {
  return value === "overview" || value === "reaction" || value === "similar"
}

export function eventDetailRoute(eventId: string | null | undefined, tab: EventTab = "overview") {
  if (!isValidEventId(eventId)) return null
  return { path: "/events", query: { id: eventId, tab } }
}

export interface EventsRouteQuery {
  scope?: "mapped"
  id?: string
  tab?: EventTab
  stocks?: "1"
  cursor?: string
}

/** Keep only supported route selectors and reject ambiguous input. */
export function normalizeEventsRouteQuery(query: Record<string, unknown>): EventsRouteQuery {
  const result: EventsRouteQuery = {}
  if (query.scope === "mapped") result.scope = "mapped"
  if (isValidEventId(query.id)) result.id = query.id
  if (result.id && isEventTab(query.tab)) result.tab = query.tab
  if (query.stocks === "1") result.stocks = "1"
  if (typeof query.cursor === "string" && /^[A-Za-z0-9_-]{1,384}$/.test(query.cursor)) result.cursor = query.cursor
  return result
}

export function hasInvalidEventsQuery(query: Record<string, unknown>): boolean {
  const allowed = new Set(["scope", "id", "tab", "stocks", "cursor"])
  if (Object.keys(query).some((key) => !allowed.has(key))) return true
  for (const key of allowed) {
    if (key in query && Array.isArray(query[key])) return true
  }
  return false
}
