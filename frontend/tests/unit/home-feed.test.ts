import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { HomeFeedController, snapshotKey, type HomeFeedConfig } from "@/composables/homeFeed"
import type { HomeFetchResult, HomeSource } from "@/api/homeClient"
import type { HomeResponse } from "@/api/types"
import {
  allUnavailableResponse,
  emptyHomeResponse,
  readyHomeResponse,
  staleHomeResponse,
  updatedHomeResponse,
} from "@/api/synthetic/homeFixtures"
import { buildStatusNotices, pendingNotice, retainedNotice, statusLabel } from "@/lib/status"

type Step = HomeFetchResult | ((signal: AbortSignal) => Promise<HomeFetchResult> | HomeFetchResult)

class ScriptedSource implements HomeSource {
  calls: number[] = []
  private readonly steps: Step[]

  constructor(steps: Step[]) {
    this.steps = [...steps]
  }

  push(step: Step): void {
    this.steps.push(step)
  }

  async fetchHome({ signal }: { signal: AbortSignal }): Promise<HomeFetchResult> {
    this.calls.push(Date.now())
    const step = this.steps.length > 1 ? this.steps.shift()! : this.steps[0]
    if (!step) return { kind: "network", message: "no scripted response" }
    return typeof step === "function" ? await step(signal) : step
  }
}

function ok(response: HomeResponse): HomeFetchResult {
  return { kind: "ok", response, receivedAt: Date.now() }
}

async function flush(): Promise<void> {
  await vi.advanceTimersByTimeAsync(0)
}

function makeFeed(source: HomeSource, overrides: Partial<HomeFeedConfig> = {}): HomeFeedController {
  return new HomeFeedController({ source, ...overrides })
}

