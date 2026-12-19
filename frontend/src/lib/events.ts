import { MOCK_MODE, publicConfig } from "./config"

const EVENTS_PATH = "/dashboard/events"

export function resolveEventsRootUrl(configuredUrl: string | null | undefined): string | null {
  if (!configuredUrl) return null
  const trimmed = configuredUrl.trim().replace(/\/+$/, "")
  if (!/^https?:\/\//i.test(trimmed)) return null
  return trimmed.endsWith(EVENTS_PATH) ? trimmed.slice(0, -EVENTS_PATH.length) : trimmed
}

export function buildExternalEventsListUrl(configuredUrl: string | null | undefined): string | null {
  const root = resolveEventsRootUrl(configuredUrl)
  return root ? `${root}${EVENTS_PATH}` : null
}

export function buildExternalEventsTodayUrl(configuredUrl: string | null | undefined): string | null {
  const root = resolveEventsRootUrl(configuredUrl)
  return root ? `${root}${EVENTS_PATH}/today` : null
}

export function buildExternalEventDetailUrl(
  configuredUrl: string | null | undefined,
  eventId: string | null | undefined,
  tab: string = "overview",
): string | null {
  if (!eventId) return null
  const root = resolveEventsRootUrl(configuredUrl)
  if (!root) return null
  const safeTab = ["overview", "reaction", "similar"].includes(tab) ? tab : "overview"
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
