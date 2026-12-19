import { reactive } from "vue"
import type { HomeFetchResult, HomeSource } from "@/api/homeClient"
import type { HomeModule, HomeModules, HomeResponse, ModuleKey } from "@/api/types"
import { MODULE_KEYS, allModulesUnavailable } from "@/api/types"

export interface HomeSnapshot {
  response: HomeResponse
  receivedAt: number
  key: string
}

export type HomeFeedErrorKind = "unavailable" | "rate_limited" | "server" | "corrupt" | "network"

export interface HomeFeedError {
  kind: HomeFeedErrorKind
  status: number | null
  retryAfterSeconds: number | null
  retryAt: number | null
  at: number
}

export interface HomeFeedState {
  snapshot: HomeSnapshot | null
  pending: HomeSnapshot | null
  loading: boolean
  error: HomeFeedError | null
  nextRefreshAt: number | null
  requestCount: number
}

export interface HomeFeedConfig {
  source: HomeSource
  /** Scheduled refresh interval and minimum spacing between normal requests. */
  minIntervalMs?: number
  maxBackoffMs?: number
  maxRetryAfterMs?: number
  now?: () => number
}

export const DEFAULT_REFRESH_INTERVAL_MS = 30_000

export function snapshotKey(response: HomeResponse): string {
  return JSON.stringify(response)
}

function errorName(error: unknown): string | null {
  return error instanceof Error ? error.name : typeof error === "object" && error !== null && "name" in error ? String((error as { name: unknown }).name) : null
}

function sameData(left: unknown, right: unknown): boolean {
  return JSON.stringify(left) === JSON.stringify(right)
}

function parseTime(value: string | null | undefined): number {
  if (!value) return 0
  const stamp = Date.parse(value)
  return Number.isNaN(stamp) ? 0 : stamp
}

/**
 * Combine confirmed content with the latest server status.
 *
 * Content that is held as pending keeps the confirmed module untouched. A
 * module that became unavailable keeps its last confirmed data for display,
 * marked unavailable, so the reader immediately sees the degradation without
 * losing the retained text.
 */
export function mergeDisplayResponse(
  latest: HomeResponse,
  content: HomeResponse,
  pendingKeys: ReadonlySet<ModuleKey>,
): HomeResponse {
  const merged = {} as Record<ModuleKey, HomeModule<unknown>>
  for (const key of MODULE_KEYS) {
    const incoming = latest.modules[key]
    const confirmed = content.modules[key]
    if (pendingKeys.has(key)) {
      merged[key] = { ...confirmed }
      continue
    }
    const unchangedReady =
      pendingKeys.size > 0 &&
      incoming.state === "ready" &&
      incoming.state === confirmed.state &&
      sameData(incoming.data, confirmed.data) &&
      incoming.ingestion_state === confirmed.ingestion_state
    if (unchangedReady) {
      merged[key] = { ...confirmed }
      continue
    }
    if (incoming.state === "unavailable") {
      const retained = confirmed.data !== null
      merged[key] = {
        state: incoming.state,
        generated_at: retained ? confirmed.generated_at : incoming.generated_at,
        ingestion_state: incoming.ingestion_state,
        data: retained ? confirmed.data : null,
      }
    } else {
      merged[key] = {
        state: incoming.state,
        generated_at: incoming.generated_at ?? confirmed.generated_at,
        ingestion_state: incoming.ingestion_state,
        data: confirmed.data !== null ? confirmed.data : incoming.data,
      }
    }
  }
  return {
    schema_version: 1,
    as_of: pendingKeys.size > 0 ? content.as_of : (latest.as_of ?? content.as_of),
    modules: merged as unknown as HomeModules,
  }
}

/**
 * Shared home feed controller.
 *
 * - One in-flight request is shared by every caller (home and news pages).
 * - While visible, scheduled requests are no faster than minIntervalMs (30 s)
 *   and never earlier than a server-provided retry time.
 * - Hidden pages stop polling. Visible again resumes with dedupe.
 * - Failures respect Retry-After or use capped exponential backoff.
 * - Only genuinely new ready content is held as pending until confirmed.
 *   Module invalidation, staleness and ingestion notices apply immediately.
 */
export class HomeFeedController {
  readonly state: HomeFeedState
  private readonly source: HomeSource
  private readonly minIntervalMs: number
  private readonly maxBackoffMs: number
  private readonly maxRetryAfterMs: number
  private readonly now: () => number
  private timer: ReturnType<typeof setTimeout> | null = null
  private inflight: Promise<boolean> | null = null
  private controller: AbortController | null = null
  private seq = 0
  private running = false
  private visible = true
  private lastAttemptAt: number | null = null
  private failureCount = 0