describe("HomeFeedController", () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-12-19T00:00:00Z"))
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it("loads once and schedules the next request no sooner than 30 seconds", async () => {
    const source = new ScriptedSource([ok(readyHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    expect(source.calls).toHaveLength(1)
    await flush()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(readyHomeResponse()))
    expect(feed.state.error).toBeNull()

    await vi.advanceTimersByTimeAsync(29_999)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(source.calls).toHaveLength(2)
    expect(source.calls[1]! - source.calls[0]!).toBe(30_000)

    await vi.advanceTimersByTimeAsync(30_000)
    expect(source.calls).toHaveLength(3)
    expect(source.calls[2]! - source.calls[1]!).toBe(30_000)
    expect(feed.state.requestCount).toBe(3)
  })

  it("shares one in-flight request between every caller", async () => {
    let calls = 0
    let release!: (result: HomeFetchResult) => void
    const source: HomeSource = {
      fetchHome: () => {
        calls += 1
        return new Promise<HomeFetchResult>((resolve) => {
          release = resolve
        })
      },
    }
    const feed = makeFeed(source)
    feed.start()
    const second = feed.refresh({ force: true })
    const third = feed.refresh()
    expect(calls).toBe(1)
    expect(second).toBe(third)
    release(ok(readyHomeResponse()))
    expect(await second).toBe(true)
    expect(calls).toBe(1)
    expect(feed.state.snapshot).not.toBeNull()
  })

  it("stops polling while hidden and resumes with a single request", async () => {
    const source = new ScriptedSource([ok(readyHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    expect(source.calls).toHaveLength(1)

    feed.setVisibility(false)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(source.calls).toHaveLength(1)
    expect(feed.state.nextRefreshAt).toBeNull()

    feed.setVisibility(true)
    expect(source.calls).toHaveLength(2)
    feed.setVisibility(false)
    feed.setVisibility(true)
    expect(source.calls).toHaveLength(2)
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    expect(source.calls).toHaveLength(3)
  })

  it("does not overlap a resume request with an in-flight request", async () => {
    let calls = 0
    let release!: (result: HomeFetchResult) => void
    const source: HomeSource = {
      fetchHome: () => {
        calls += 1
        return new Promise<HomeFetchResult>((resolve) => {
          release = resolve
        })
      },
    }
    const feed = makeFeed(source)
    feed.start()
    expect(calls).toBe(1)
    feed.setVisibility(false)
    feed.setVisibility(true)
    expect(calls).toBe(1)
    release(ok(readyHomeResponse()))
    await flush()
    expect(feed.state.snapshot).not.toBeNull()
    expect(calls).toBe(1)
    await vi.advanceTimersByTimeAsync(30_000)
    expect(calls).toBe(2)
  })

  it("honours Retry-After for rate limits without beating the 30s spacing", async () => {
    const source = new ScriptedSource([
      { kind: "rate_limited", status: 429, retryAfterSeconds: 20 },
      ok(readyHomeResponse()),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const startedAt = source.calls[0]!
    expect(feed.state.error?.kind).toBe("rate_limited")
    expect(feed.state.error?.retryAt).toBe(startedAt + 20_000)
    expect(feed.state.snapshot).toBeNull()
    expect(feed.state.nextRefreshAt).toBe(startedAt + 30_000)

    await vi.advanceTimersByTimeAsync(29_999)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(source.calls).toHaveLength(2)
    await flush()
    expect(feed.state.error).toBeNull()
    expect(feed.state.snapshot).not.toBeNull()
  })

  it.each([
    [1, 30_000],
    [20, 30_000],
    [60, 60_000],
  ])("never auto retries before last request + 30s or Retry-After %is", async (retryAfter, delay) => {
    const source = new ScriptedSource([
      { kind: "rate_limited", status: 429, retryAfterSeconds: retryAfter },
      ok(readyHomeResponse()),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const first = source.calls[0]!
    expect(feed.state.nextRefreshAt).toBe(first + delay)
    await vi.advanceTimersByTimeAsync(delay - 1)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(source.calls).toHaveLength(2)
    await flush()
    expect(feed.state.snapshot).not.toBeNull()
  })

  it("keeps retry spacing after returning from a hidden tab", async () => {
    const source = new ScriptedSource([
      { kind: "rate_limited", status: 429, retryAfterSeconds: 20 },
      ok(readyHomeResponse()),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const first = source.calls[0]!
    await vi.advanceTimersByTimeAsync(5_000)
    feed.setVisibility(false)
    await vi.advanceTimersByTimeAsync(2_000)
    feed.setVisibility(true)
    expect(source.calls).toHaveLength(1)
    expect(feed.state.nextRefreshAt).toBe(first + 30_000)
    await vi.advanceTimersByTimeAsync(22_999)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(source.calls).toHaveLength(2)
  })

  it("honours a server Retry-After longer than one hour for auto and manual retries", async () => {
    const source = new ScriptedSource([
      { kind: "rate_limited", status: 429, retryAfterSeconds: 7200 },
      ok(readyHomeResponse()),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const first = source.calls[0]!
    expect(feed.state.error?.retryAt).toBe(first + 7_200_000)
    expect(feed.state.nextRefreshAt).toBe(first + 7_200_000)
    await vi.advanceTimersByTimeAsync(3_600_000)
    expect(source.calls).toHaveLength(1)
    expect(await feed.retryNow()).toBe(false)
    await vi.advanceTimersByTimeAsync(3_599_999)
    expect(source.calls).toHaveLength(1)
    expect(await feed.retryNow()).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    expect(source.calls).toHaveLength(2)
    await flush()
    expect(feed.state.snapshot).not.toBeNull()
  })

  it("manual retry respects a server rate-limit wait and repeated clicks dedupe", async () => {
    const source = new ScriptedSource([
      { kind: "rate_limited", status: 429, retryAfterSeconds: 20 },
      ok(readyHomeResponse()),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const first = source.calls[0]!
    expect(await feed.retryNow()).toBe(false)
    expect(await feed.retryNow()).toBe(false)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(19_999)
    expect(await feed.retryNow()).toBe(false)
    expect(source.calls).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(await feed.retryNow()).toBe(true)
    expect(source.calls).toHaveLength(2)
    expect(source.calls[1]! - first).toBe(20_000)
    await flush()
    expect(feed.state.snapshot).not.toBeNull()
  })

  it("uses capped exponential backoff when there is no Retry-After", async () => {
    const source = new ScriptedSource([{ kind: "network", message: "offline" }])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    expect(source.calls).toHaveLength(1)

    const expectedDelays = [30_000, 60_000, 120_000, 240_000, 300_000, 300_000]
    for (const [index, delay] of expectedDelays.entries()) {
      const before = source.calls[source.calls.length - 1]!
      await vi.advanceTimersByTimeAsync(delay - 1)
      expect(source.calls).toHaveLength(index + 1)
      await vi.advanceTimersByTimeAsync(1)
      await flush()
      const after = source.calls[source.calls.length - 1]!
      expect(after - before).toBe(delay)
    }
    expect(feed.state.error?.kind).toBe("network")
  })

  it("retains the displayed snapshot on 503 and clears the warning on recovery", async () => {
    const response = readyHomeResponse()
    const source = new ScriptedSource([
      ok(response),
      { kind: "unavailable", status: 503, response: allUnavailableResponse(), retryAfterSeconds: 30 },
      ok(response),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    const initialKey = feed.state.snapshot?.key
    expect(initialKey).toBe(snapshotKey(response))

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error?.kind).toBe("unavailable")
    expect(feed.state.error?.status).toBe(503)
    expect(feed.state.snapshot?.key).toBe(initialKey)
    expect(retainedNotice(feed.state.snapshot!, feed.state.error)).toContain("当前显示本地留存内容")

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error).toBeNull()
    expect(feed.state.snapshot?.key).toBe(initialKey)
    expect(source.calls).toHaveLength(3)
  })

  it("holds a newer snapshot as pending until the reader confirms it", async () => {
    const current = readyHomeResponse()
    const newer = updatedHomeResponse()
    const source = new ScriptedSource([ok(current), ok(newer), ok(newer)])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(current))

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(current))
    expect(feed.state.pending?.key).toBe(snapshotKey(newer))
    expect(pendingNotice(feed.state.snapshot!, feed.state.pending!)).toBe("有 1 条新快讯，阅读位置已保留。")

    expect(feed.applyPending()).toBe(true)
    expect(feed.state.snapshot?.key).toBe(snapshotKey(newer))
    expect(feed.state.pending).toBeNull()

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(newer))
  })

  it("ignores an older snapshot when the server regresses", async () => {
    const source = new ScriptedSource([ok(updatedHomeResponse()), ok(readyHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(updatedHomeResponse()))
    expect(feed.state.pending).toBeNull()
  })

  it("treats a 200 all-unavailable body as unavailable", async () => {
    const source = new ScriptedSource([ok(allUnavailableResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    expect(feed.state.snapshot).toBeNull()
    expect(feed.state.error?.kind).toBe("unavailable")
  })

  it("keeps a corrupt response from replacing retained content", async () => {
    const response = readyHomeResponse()
    const source = new ScriptedSource([ok(response), { kind: "corrupt", reason: "版本不符" }, ok(response)])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error?.kind).toBe("corrupt")
    expect(feed.state.snapshot?.key).toBe(snapshotKey(response))
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error).toBeNull()
  })

  it("resets and ignores late responses from a cancelled request", async () => {
    const resolvers: Array<(result: HomeFetchResult) => void> = []
    let calls = 0
    const source: HomeSource = {
      fetchHome: () => {
        calls += 1
        return new Promise<HomeFetchResult>((resolve) => {
          resolvers.push(resolve)
        })
      },
    }
    const feed = makeFeed(source)
    feed.start()
    expect(calls).toBe(1)
    feed.reset()
    expect(feed.state.snapshot).toBeNull()
    expect(feed.state.loading).toBe(false)

    const second = feed.refresh({ force: true })
    expect(calls).toBe(2)
    resolvers[1]!(ok(updatedHomeResponse()))
    expect(await second).toBe(true)
    expect(feed.state.snapshot?.key).toBe(snapshotKey(updatedHomeResponse()))

    resolvers[0]!(ok(readyHomeResponse()))
    await flush()
    expect(feed.state.snapshot?.key).toBe(snapshotKey(updatedHomeResponse()))
    expect(feed.state.pending).toBeNull()
  })

  it("exposes retryNow for explicit user retries", async () => {
    const source = new ScriptedSource([{ kind: "network", message: "offline" }, ok(readyHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    expect(feed.state.error?.kind).toBe("network")
    await feed.retryNow()
    expect(source.calls).toHaveLength(2)
    expect(feed.state.snapshot).not.toBeNull()
    expect(feed.state.error).toBeNull()
  })

  it("shows module invalidation immediately even when as_of falls back", async () => {
    const healthy = readyHomeResponse()
    const degraded = readyHomeResponse()
    degraded.modules.event_changes = {
      state: "unavailable",
      generated_at: null,
      ingestion_state: null,
      data: null,
    }
    degraded.as_of = degraded.modules.news.generated_at
    const source = new ScriptedSource([ok(healthy), ok(degraded), ok(healthy)])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.snapshot).not.toBeNull()
    expect(feed.state.pending).toBeNull()
    const eventModule = feed.state.snapshot!.response.modules.event_changes
    expect(eventModule.state).toBe("unavailable")
    expect(eventModule.data).toEqual(healthy.modules.event_changes.data)
    expect(feed.state.snapshot!.response.as_of).toBe(degraded.as_of)
    const notices = buildStatusNotices(feed.state.snapshot!.response, {
      now: new Date("2026-12-18T16:00:00+08:00"),
    })
    expect(notices.find((notice) => notice.id === "unavailable-event_changes")?.text).toContain("本地留存内容")
    expect(notices.find((notice) => notice.id === "unavailable-event_changes")?.text).toContain("12 月 18 日 15:29")
    expect(feed.state.snapshot!.response.modules.news.state).toBe("ready")

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.snapshot!.response.modules.event_changes.state).toBe("ready")
    expect(buildStatusNotices(feed.state.snapshot!.response, {
      now: new Date("2026-12-18T16:00:00+08:00"),
    }).some((notice) => notice.id === "unavailable-event_changes")).toBe(false)
  })

  it("applies cross-day and same-day stale states without holding them as pending", async () => {
    const source = new ScriptedSource([ok(readyHomeResponse()), ok(staleHomeResponse()), ok(staleHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    expect(feed.state.snapshot!.response.modules.event_changes.state).toBe("stale")
    const beforeMidnightNotices = buildStatusNotices(feed.state.snapshot!.response, {
      now: new Date("2026-12-18T16:00:00+08:00"),
    })
    expect(beforeMidnightNotices.some((notice) => notice.id === "stale")).toBe(false)
    expect(beforeMidnightNotices.find((notice) => notice.id === "stale-event_changes")?.text)
      .toContain("生成于 12 月 18 日 15:29")
    const afterMidnightNotices = buildStatusNotices(feed.state.snapshot!.response, {
      now: new Date("2026-12-19T00:05:00+08:00"),
    })
    expect(afterMidnightNotices.find((notice) => notice.id === "stale")?.text)
      .toContain("已跨日，当前保留 12 月 18 日")
  })

  it("withdraws a pending new version when it is invalidated and clears on return", async () => {
    const current = readyHomeResponse()
    const newer = updatedHomeResponse()
    const withdrawn = updatedHomeResponse()
    withdrawn.modules.news.state = "stale"
    withdrawn.modules.event_changes.state = "stale"
    const source = new ScriptedSource([
      ok(current),
      ok(newer),
      ok(withdrawn),
      ok(current),
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending?.key).toBe(snapshotKey(newer))
    expect(feed.state.snapshot?.key).toBe(snapshotKey(current))
    expect(feed.state.snapshot!.response.as_of).toBe(current.as_of)
    expect(feed.state.snapshot!.response.modules.news.generated_at).toBe(current.modules.news.generated_at)

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    const shown = feed.state.snapshot!.response
    expect(shown.modules.news.state).toBe("stale")
    expect(shown.modules.news.data).toEqual(current.modules.news.data)
    expect(shown.modules.news.generated_at).toBe(current.modules.news.generated_at)
    expect(shown.modules.briefing.generated_at).toBe(current.modules.briefing.generated_at)
    expect(shown.modules.event_changes.generated_at).toBe(current.modules.event_changes.generated_at)
    expect(shown.as_of).toBe(current.as_of)
    expect(feed.applyPending()).toBe(false)
    expect(buildStatusNotices(shown, {
      now: new Date("2026-12-19T00:05:00+08:00"),
    }).some((notice) => notice.id.startsWith("stale"))).toBe(true)

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    expect(feed.state.snapshot!.response.modules.news.state).toBe("ready")
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(current.modules.news.data)
    expect(feed.state.snapshot!.response.as_of).toBe(current.as_of)
  })

  it("keeps the displayed edition time after repeated expiry of an unconfirmed edition", async () => {
    const current = readyHomeResponse()
    const next = updatedHomeResponse()
    const expired = updatedHomeResponse()
    expired.modules.news.state = "stale"
    expired.modules.briefing.state = "stale"
    expired.modules.event_changes.state = "stale"
    const feed = makeFeed(new ScriptedSource([
      ok(current),
      ok(next),
      ok(expired),
      ok(expired),
      { kind: "network", message: "offline" },
    ]))

    await feed.refresh({ force: true })
    await feed.refresh({ force: true })
    expect(feed.state.pending?.response.as_of).toBe(next.as_of)
    for (let poll = 0; poll < 2; poll += 1) {
      await feed.refresh({ force: true })
      const shown = feed.state.snapshot!.response
      expect(shown.modules.news.state).toBe("stale")
      expect(shown.modules.news.data).toEqual(current.modules.news.data)
      expect(shown.modules.news.generated_at).toBe(current.modules.news.generated_at)
      expect(shown.as_of).toBe(current.as_of)
      expect(feed.state.pending).toBeNull()
    }
    expect(feed.applyPending()).toBe(false)
    await feed.refresh({ force: true })
    expect(feed.state.error?.kind).toBe("network")
    expect(retainedNotice(feed.state.snapshot!, feed.state.error)).toContain("15:29")
  })

  it("holds a new ready body for confirmation after a missing module first returns stale", async () => {
    const missing = updatedHomeResponse()
    missing.modules.news = { state: "unavailable", data: null, generated_at: null, ingestion_state: null }
    const recovered = updatedHomeResponse()
    recovered.modules.news = { ...readyHomeResponse().modules.news, state: "stale" }
    const next = updatedHomeResponse()
    const feed = makeFeed(new ScriptedSource([ok(missing), ok(recovered), ok(next)]))

    await feed.refresh({ force: true })
    expect(feed.state.snapshot!.response.modules.news.data).toBeNull()
    await feed.refresh({ force: true })
    expect(feed.state.snapshot!.response.modules.news.state).toBe("stale")
    expect(feed.state.snapshot!.response.modules.news.data?.items).toHaveLength(6)
    expect(feed.state.pending).toBeNull()

    await feed.refresh({ force: true })
    const shown = feed.state.snapshot!.response.modules.news
    expect(shown.data).toEqual(recovered.modules.news.data)
    expect(shown.generated_at).toBe(recovered.modules.news.generated_at)
    expect(feed.state.pending?.response.modules.news.data?.items).toHaveLength(7)
    expect(feed.applyPending()).toBe(true)
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(next.modules.news.data)
    expect(feed.state.snapshot!.response.modules.news.generated_at).toBe(next.modules.news.generated_at)
    expect(feed.state.pending).toBeNull()
  })

  it("does not borrow an unadopted stale module time when previewing or applying pending content", async () => {
    const current = readyHomeResponse()
    const withPending = updatedHomeResponse()
    withPending.modules.event_changes.state = "stale"
    const feed = makeFeed(new ScriptedSource([ok(current), ok(withPending)]))
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending?.response.modules.news.data?.items).toHaveLength(7)
    expect(feed.state.pending?.response.as_of).toBe("2026-12-18T15:36:05+08:00")
    expect(feed.state.snapshot!.response.as_of).toBe(current.as_of)

    expect(feed.applyPending()).toBe(true)
    const applied = feed.state.snapshot!.response
    expect(applied.modules.news.generated_at).toBe("2026-12-18T15:36:05+08:00")
    expect(applied.modules.event_changes.state).toBe("stale")
    expect(applied.modules.event_changes.generated_at).toBe(current.modules.event_changes.generated_at)
    expect(applied.as_of).toBe("2026-12-18T15:36:05+08:00")
    expect(applied.as_of).not.toBe(withPending.as_of)
  })

  it("does not offer a new version when only event cutoff and timestamps advance", async () => {
    const emptyCurrent = emptyHomeResponse()
    const emptyNext = emptyHomeResponse()
    emptyNext.as_of = "2026-12-18T15:35:00+08:00"
    emptyNext.modules.event_changes.generated_at = emptyNext.as_of
    emptyNext.modules.event_changes.data!.cutoff = "2026-12-18T15:34:59+08:00"
    const emptyFeed = makeFeed(new ScriptedSource([ok(emptyCurrent), ok(emptyNext), ok(emptyNext)]))
    emptyFeed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(emptyFeed.state.pending).toBeNull()
    expect(emptyFeed.state.snapshot!.response.as_of).toBe(emptyNext.as_of)
    expect(emptyFeed.state.snapshot!.response.modules.event_changes.data!.cutoff)
      .toBe("2026-12-18T15:34:59+08:00")
    expect(emptyFeed.state.snapshot!.response.modules.event_changes.generated_at).toBe(emptyNext.as_of)
    expect(emptyFeed.applyPending()).toBe(false)

    const eventCurrent = readyHomeResponse()
    const eventNext = readyHomeResponse()
    eventNext.as_of = "2026-12-18T15:40:00+08:00"
    eventNext.modules.event_changes.generated_at = eventNext.as_of
    eventNext.modules.event_changes.data!.cutoff = "2026-12-18T15:39:59+08:00"
    const feed = makeFeed(new ScriptedSource([ok(eventCurrent), ok(eventNext)]))
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    expect(feed.state.snapshot!.response.as_of).toBe(eventNext.as_of)
    expect(feed.state.snapshot!.response.modules.event_changes.data!.cutoff)
      .toBe("2026-12-18T15:39:59+08:00")
    expect(feed.state.snapshot!.response.modules.event_changes.generated_at).toBe(eventNext.as_of)
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(eventCurrent.modules.news.data)
  })

  it("shows ingestion, event data-state and stale status immediately while holding new body text", async () => {
    const current = readyHomeResponse()
    const next = updatedHomeResponse()
    next.modules.news.ingestion_state = "incomplete"
    next.modules.event_changes.data!.data_state = "truncated"
    next.modules.event_changes.data!.data_state_label = "证据不足：当日证据超过读取上限"
    next.modules.event_changes.data!.stale = true
    const feed = makeFeed(new ScriptedSource([ok(current), ok(next), ok(next)]))
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).not.toBeNull()
    const held = feed.state.snapshot!.response
    expect(held.as_of).toBe(current.as_of)
    expect(held.modules.news.data).toEqual(current.modules.news.data)
    expect(held.modules.news.generated_at).toBe(current.modules.news.generated_at)
    expect(held.modules.news.ingestion_state).toBe("incomplete")
    expect(held.modules.event_changes.data!.data_state).toBe("truncated")
    expect(held.modules.event_changes.data!.data_state_label).toContain("证据不足")
    expect(held.modules.event_changes.data!.stale).toBe(true)
    expect(statusLabel(held)).toBe("部分采集")
    expect(buildStatusNotices(held).find((notice) => notice.id === "ingestion-incomplete")?.text)
      .toContain("上轮抓取或评分未全部完成")
    expect(pendingNotice(feed.state.snapshot!, feed.state.pending!)).toBe("有 1 条新快讯，阅读位置已保留。")

    expect(feed.applyPending()).toBe(true)
    const applied = feed.state.snapshot!.response
    expect(feed.state.pending).toBeNull()
    expect(applied.modules.news.data).toEqual(next.modules.news.data)
    expect(applied.modules.news.generated_at).toBe(next.modules.news.generated_at)
    expect(applied.modules.news.ingestion_state).toBe("incomplete")
    expect(applied.modules.event_changes.data!.data_state).toBe("truncated")
    expect(applied.modules.event_changes.data!.stale).toBe(true)
  })

  it("removes an invalidated pending update on 503 all-unavailable and recovers on valid content", async () => {
    const current = readyHomeResponse()
    const newer = updatedHomeResponse()
    const recovered = readyHomeResponse()
    recovered.as_of = "2026-12-18T15:45:00+08:00"
    recovered.modules.briefing.generated_at = "2026-12-18T15:44:55+08:00"
    const feed = makeFeed(new ScriptedSource([
      ok(current),
      ok(newer),
      { kind: "unavailable", status: 503, response: allUnavailableResponse(), retryAfterSeconds: 30 },
      ok(recovered),
    ]))
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).not.toBeNull()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error?.kind).toBe("unavailable")
    expect(feed.state.pending).toBeNull()
    expect(feed.applyPending()).toBe(false)
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(current.modules.news.data)
    expect(feed.state.snapshot!.response.as_of).toBe(current.as_of)

    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error).toBeNull()
    expect(feed.state.snapshot!.response.as_of).toBe(recovered.as_of)
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(current.modules.news.data)
  })

  it("clears pending when the server explicitly returns the displayed body", async () => {
    const current = readyHomeResponse()
    const source = new ScriptedSource([ok(current), ok(updatedHomeResponse()), ok(readyHomeResponse())])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).not.toBeNull()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).toBeNull()
    expect(feed.applyPending()).toBe(false)
    expect(feed.state.snapshot!.key).toBe(snapshotKey(current))
  })

  it("keeps a valid pending update across a temporary network failure", async () => {
    const current = readyHomeResponse()
    const source = new ScriptedSource([
      ok(current),
      ok(updatedHomeResponse()),
      { kind: "network", message: "offline" },
    ])
    const feed = makeFeed(source)
    feed.start()
    await flush()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.pending).not.toBeNull()
    await vi.advanceTimersByTimeAsync(30_000)
    await flush()
    expect(feed.state.error?.kind).toBe("network")
    expect(feed.state.pending).not.toBeNull()
    expect(feed.state.snapshot!.response.as_of).toBe(current.as_of)
    expect(feed.state.snapshot!.response.modules.news.data).toEqual(current.modules.news.data)
  })

  it("does not label mixed noop and complete ingestion as complete", () => {
    const mixed = readyHomeResponse()
    mixed.modules.event_changes.ingestion_state = "noop"
    expect(statusLabel(mixed)).toBe("部分未采集")
    const notices = buildStatusNotices(mixed, { now: new Date("2026-12-18T16:00:00+08:00") })
    expect(notices.find((notice) => notice.id === "ingestion-noop")?.text).toContain("部分模块")
  })
})
