import type { CollectionProgress } from "@/api/collectionProgress"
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
  progress: CollectionProgress | null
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
  now?: () => number
}

export const DEFAULT_REFRESH_INTERVAL_MS = 30_000

export function snapshotKey(response: HomeResponse): string {
  return JSON.stringify(response)
}

function errorName(error: unknown): string | null {
  return error instanceof Error ? error.name : typeof error === "object" && error !== null && "name" in error ? String((error as { name: unknown }).name) : null
}

function parseTime(value: string | null | undefined): number {
  if (!value) return 0
  const stamp = Date.parse(value)
  return Number.isNaN(stamp) ? 0 : stamp
}

interface StoredModule {
  data: unknown | null
  generatedAt: string | null
  contentKey: string | null
}

interface PendingModule {
  data: unknown
  generatedAt: string | null
  contentKey: string
}

interface DisplayedEdition {
  modules: Record<ModuleKey, StoredModule>
}

interface PendingEdition {
  modules: Partial<Record<ModuleKey, PendingModule>>
}

const EVENT_STATUS_FIELDS = ["data_state", "data_state_label", "stale"] as const

/**
 * Content identity ignores pure clock and status fields. Event cutoff and
 * data-state labels move with every publish; they are not new body text.
 */
function eventContent(data: unknown): unknown {
  if (!data || typeof data !== "object") return data
  const content = { ...(data as Record<string, unknown>) }
  for (const field of ["cutoff", "data_state", "data_state_label", "stale"]) delete content[field]
  return content
}

function moduleContent(key: ModuleKey, data: unknown): unknown {
  return key === "event_changes" ? eventContent(data) : data
}

function moduleContentKey(key: ModuleKey, data: unknown): string | null {
  if (data === null || data === undefined) return null
  return JSON.stringify(moduleContent(key, data))
}

function eventDataWithLatestStatus(displayedData: unknown, latestData: unknown): unknown {
  if (!displayedData || typeof displayedData !== "object" || !latestData || typeof latestData !== "object") {
    return displayedData
  }
  const base = displayedData as Record<string, unknown>
  const latest = latestData as Record<string, unknown>
  const merged: Record<string, unknown> = { ...base }
  for (const field of EVENT_STATUS_FIELDS) {
    if (Object.prototype.hasOwnProperty.call(latest, field)) merged[field] = latest[field]
    else delete merged[field]
  }
  return merged
}

function displayedFromResponse(response: HomeResponse): DisplayedEdition {
  const modules = {} as Record<ModuleKey, StoredModule>
  for (const key of MODULE_KEYS) {
    const source = response.modules[key]
    modules[key] = {
      data: source.data,
      generatedAt: source.generated_at,
      contentKey: moduleContentKey(key, source.data),
    }
  }
  return { modules }
}

function editionAsOf(
  latest: HomeResponse,
  modules: Record<ModuleKey, HomeModule<unknown>>,
): string | null {
  const allAdoptedReady = MODULE_KEYS.every((key) => {
    const status = latest.modules[key]
    const shown = modules[key]
    return (
      status.state === "ready" &&
      status.data !== null &&
      status.generated_at !== null &&
      shown.state === "ready" &&
      shown.data !== null &&
      shown.generated_at === status.generated_at
    )
  })
  if (allAdoptedReady && latest.as_of) return latest.as_of
  let bestTime = 0
  let best: string | null = null
  for (const key of MODULE_KEYS) {
    const shown = modules[key]
    if (shown.state === "unavailable" || shown.data === null || !shown.generated_at) continue
    const stamp = parseTime(shown.generated_at)
    if (stamp > bestTime) {
      bestTime = stamp
      best = shown.generated_at
    }
  }
  return best ?? latest.as_of ?? null
}

/**
 * Shared home feed controller.
 *
 * - One in-flight request is shared by every caller (home and news pages).
 * - While visible, scheduled requests are no faster than minIntervalMs (30 s)
 *   and never earlier than a server-provided retry time.
 * - Hidden pages stop polling. Visible again resumes with dedupe.
 * - Failures respect Retry-After or use capped exponential backoff.
 * - Each module keeps its displayed body and that body's time, the latest
 *   server status, and an acceptable pending body separately.
 * - Only content changes (not clock/status-only refreshes) are held as pending.
 *   Status changes and invalidation apply immediately, and pending modules are
 *   revalidated before they can be applied.
 */
