import { MOCK_MODE, publicConfig } from "./config"

const EVENTS_PATH = "/dashboard/events"
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export const EVENT_TABS = ["overview", "reaction", "similar"] as const

export function resolveEventsRootUrl(configuredUrl: string | null | undefined): string | null {
  if (!configuredUrl) return null
  let parsed: URL
  try {
    parsed = new URL(configuredUrl.trim())
  } catch {
    return null
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null
  if (parsed.username || parsed.password) return null
  let path = parsed.pathname.replace(/\/+$/, "")
  if (path.endsWith(EVENTS_PATH)) path = path.slice(0, -EVENTS_PATH.length)
  path = path.replace(/\/+$/, "")
  return `${parsed.origin}${path}`
}

export function buildExternalEventsListUrl(configuredUrl: string | null | undefined): string | null {
  const root = resolveEventsRootUrl(configuredUrl)
  return root ? `${root}${EVENTS_PATH}` : null
}

export function buildExternalEventsTodayUrl(configuredUrl: string | null | undefined): string | null {
  const root = resolveEventsRootUrl(configuredUrl)
  return root ? `${root}${EVENTS_PATH}/today` : null
}

export function isValidEventId(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value)
}

export function normalizeEventsRouteQuery(query: Record<string, unknown>): Record<string, string> {
  const id = isValidEventId(query.id) ? query.id : null
  if (!id) return {}
  const tab = typeof query.tab === "string" && (EVENT_TABS as readonly string[]).includes(query.tab)
    ? query.tab
    : null
  return tab ? { id, tab } : { id }
}

export function buildExternalEventDetailUrl(
  configuredUrl: string | null | undefined,
  eventId: string | null | undefined,
  tab: string = "overview",
): string | null {
  if (!isValidEventId(eventId)) return null
  const root = resolveEventsRootUrl(configuredUrl)
  if (!root) return null
  const safeTab = (EVENT_TABS as readonly string[]).includes(tab) ? tab : "overview"
  const params = new URLSearchParams({ event_id: eventId, tab: safeTab })
  return `${root}${EVENTS_PATH}?${params.toString()}#event-detail`
}

function configuredUrl(): string | null {
  return MOCK_MODE ? null : publicConfig.eventsExternalUrl
}

export function externalEventsListUrl(): string | null {
  return buildExternalEventsListUrl(configuredUrl())
}

export function externalEventsTodayUrl(): string | null {
  return buildExternalEventsTodayUrl(configuredUrl())
}

export function externalEventDetailUrl(
  eventId: string | null | undefined,
  tab: string = "overview",
): string | null {
  return buildExternalEventDetailUrl(configuredUrl(), eventId, tab)
}