  constructor(config: HomeFeedConfig) {
    this.source = config.source
    this.minIntervalMs = config.minIntervalMs ?? DEFAULT_REFRESH_INTERVAL_MS
    this.maxBackoffMs = config.maxBackoffMs ?? 300_000
    this.maxRetryAfterMs = config.maxRetryAfterMs ?? 3_600_000
    this.now = config.now ?? Date.now
    this.state = reactive<HomeFeedState>({
      snapshot: null,
      pending: null,
      loading: false,
      error: null,
      nextRefreshAt: null,
      requestCount: 0,
    })
  }

  get isVisible(): boolean {
    return this.visible
  }

  start(): void {
    if (this.running) return
    this.running = true
    if (this.visible) this.resumeFromIdle()
  }

  stop(): void {
    this.running = false
    this.clearTimer()
    this.cancelInflight()
    this.lastAttemptAt = null
  }

  setVisibility(visible: boolean): void {
    if (this.visible === visible) return
    this.visible = visible
    if (!visible) {
      this.clearTimer()
      this.state.nextRefreshAt = null
      return
    }
    if (this.running) this.resumeFromIdle()
  }

  refresh(options: { force?: boolean } = {}): Promise<boolean> {
    if (this.inflight) return this.inflight
    const force = options.force === true
    const now = this.now()
    const retryAt = this.state.error?.retryAt ?? null
    if (force) {
      // Manual retries still respect a server-provided Retry-After wait.
      if (this.state.error?.retryAfterSeconds !== null && this.state.error?.retryAfterSeconds !== undefined && retryAt !== null && retryAt > now) {
        if (this.running && this.visible) this.scheduleAt(this.nextAllowedAt(now))
        return Promise.resolve(false)
      }
    } else {
      const earliest = this.nextAllowedAt(now)
      if (earliest > now) {
        if (this.running && this.visible) this.scheduleAt(earliest)
        return Promise.resolve(false)
      }
    }
    this.clearTimer()
    const seq = ++this.seq
    const controller = new AbortController()
    this.controller = controller
    this.lastAttemptAt = now
    this.state.requestCount += 1
    this.state.loading = true
    this.state.nextRefreshAt = null
    const run = (async (): Promise<boolean> => {
      let result: HomeFetchResult
      try {
        result = await this.source.fetchHome({ signal: controller.signal })
      } catch (error) {
        result = errorName(error) === "AbortError" ? { kind: "aborted" } : { kind: "network", message: error instanceof Error ? error.message : "network error" }
      }
      if (seq !== this.seq) return false
      this.inflight = null
      this.controller = null
      this.state.loading = false
      const ok = this.applyResult(result)
      this.scheduleNext()
      return ok
    })()
    this.inflight = run
    return run
  }

  retryNow(): Promise<boolean> {
    return this.refresh({ force: true })
  }

  applyPending(): boolean {
    const pending = this.state.pending
    if (!pending || !this.state.snapshot) {
      this.state.pending = null
      return false
    }
    const previous = this.state.snapshot.response
    const source: HomeResponse = {
      schema_version: 1,
      as_of: pending.response.as_of,
      modules: {
        news: pending.response.modules.news.data !== null ? pending.response.modules.news : previous.modules.news,
        briefing: pending.response.modules.briefing.data !== null ? pending.response.modules.briefing : previous.modules.briefing,
        event_changes: pending.response.modules.event_changes.data !== null ? pending.response.modules.event_changes : previous.modules.event_changes,
      },
    }
    const merged = mergeDisplayResponse(pending.response, source, new Set())
    const snapshot: HomeSnapshot = {
      response: merged,
      receivedAt: this.now(),
      key: snapshotKey(merged),
    }
    this.state.snapshot = snapshot
    this.state.pending = null
    return true
  }

  reset(): void {
    this.seq += 1
    this.controller?.abort()
    this.controller = null
    this.inflight = null
    this.clearTimer()
    this.state.loading = false
    this.state.snapshot = null
    this.state.pending = null
    this.state.error = null
    this.state.nextRefreshAt = null
    this.lastAttemptAt = null
    this.failureCount = 0
  }

  private nextAllowedAt(now: number): number {
    const spacing = this.lastAttemptAt !== null ? this.lastAttemptAt + this.minIntervalMs : now
    const retryAt = this.state.error?.retryAt ?? 0
    return Math.max(spacing, retryAt)
  }

  private resumeFromIdle(): void {
    if (this.inflight) return
    const now = this.now()
    const earliest = this.nextAllowedAt(now)
    if (earliest > now) {
      this.scheduleAt(earliest)
      return
    }
    void this.refresh()
  }

  private pendingKeysFor(incoming: HomeResponse, current: HomeResponse): Set<ModuleKey> {
    const keys = new Set<ModuleKey>()
    for (const key of MODULE_KEYS) {
      const next = incoming.modules[key]
      const shown = current.modules[key]
      if (next.state !== "ready" || next.data === null) continue
      if (shown.data === null) continue
      if (sameData(next.data, shown.data)) continue
      const nextTime = parseTime(next.generated_at)
      const shownTime = parseTime(shown.generated_at)
      if (nextTime > 0 && shownTime > 0 && nextTime < shownTime) continue
      keys.add(key)
    }
    return keys
  }