export class HomeFeedController {
  readonly state: HomeFeedState
  private readonly source: HomeSource
  private readonly minIntervalMs: number
  private readonly maxBackoffMs: number
  private readonly now: () => number
  private timer: ReturnType<typeof setTimeout> | null = null
  private inflight: Promise<boolean> | null = null
  private controller: AbortController | null = null
  private seq = 0
  private running = false
  private visible = true
  private lastAttemptAt: number | null = null
  private failureCount = 0
  private displayed: DisplayedEdition | null = null
  private latest: HomeResponse | null = null
  private pendingEdition: PendingEdition | null = null

  constructor(config: HomeFeedConfig) {
    this.source = config.source
    this.minIntervalMs = config.minIntervalMs ?? DEFAULT_REFRESH_INTERVAL_MS
    this.maxBackoffMs = config.maxBackoffMs ?? 300_000
    this.now = config.now ?? Date.now
    this.state = reactive<HomeFeedState>({
      progress: null,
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
    if (!this.displayed || !this.latest || !this.pendingEdition) {
      this.pendingEdition = null
      this.state.pending = null
      return false
    }
    const pendingModules = this.pendingEdition.modules
    const validKeys: ModuleKey[] = []
    for (const key of MODULE_KEYS) {
      const pending = pendingModules[key]
      if (!pending) continue
      const latest = this.latest.modules[key]
      if (latest.state !== "ready" || latest.data === null) continue
      if (moduleContentKey(key, latest.data) !== pending.contentKey) continue
      validKeys.push(key)
    }
    this.pendingEdition = null
    this.state.pending = null
    if (validKeys.length === 0) return false
    for (const key of validKeys) {
      const pending = pendingModules[key]!
      this.displayed.modules[key] = {
        data: pending.data,
        generatedAt: pending.generatedAt,
        contentKey: pending.contentKey,
      }
    }
    // Refresh unchanged modules from the same edition so the applied snapshot
    // is one coherent response (the pending preview matches this result).
    for (const key of MODULE_KEYS) {
      if (validKeys.includes(key)) continue
      const latest = this.latest.modules[key]
      const stored = this.displayed.modules[key]
      if (latest.state !== "ready" || latest.data === null || stored.data === null) continue
      if (moduleContentKey(key, latest.data) !== stored.contentKey) continue
      stored.data = latest.data
      stored.generatedAt = latest.generated_at
    }
    this.syncPublicState(this.now(), true)
    return true
  }

  reset(): void {
    this.seq += 1
    this.controller?.abort()
    this.controller = null
    this.inflight = null
    this.clearTimer()
    this.displayed = null
    this.latest = null
    this.pendingEdition = null
    this.state.loading = false
    this.state.snapshot = null
    this.state.progress = null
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

  private hasPending(): boolean {
    return this.pendingEdition !== null && Object.keys(this.pendingEdition.modules).length > 0
  }

  private clearPending(): void {
    this.pendingEdition = null
    this.state.pending = null
  }

  private buildDisplayResponse(): HomeResponse | null {
    if (!this.displayed || !this.latest) return null
    const modules = {} as Record<ModuleKey, HomeModule<unknown>>
    for (const key of MODULE_KEYS) {
      const stored = this.displayed.modules[key]
      const status = this.latest.modules[key]
      let data = stored.data
      if (data === null && status.data !== null) data = status.data
      if (key === "event_changes" && data !== null && status.data !== null) {
        data = eventDataWithLatestStatus(data, status.data)
      }
      modules[key] = {
        state: status.state,
        generated_at: stored.data !== null ? stored.generatedAt : status.generated_at,
        ingestion_state: status.ingestion_state,
        data,
      }
    }
    return {
      schema_version: 1,
      as_of: editionAsOf(this.latest, modules),
      modules: modules as unknown as HomeModules,
    }
  }

  private buildPendingResponse(): HomeResponse | null {
    if (!this.displayed || !this.latest || !this.hasPending()) return null
    const pendingEdition = this.pendingEdition!
    const modules = {} as Record<ModuleKey, HomeModule<unknown>>
    for (const key of MODULE_KEYS) {
      const stored = this.displayed.modules[key]
      const status = this.latest.modules[key]
      const pending = pendingEdition.modules[key]
      let data: unknown
      let generatedAt: string | null
      if (pending) {
        data = pending.data
        generatedAt = pending.generatedAt
      } else if (
        status.state === "ready" &&
        status.data !== null &&
        stored.data !== null &&
        moduleContentKey(key, status.data) === stored.contentKey
      ) {
        data = status.data
        generatedAt = status.generated_at
      } else {
        data = stored.data
        generatedAt = stored.data !== null ? stored.generatedAt : status.generated_at
      }
      if (key === "event_changes" && data !== null && status.data !== null) {
        data = eventDataWithLatestStatus(data, status.data)
      }
      modules[key] = {
        state: status.state,
        generated_at: generatedAt,
        ingestion_state: status.ingestion_state,
        data,
      }
    }
    return {
      schema_version: 1,
      as_of: editionAsOf(this.latest, modules),
      modules: modules as unknown as HomeModules,
    }
  }

  private syncPublicState(now: number, refreshReceivedAt: boolean): void {
    const response = this.buildDisplayResponse()
    if (!response) {
      this.state.snapshot = null
      this.state.pending = null
      return
    }
    this.state.snapshot = {
      response,
      receivedAt: refreshReceivedAt || !this.state.snapshot ? now : this.state.snapshot.receivedAt,
      key: snapshotKey(response),
    }
    const pendingResponse = this.buildPendingResponse()
    this.state.pending = pendingResponse
      ? { response: pendingResponse, receivedAt: now, key: snapshotKey(pendingResponse) }
      : null
  }

  private isRegression(incoming: HomeResponse): boolean {
    const current = this.buildDisplayResponse()
    if (!current) return false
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
          this.clearPending()
          this.recordFailure("unavailable", 200, null, now)
          return false
        }
        this.state.progress = result.progress ?? null
        const incoming = result.response
        this.failureCount = 0
        this.state.error = null
        if (!this.displayed || !this.latest) {
          this.displayed = displayedFromResponse(incoming)
          this.latest = incoming
          this.pendingEdition = null
          this.syncPublicState(now, true)
          return true
        }
        const hadPending = this.hasPending()
        if (!hadPending && this.isRegression(incoming)) return true
        const nextPending: Partial<Record<ModuleKey, PendingModule>> = {}
        for (const key of MODULE_KEYS) {
          const next = incoming.modules[key]
          const shown = this.displayed.modules[key]
          if (next.state !== "ready" || next.data === null) continue
          const nextKey = moduleContentKey(key, next.data)!
          if (shown.data === null) continue
          if (nextKey === shown.contentKey) continue
          const nextTime = parseTime(next.generated_at)
          const shownTime = parseTime(shown.generatedAt)
          if (nextTime > 0 && shownTime > 0 && nextTime < shownTime) continue
          nextPending[key] = {
            data: next.data,
            generatedAt: next.generated_at,
            contentKey: nextKey,
          }
        }
        for (const key of MODULE_KEYS) {
          const next = incoming.modules[key]
          const shown = this.displayed.modules[key]
          if (
            shown.data === null &&
            next.data !== null &&
            (next.state === "ready" || next.state === "stale") &&
            parseTime(next.generated_at) > 0
          ) {
            shown.data = next.data
            shown.generatedAt = next.generated_at
            shown.contentKey = moduleContentKey(key, next.data)
          }
        }
        this.latest = incoming
        const hasNextPending = Object.keys(nextPending).length > 0
        this.pendingEdition = hasNextPending ? { modules: nextPending } : null
        if (!hadPending && !hasNextPending) {
          for (const key of MODULE_KEYS) {
            const next = incoming.modules[key]
            const shown = this.displayed.modules[key]
            if (next.state !== "ready" || next.data === null || shown.data === null) continue
            if (moduleContentKey(key, next.data) !== shown.contentKey) continue
            shown.data = next.data
            shown.generatedAt = next.generated_at
          }
        }
        this.syncPublicState(now, true)
        return true
      }
      case "unavailable":
        this.clearPending()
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
      // Server-provided earliest retry time is independent of the local
      // exponential backoff cap; manual retries respect the same wait.
      const ms = Math.max(retryAfterSeconds * 1000, 1000)
      retryAt = now + ms
    } else {
      const backoff = Math.min(this.maxBackoffMs, this.minIntervalMs * 2 ** (this.failureCount - 1))
      retryAt = now + Math.max(backoff, 1000)
    }
    this.state.progress = null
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
