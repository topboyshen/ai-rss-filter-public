import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { EventDetailLoader } from "@/composables/eventReader"
import type { RadarEventDetail, RadarSource } from "@/api/radar"
import { radarEventDetail } from "@/api/synthetic/radarFixtures"
import { SyntheticRadarSource } from "@/api/synthetic/syntheticSources"
import { EVENT_IDS } from "@/api/synthetic/homeFixtures"

function deferredSource(): {
  source: RadarSource
  resolvers: Map<string, (detail: RadarEventDetail | null) => void>
  calls: string[]
} {
  const resolvers = new Map<string, (detail: RadarEventDetail | null) => void>()
  const calls: string[] = []
  const source: RadarSource = {
    listEvents: async () => [],
    fetchEventDetail: (eventId: string) => {
      calls.push(eventId)
      return new Promise<RadarEventDetail | null>((resolve) => {
        // Deliberately ignores AbortSignal to prove sequence protection alone works.
        resolvers.set(eventId, resolve)
      })
    },
  }
  return { source, resolvers, calls }
}

describe("EventDetailLoader race protection", () => {
  it("ignores a late A response after B was selected", async () => {
    const { source, resolvers } = deferredSource()
    const loader = new EventDetailLoader(source)
    const a = loader.load(EVENT_IDS.chengchuan)
    const b = loader.load(EVENT_IDS.beiwang)
    expect(loader.loading.value).toBe(true)

    resolvers.get(EVENT_IDS.beiwang)!(radarEventDetail(EVENT_IDS.beiwang))
    await b
    expect(loader.detail.value?.event_id).toBe(EVENT_IDS.beiwang)
    expect(loader.loading.value).toBe(false)

    resolvers.get(EVENT_IDS.chengchuan)!(radarEventDetail(EVENT_IDS.chengchuan))
    await a
    expect(loader.detail.value?.event_id).toBe(EVENT_IDS.beiwang)
    expect(loader.loading.value).toBe(false)
  })

  it("reports not found and failed states", async () => {
    const source: RadarSource = {
      listEvents: async () => [],
      fetchEventDetail: async (eventId: string) => {
        if (eventId === "missing") return null
        throw new Error("boom")
      },
    }
    const loader = new EventDetailLoader(source)
    await loader.load("missing")
    expect(loader.notFound.value).toBe(true)
    expect(loader.failed.value).toBe(false)
    expect(loader.loading.value).toBe(false)

    await loader.load("broken")
    expect(loader.failed.value).toBe(true)
    expect(loader.notFound.value).toBe(false)
    expect(loader.loading.value).toBe(false)
  })

  it("clears the previous detail when selection is cleared", async () => {
    const source: RadarSource = {
      listEvents: async () => [],
      fetchEventDetail: async (eventId) => radarEventDetail(eventId),
    }
    const loader = new EventDetailLoader(source)
    await loader.load(EVENT_IDS.chengchuan)
    expect(loader.detail.value).not.toBeNull()
    loader.clear()
    expect(loader.detail.value).toBeNull()
    expect(loader.loading.value).toBe(false)
  })
})

describe("SyntheticRadarSource with EventDetailLoader", () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it("delivers B even though A is slower in the synthetic source", async () => {
    const source = new SyntheticRadarSource()
    const loader = new EventDetailLoader(source)
    const a = loader.load(EVENT_IDS.chengchuan)
    const b = loader.load(EVENT_IDS.beiwang)
    await vi.advanceTimersByTimeAsync(90)
    await b
    expect(loader.detail.value?.event_id).toBe(EVENT_IDS.beiwang)
    await vi.advanceTimersByTimeAsync(600)
    await a
    expect(loader.detail.value?.event_id).toBe(EVENT_IDS.beiwang)
    expect(loader.loading.value).toBe(false)
  })

  it("filters events by related stock", async () => {
    const source = new SyntheticRadarSource({ listLatencyMs: 0, detailLatencyMs: () => 0 })
    const all = await source.listEvents({ hasStocks: false })
    const withStocks = await source.listEvents({ hasStocks: true })
    expect(all).toHaveLength(7)
    expect(withStocks.every((event) => event.stock !== null)).toBe(true)
    expect(withStocks.map((event) => event.stock)).toEqual(["澄川材料", "北湾港", "霁原装备", "松野电气"])
    expect(await source.fetchEventDetail("00000000-0000-4000-8000-000000000000")).toBeNull()
  })
})
