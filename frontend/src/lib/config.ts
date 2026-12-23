/**
 * Public runtime configuration. Nothing here is derived from the request Host,
 * internal network addresses, or user input. Unconfigured entries are hidden.
 */
export interface FooterLink {
  label: string
  href: string
}

export interface PublicConfig {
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
    if (parsed.username || parsed.password) return null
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

export function resolvePublicConfig(): PublicConfig {
  const runtime =
    typeof window !== "undefined" && typeof window.__AI_FILTER_CONFIG__ === "object" && window.__AI_FILTER_CONFIG__ !== null
      ? (window.__AI_FILTER_CONFIG__ as Record<string, unknown>)
      : {}
  return {
    footerLinks: sanitizeFooterLinks(runtime.footerLinks),
  }
}

export const publicConfig: PublicConfig = resolvePublicConfig()

export const MOCK_MODE = __AI_FILTER_MOCK__

export function isMockDataSource(): boolean {
  return MOCK_MODE
}