  private isRegression(incoming: HomeResponse, current: HomeResponse): boolean {
    const incomingAsOf = parseTime(incoming.as_of)
    const currentAsOf = parseTime(current.as_of)
    if (!incomingAsOf || !currentAsOf || incomingAsOf >= currentAsOf) return false
    for (const key of MODULE_KEYS) {
      const next = incoming.modules[key]
      const shown = current.modules[key]
      if (next.state === "ready" && shown.state !== "ready") return false
      if (next.state === "unavailable" && shown.state !== "unavailable") return false
      if (next.state === "stale" && shown.state === "ready") return false
      if (next.state !== "unavailable" && parseTime(next.generated_at) > parseTime(shown.generated_at)) return false
    }
    return true
  }

  private applyResult(result: HomeFetchResult): boolean {
    const now = this.now()
    switch (result.kind) {
      case "ok": {
        if (allModulesUnavailable(result.response)) {
          this.recordFailure("unavailable", 200, null, now)
          return false
        }
        const incoming: HomeSnapshot = {
          response: result.response,
          receivedAt: now,
          key: snapshotKey(result.response),
        }
        this.failureCount = 0
        this.state.error = null
        const current = this.state.snapshot
        if (!current) {
          this.state.snapshot = incoming
          this.state.pending = null
          return true
        }
        if (current.key === incoming.key) {
          current.receivedAt = now
          return true
        }
        if (this.isRegression(result.response, current.response)) return true
        const pendingKeys = this.pendingKeysFor(result.response, current.response)
        if (pendingKeys.size > 0) {
          this.state.pending = incoming
          const display = mergeDisplayResponse(result.response, current.response, pendingKeys)
          this.state.snapshot = { response: display, receivedAt: now, key: snapshotKey(display) }
          return true
        }
        // No genuinely new ready content: withdraw any stale pending version.
        this.state.pending = null
        const display = mergeDisplayResponse(
          result.response,
          current.response,
          new Set<ModuleKey>(),
        )
        this.state.snapshot = { response: display, receivedAt: now, key: snapshotKey(display) }
        return true
      }
      case "unavailable":
        this.recordFailure("unavailable", result.status, result.retryAfterSeconds, now)
        return false
      case "rate_limited":
        this.recordFailure("rate_limited", result.status, result.retryAfterSeconds, now)
        return false
      case "http_error":
        this.recordFailure(result.status === 503 ? "unavailable" : "server", result.status, result.retryAfterSeconds, now)
        return false
      case "corrupt":
        this.recordFailure("corrupt", null, null, now)
        return false
      case "network":
        this.recordFailure("network", null, null, now)
        return false
      case "aborted":
        return false
    }
  }

  private recordFailure(
    kind: HomeFeedErrorKind,
    status: number | null,
    retryAfterSeconds: number | null,
    now: number,
  ): void {
    this.failureCount += 1
    let retryAt: number
    if (retryAfterSeconds !== null) {
      const ms = Math.min(Math.max(retryAfterSeconds * 1000, 1000), this.maxRetryAfterMs)
      retryAt = now + ms
    } else {
      const backoff = Math.min(this.maxBackoffMs, this.minIntervalMs * 2 ** (this.failureCount - 1))
      retryAt = now + Math.max(backoff, 1000)
    }
    this.state.error = { kind, status, retryAfterSeconds, retryAt, at: now }
  }

  private scheduleNext(): void {
    if (!this.running || !this.visible) {
      this.state.nextRefreshAt = null
      return
    }
    const now = this.now()
    const spacing = (this.lastAttemptAt ?? now) + this.minIntervalMs
    const retryAt = this.state.error?.retryAt ?? 0
    this.scheduleAt(Math.max(spacing, retryAt))
  }

  private scheduleAt(target: number): void {
    this.clearTimer()
    this.state.nextRefreshAt = target
    const delay = Math.max(0, target - this.now())
    this.timer = setTimeout(() => {
      this.timer = null
      this.state.nextRefreshAt = null
      if (!this.running || !this.visible) return
      void this.refresh()
    }, delay)
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer)
      this.timer = null
    }
  }

  private cancelInflight(): void {
    this.seq += 1
    this.controller?.abort()
    this.controller = null
    this.inflight = null
    this.state.loading = false
  }
}

let sharedController: HomeFeedController | null = null

export function setSharedHomeFeed(controller: HomeFeedController | null): void {
  sharedController = controller
}

export function getSharedHomeFeed(): HomeFeedController {
  if (!sharedController) {
    // Lazy import avoids a cycle at module evaluation time.
    sharedController = new HomeFeedController({ source: createDefaultHomeSource() })
  }
  return sharedController
}

import { resolveHomeSource } from "@/api"

function createDefaultHomeSource(): HomeSource {
  return resolveHomeSource()
}

export function useHomeFeed(): HomeFeedController {
  return getSharedHomeFeed()
}
