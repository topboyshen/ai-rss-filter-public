import { describe, expect, it } from "vitest"
import {
  EMPTY_NEWS_FILTER,
  describeFilterRange,
  filterNews,
  filterToQuery,
  isDefaultFilter,
  needsNewsQueryRewrite,
  normalizeNewsFilter,
  parseNewsQuery,
  sanitizeNewsQuery,
  sourcesOf,
} from "@/lib/newsFilter"
import { readyHomeResponse } from "@/api/synthetic/homeFixtures"

const items = readyHomeResponse().modules.news.data!.items

describe("news filter query parsing", () => {
  it("keeps only whitelisted parameters and drops private feed URLs", () => {
    const parsed = parseNewsQuery({
      source: "河湾观察",
      score: "8",
      sort: "time",
      url: "https://private.example.invalid/rss?token=secret",
      feed: "secret-feed",
    })
    expect(parsed).toEqual({ source: "河湾观察", score: "8", sort: "time" })
    expect(filterToQuery(parsed)).toEqual({ source: "河湾观察", score: "8", sort: "time" })

    const rejected = parseNewsQuery({ source: "https://private.example.invalid/rss?token=x", score: "9", sort: "score" })
    expect(rejected).toEqual(EMPTY_NEWS_FILTER)
    expect(filterToQuery(rejected)).toEqual({})
  })

  it("ignores non-string query values", () => {
    expect(parseNewsQuery({ source: ["a", "b"], score: 8, sort: true })).toEqual(EMPTY_NEWS_FILTER)
  })

  it("normalizes unknown sources and scores", () => {
    const normalized = normalizeNewsFilter({ source: "不存在的来源", score: "9.9", sort: "" }, items)
    expect(normalized).toEqual({ source: "", score: "", sort: "" })
    expect(normalizeNewsFilter({ source: "河湾观察", score: "8", sort: "time" }, items)).toEqual({
      source: "河湾观察",
      score: "8",
      sort: "time",
    })
  })
})

describe("news query shape cleanup before data is ready", () => {
  it("drops repeated, array, empty and unknown values while keeping valid single filters", () => {
    expect(sanitizeNewsQuery({ source: ["河湾观察", "另一来源"], score: "8", sort: ["time"] }))
      .toEqual({ source: "", score: "8", sort: "" })
    expect(sanitizeNewsQuery({ source: "河湾观察", score: "", sort: "", url: "https://private.example/rss" }))
      .toEqual({ source: "河湾观察", score: "", sort: "" })
    expect(sanitizeNewsQuery({ source: "河湾观察", score: "8", sort: "time" }))
      .toEqual({ source: "河湾观察", score: "8", sort: "time" })
    expect(needsNewsQueryRewrite({ source: "河湾观察", score: "8", sort: "time" })).toBe(false)
    expect(needsNewsQueryRewrite({ source: ["a", "a"] })).toBe(true)
    expect(needsNewsQueryRewrite({ score: "" })).toBe(true)
    expect(needsNewsQueryRewrite({ url: "https://private.example/rss" })).toBe(true)
    expect(needsNewsQueryRewrite({ score: "9" })).toBe(true)
    expect(needsNewsQueryRewrite({ sort: "score" })).toBe(true)
  })
})

describe("news filtering", () => {
  it("returns the server order unchanged by default", () => {
    expect(filterNews(items, EMPTY_NEWS_FILTER).map((item) => item.source)).toEqual(
      items.map((item) => item.source),
    )
    expect(filterNews(items, EMPTY_NEWS_FILTER).map((item) => item.title)).toEqual(items.map((item) => item.title))
  })

  it("intersects source and minimum score", () => {
    const hewan = filterNews(items, { source: "河湾观察", score: "", sort: "" })
    expect(hewan.map((item) => item.importance_score)).toEqual([8.1, 7.3])

    const high = filterNews(items, { source: "河湾观察", score: "8.5", sort: "" })
    expect(high).toHaveLength(0)

    const lowered = filterNews(items, { source: "河湾观察", score: "8", sort: "" })
    expect(lowered.map((item) => item.title)).toEqual(["北湾港新增两条内河航线，首批班次下周开行"])
  })

  it("sorts by collected time descending without changing membership", () => {
    const base = filterNews(items, { source: "", score: "7.5", sort: "" })
    const sorted = filterNews(items, { source: "", score: "7.5", sort: "time" })
    expect(sorted.map((item) => item.event_id).sort()).toEqual(base.map((item) => item.event_id).sort())
    expect(sorted.map((item) => item.first_seen_at)).toEqual([
      "2026-12-18T15:12:00+08:00",
      "2026-12-18T15:04:00+08:00",
      "2026-12-18T14:36:00+08:00",
      "2026-12-18T13:42:00+08:00",
    ])
  })

  it("keeps server order for ties in time sort", () => {
    const tied = [
      { ...items[0]!, event_id: "11111111-1111-4111-8111-111111111111", first_seen_at: "2026-12-18T15:00:00+08:00", title: "A" },
      { ...items[1]!, event_id: "33333333-3333-4333-8333-333333333333", first_seen_at: "2026-12-18T15:00:00+08:00", title: "B" },
    ]
    expect(filterNews(tied, { source: "", score: "", sort: "time" }).map((item) => item.title)).toEqual(["A", "B"])
  })

  it("derives unique sources in first-seen order", () => {
    expect(sourcesOf(items)).toEqual(["示例市产业通讯", "河湾观察", "示例市公告栏"])
  })

  it("describes the active filter range and default state", () => {
    expect(describeFilterRange({ source: "河湾观察", score: "8", sort: "time" })).toBe("来源：河湾观察 · 最低 8 分 · 按收录时间")
    expect(describeFilterRange(EMPTY_NEWS_FILTER)).toBe("全部来源 · 不限最低分 · 默认顺序")
    expect(isDefaultFilter(EMPTY_NEWS_FILTER)).toBe(true)
    expect(isDefaultFilter({ source: "", score: "8", sort: "" })).toBe(false)
  })
})
