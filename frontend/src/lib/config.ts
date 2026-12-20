/**
 * Public runtime configuration. Nothing here is derived from the request Host,
 * internal network addresses, or user input. Unconfigured entries are hidden.
 */
export interface FooterLink {
  label: string
  href: string
}

export interface PublicConfig {
  /** Existing research entry (reports, event selections, quality page). */
  researchUrl: string | null
  /** Existing public event entry. Batch 01 uses the in-app synthetic demo. */
  eventsExternalUrl: string | null
  /** Existing ICP / filing links, rendered in normal document flow at page end. */
  footerLinks: FooterLink[]
}

declare global {
  interface Window {
    __AI_FILTER_CONFIG__?: unknown
  }
}

export function sanitizeExternalUrl(value: unknown): string | null {
  if (typeof value !== "string") return null
  const trimmed = value.trim()
  if (!/^https?:\/\//i.test(trimmed)) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null
    return parsed.toString()
  } catch {
    return null
  }
}

function sanitizeFooterLinks(value: unknown): FooterLink[] {
  if (!Array.isArray(value)) return []
  const links: FooterLink[] = []
  for (const entry of value.slice(0, 10)) {
    if (typeof entry !== "object" || entry === null) continue
    const record = entry as Record<string, unknown>
    const href = sanitizeExternalUrl(record.href)
    const label = typeof record.label === "string" ? record.label.trim() : ""
    if (href && label) links.push({ label: label.slice(0, 80), href })
  }
  return links
}

function envString(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? sanitizeExternalUrl(value) : null
}

export function resolvePublicConfig(): PublicConfig {
  const runtime =
    typeof window !== "undefined" && typeof window.__AI_FILTER_CONFIG__ === "object" && window.__AI_FILTER_CONFIG__ !== null
      ? (window.__AI_FILTER_CONFIG__ as Record<string, unknown>)
      : {}
  const env = (import.meta.env ?? {}) as Record<string, unknown>
  return {
    researchUrl: sanitizeExternalUrl(runtime.researchUrl) ?? envString(env.VITE_RESEARCH_URL),
    eventsExternalUrl: sanitizeExternalUrl(runtime.eventsExternalUrl) ?? envString(env.VITE_EVENTS_EXTERNAL_URL),
    footerLinks: sanitizeFooterLinks(runtime.footerLinks),
  }
}

export const publicConfig: PublicConfig = resolvePublicConfig()

export function isMockDataSource(): boolean {
  const env = (import.meta.env ?? {}) as Record<string, unknown>
  return env.VITE_DATA_SOURCE !== "api"
}
