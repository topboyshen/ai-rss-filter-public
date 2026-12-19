import type { HomeFetchResult, HomeSource } from "../homeClient"
import type { RadarEventDetail, RadarEventSummary, RadarSource } from "../radar"
import { beginHomeFetch, getScenario, type ScenarioId } from "./session"
import {
  allUnavailableResponse,
  emptyHomeResponse,
  fallbackOnlyHomeResponse,
  fourSectionHomeResponse,
  missingBriefingResponse,
  noopIngestionResponse,
  partialIngestionResponse,
  readyHomeResponse,
  staleHomeResponse,
  updatedHomeResponse,
} from "./homeFixtures"
import { radarEventDetail, radarEventSummaries } from "./radarFixtures"

function abortError(): Error {
  const error = new Error("aborted")
  error.name = "AbortError"
  return error
}

export function delay(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.reject(abortError())
  if (ms <= 0) return Promise.resolve()
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(timer)
      reject(abortError())
    }
    signal?.addEventListener("abort", onAbort, { once: true })
  })
}

export interface SyntheticHomeSourceOptions {
  latencyMs?: number
  scenario?: () => ScenarioId
}

export class SyntheticHomeSource implements HomeSource {
  private readonly latencyMs: number
  private readonly scenario: () => ScenarioId

  constructor(options: SyntheticHomeSourceOptions = {}) {
    this.latencyMs = options.latencyMs ?? 120
    this.scenario = options.scenario ?? getScenario
  }

  async fetchHome({ signal }: { signal: AbortSignal }): Promise<HomeFetchResult> {
    try {
      await delay(this.latencyMs, signal)
    } catch {
      return { kind: "aborted" }
    }
    if (signal.aborted) return { kind: "aborted" }
    const scenario = this.scenario()
    const fetchNumber = beginHomeFetch()
    const receivedAt = Date.now()
    switch (scenario) {
      case "ready":
        return { kind: "ok", response: readyHomeResponse(), receivedAt }
      case "update":
        return {
          kind: "ok",
          response: fetchNumber <= 1 ? readyHomeResponse() : updatedHomeResponse(),
          receivedAt,
        }
      case "stale":
        return { kind: "ok", response: staleHomeResponse(), receivedAt }
      case "missing":
        return { kind: "ok", response: missingBriefingResponse(), receivedAt }
      case "partial":
        return { kind: "ok", response: partialIngestionResponse(), receivedAt }
      case "noop":
        return { kind: "ok", response: noopIngestionResponse(), receivedAt }
      case "empty":
        return { kind: "ok", response: emptyHomeResponse(), receivedAt }
      case "unavailable":
        return {
          kind: "unavailable",
          status: 503,
          response: allUnavailableResponse(),
          retryAfterSeconds: 30,
        }
      case "ratelimited":
        return { kind: "rate_limited", status: 429, retryAfterSeconds: 20 }
      case "corrupt":
        return { kind: "corrupt", reason: "合成故障：schema_version 不符" }
      case "offline":
        return { kind: "network", message: "合成故障：网络不可用" }
      case "sections":
        return { kind: "ok", response: fourSectionHomeResponse(), receivedAt }
      case "fallback":
        return { kind: "ok", response: fallbackOnlyHomeResponse(), receivedAt }
    }
  }
}

export interface SyntheticRadarSourceOptions {
  listLatencyMs?: number
  detailLatencyMs?: (eventId: string) => number
}

const DEFAULT_DETAIL_LATENCY = (eventId: string): number =>
  eventId === "11111111-1111-4111-8111-111111111111" ? 480 : 90

export class SyntheticRadarSource implements RadarSource {
  private readonly listLatencyMs: number
  private readonly detailLatencyMs: (eventId: string) => number

  constructor(options: SyntheticRadarSourceOptions = {}) {
    this.listLatencyMs = options.listLatencyMs ?? 60
    this.detailLatencyMs = options.detailLatencyMs ?? DEFAULT_DETAIL_LATENCY
  }

  async listEvents({ hasStocks, signal }: { hasStocks: boolean; signal?: AbortSignal }): Promise<RadarEventSummary[]> {
    await delay(this.listLatencyMs, signal)
    return radarEventSummaries().filter((event) => !hasStocks || event.stock !== null)
  }

  async fetchEventDetail(eventId: string, signal?: AbortSignal): Promise<RadarEventDetail | null> {
    await delay(this.detailLatencyMs(eventId), signal)
    return radarEventDetail(eventId)
  }
}
