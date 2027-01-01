import { parseProgress, type CollectionProgress } from "./collectionProgress"
import type { HomeResponse } from "./types"
import { allModulesUnavailable } from "./types"
import { validateHomeResponse } from "./validateHome"

export type HomeFetchResult =
  | { kind: "ok"; response: HomeResponse; receivedAt: number; progress?: CollectionProgress | null }
  | { kind: "unavailable"; status: number; response: HomeResponse; retryAfterSeconds: number | null }
  | { kind: "rate_limited"; status: number; retryAfterSeconds: number | null }
  | { kind: "http_error"; status: number; retryAfterSeconds: number | null }
  | { kind: "corrupt"; reason: string }
  | { kind: "network"; message: string }
  | { kind: "aborted" }

export interface HomeSource {
  fetchHome(options: { signal: AbortSignal }): Promise<HomeFetchResult>
}

/** Parse Retry-After (delta seconds or HTTP date) into seconds from now. */
export function parseRetryAfter(value: string | null, now: number = Date.now()): number | null {
  if (!value) return null
  const trimmed = value.trim()
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number(trimmed)
    return Number.isFinite(seconds) ? Math.max(seconds, 0) : null
  }
  const date = Date.parse(trimmed)
  if (Number.isNaN(date)) return null
  return Math.max(Math.round((date - now) / 1000), 0)
}

function abortError(): Error {
  const error = new Error("aborted")
  error.name = "AbortError"
  return error
}

async function readJson(response: Response): Promise<{ ok: true; value: unknown } | { ok: false }> {
  try {
    const text = await response.text()
    return { ok: true, value: JSON.parse(text) as unknown }
  } catch {
    return { ok: false }
  }
}

export interface HttpHomeSourceOptions {
  /** Same-origin endpoint. Defaults to /api/v1/home with no query string. */
  endpoint?: string
  fetchImpl?: typeof fetch
  now?: () => number
}

/**
 * Production HTTP source. It never sends cookies or credentials and never adds
 * query parameters. A 503 with an all-unavailable contract body is a normal
 * degraded response; corrupt or unexpected bodies are rejected.
 */
export function createHttpHomeSource(options: HttpHomeSourceOptions = {}): HomeSource {
  const endpoint = options.endpoint ?? "/api/v1/home"
  const fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis)
  const now = options.now ?? Date.now
  return {
    async fetchHome({ signal }) {
      let response: Response
      try {
        response = await fetchImpl(endpoint, {
          method: "GET",
          headers: { Accept: "application/json" },
          credentials: "omit",
          cache: "no-store",
          redirect: "error",
          signal,
        })
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") return { kind: "aborted" }
        if (error instanceof Error && error.name === "AbortError") return { kind: "aborted" }
        return { kind: "network", message: error instanceof Error ? error.message : "network error" }
      }
      const retryAfter = parseRetryAfter(response.headers.get("Retry-After"), now())
      if (response.status === 200) {
        const parsed = await readJson(response)
        if (!parsed.ok) return { kind: "corrupt", reason: "invalid JSON" }
        const validated = validateHomeResponse(parsed.value)
        if (!validated.ok) return { kind: "corrupt", reason: validated.errors[0] ?? "invalid contract" }
        if (allModulesUnavailable(validated.value)) {
          return { kind: "unavailable", status: 200, response: validated.value, retryAfterSeconds: retryAfter }
        }
        const receivedAt = now()
        const progress = parseProgress(response.headers.get("X-Collection-Progress"), receivedAt)
        return { kind: "ok", response: validated.value, receivedAt, progress }
      }
      if (response.status === 503) {
        const parsed = await readJson(response)
        if (parsed.ok) {
          const validated = validateHomeResponse(parsed.value)
          if (validated.ok && allModulesUnavailable(validated.value)) {
            return { kind: "unavailable", status: 503, response: validated.value, retryAfterSeconds: retryAfter }
          }
        }
        return { kind: "http_error", status: 503, retryAfterSeconds: retryAfter }
      }
      if (response.status === 429) {
        return { kind: "rate_limited", status: 429, retryAfterSeconds: retryAfter }
      }
      return { kind: "http_error", status: response.status, retryAfterSeconds: retryAfter }
    },
  }
}

export { abortError }
