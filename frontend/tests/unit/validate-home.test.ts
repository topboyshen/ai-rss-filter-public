import { describe, expect, it } from "vitest"
import {
  isPublicSourceName,
  isPublicUrl,
  isValidDateOnly,
  isValidTimestamp,
  validateHomeResponse,
} from "@/api/validateHome"
import { allModulesUnavailable } from "@/api/types"
import { allUnavailableResponse, readyHomeResponse } from "@/api/synthetic/homeFixtures"

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

describe("isValidTimestamp", () => {
  it("requires an explicit timezone offset", () => {
    expect(isValidTimestamp("2026-12-18T15:29:53+08:00")).toBe(true)
    expect(isValidTimestamp("2026-12-18T07:29:53Z")).toBe(true)
    expect(isValidTimestamp("2026-12-18T15:29:53.123+08:00")).toBe(true)
    expect(isValidTimestamp("2026-12-18T15:29:53")).toBe(false)
    expect(isValidTimestamp("2026-12-18T15:29:53+0800")).toBe(false)
    expect(isValidTimestamp("2026-12-18 15:29:53+08:00")).toBe(false)
  })

  it("rejects impossible calendar and clock values", () => {
    expect(isValidTimestamp("2026-02-30T10:00:00+08:00")).toBe(false)
    expect(isValidTimestamp("2026-12-18T24:00:00+08:00")).toBe(false)
    expect(isValidTimestamp("2026-12-18T15:60:00+08:00")).toBe(false)
    expect(isValidTimestamp("2026-13-01T15:00:00+08:00")).toBe(false)
    expect(isValidTimestamp("not-a-date")).toBe(false)
    expect(isValidTimestamp(123)).toBe(false)
  })
})

describe("isValidDateOnly", () => {
  it("accepts real dates and rejects impossible ones", () => {
    expect(isValidDateOnly("2026-12-18")).toBe(true)
    expect(isValidDateOnly("2026-02-29")).toBe(false)
    expect(isValidDateOnly("2024-02-29")).toBe(true)
    expect(isValidDateOnly("2026-12-18T00:00:00Z")).toBe(false)
  })
})

describe("isPublicUrl", () => {
  it("only allows http(s) URLs", () => {
    expect(isPublicUrl("https://news.example.invalid/trial")).toBe(true)
    expect(isPublicUrl("http://news.example.invalid/trial")).toBe(true)
    expect(isPublicUrl("javascript:alert(1)")).toBe(false)
    expect(isPublicUrl("data:text/html,hi")).toBe(false)
    expect(isPublicUrl("/dashboard/events?id=1")).toBe(false)
    expect(isPublicUrl("https://news.example.invalid/a b")).toBe(false)
    expect(isPublicUrl("")).toBe(false)
  })
})

describe("strict public link and source checks", () => {
  it("accepts ordinary public links and safe business query parameters", () => {
    expect(isPublicUrl("https://news.example.invalid/trial?id=42&ai_filter_item=abc")).toBe(true)
    expect(isPublicUrl("https://news.example.invalid/trial?page=2&utm_source=wire")).toBe(true)
    expect(isPublicSourceName("示例市产业通讯")).toBe(true)
    expect(isPublicSourceName("news.example.invalid")).toBe(true)
  })

  it("rejects temporary signatures, credentials, private addresses and local hosts", () => {
    for (const url of [
      "https://news.example.invalid/a?signature=abc",
      "https://news.example.invalid/a?X-Amz-Signature=abc",
      "https://news.example.invalid/a?api_key=secret",
      "https://news.example.invalid/a?%61pi%5fkey=secret",
      "https://news.example.invalid/a?token=secret",
      "https://user:secret@news.example.invalid/a",
      "http://127.0.0.1/a",
      "http://localhost/a",
      "http://10.0.0.5/a",
      "http://192.168.1.5/a",
      "http://172.16.0.5/a",
      "http://169.254.1.1/a",
      "http://2130706433/a",
      "http://[::1]/a",
      "http://printer.local/a",
      "http://svc.internal/a",
    ]) {
      expect(isPublicUrl(url), url).toBe(false)
    }
    for (const source of [
      "http://rsshub:1200/?api_key=secret",
      "https://private.example.invalid/feed?token=secret",
      "token=secret",
      "密钥：secret",
      "rsshub",
      "localhost:5000",
    ]) {
      expect(isPublicSourceName(source), source).toBe(false)
    }
  })
})

describe("validateHomeResponse", () => {
  it("returns structured errors for corrupt payloads", () => {
    expect(validateHomeResponse(null).ok).toBe(false)
    expect(validateHomeResponse("nope").ok).toBe(false)

    const version = clone(readyHomeResponse()) as unknown as { schema_version: number }
    version.schema_version = 2
    const versionResult = validateHomeResponse(version)
    expect(versionResult.ok).toBe(false)
    if (!versionResult.ok) expect(versionResult.errors.join("\n")).toContain("schema_version")

    const missingData = clone(readyHomeResponse()) as unknown as { modules: { briefing: { data: unknown } } }
    missingData.modules.briefing.data = null
    const missingResult = validateHomeResponse(missingData)
    expect(missingResult.ok).toBe(false)
    if (!missingResult.ok) expect(missingResult.errors.join("\n")).toContain("modules.briefing.data")

    const badUrl = clone(readyHomeResponse())
    badUrl.modules.news.data!.items[0]!.url = "javascript:alert(1)"
    const urlResult = validateHomeResponse(badUrl)
    expect(urlResult.ok).toBe(false)
    if (!urlResult.ok) expect(urlResult.errors.join("\n")).toContain("modules.news.data.items[0].url")

    const leakedField = clone(readyHomeResponse()) as unknown as {
      modules: { news: { data: { items: Array<Record<string, unknown>> } } }
    }
    leakedField.modules.news.data.items[0]!.private_feed_url = "https://private.example.invalid/rss"
    const leakResult = validateHomeResponse(leakedField)
    expect(leakResult.ok).toBe(false)
  })

  it("requires as_of to be the latest generated_at among usable modules", () => {
    const response = clone(readyHomeResponse())
    response.as_of = "2026-12-18T15:29:45+08:00"
    const result = validateHomeResponse(response)
    expect(result.ok).toBe(false)
    if (!result.ok) expect(result.errors.join("\n")).toContain("as_of")

    const nullAsOf = clone(readyHomeResponse())
    nullAsOf.as_of = null
    expect(validateHomeResponse(nullAsOf).ok).toBe(false)
  })

  it("accepts the all-unavailable 503 body only with as_of null", () => {
    const response = allUnavailableResponse()
    expect(validateHomeResponse(response).ok).toBe(true)
    expect(allModulesUnavailable(response)).toBe(true)

    const withAsOf = clone(response)
    withAsOf.as_of = "2026-12-18T15:29:53+08:00"
    expect(validateHomeResponse(withAsOf).ok).toBe(false)
    expect(allModulesUnavailable(allUnavailableResponse())).toBe(true)
    expect(allModulesUnavailable(readyHomeResponse())).toBe(false)
  })

  it("accepts optional public reason/uncertainty fields and rejects bad types", () => {
    const response = clone(readyHomeResponse())
    expect(response.modules.news.data!.items[0]!.reason).toBeTruthy()
    expect(validateHomeResponse(response).ok).toBe(true)

    const bad = clone(readyHomeResponse()) as unknown as { modules: { news: { data: { items: Array<Record<string, unknown>> } } } }
    bad.modules.news.data.items[0]!.uncertainty = ["not", "a", "string"]
    expect(validateHomeResponse(bad).ok).toBe(false)
  })

  it("accepts an event id of null (original link only) and nullable ingestion states", () => {
    const response = clone(readyHomeResponse())
    response.modules.news.data!.items[0]!.event_id = null
    response.modules.event_changes.data!.highlights[0]!.event_id = null
    response.modules.news.ingestion_state = null
    expect(validateHomeResponse(response).ok).toBe(true)
  })
})

describe("extended event and news contract fields", () => {
  it("accepts valid optional fields", () => {
    const response = clone(readyHomeResponse())
    response.modules.news.data!.items[0]!.event_version = 3
    const item = response.modules.event_changes.data!.highlights[0]!
    item.block_label = "待验证"
    item.background_note = "此前已有否认／更正，新增报道不代表推翻"
    item.sources[0]!.observed_at = "2026-12-18T15:08:00+08:00"
    response.modules.event_changes.data!.data_state_label = ""
    response.modules.event_changes.data!.stale = false
    expect(validateHomeResponse(response).ok).toBe(true)
  })

  it("rejects malformed optional fields and private links/sources in every module", () => {
    const cases: Array<(value: ReturnType<typeof readyHomeResponse>) => void> = [
      (value) => { value.modules.news.data!.items[0]!.event_version = -1 },
      (value) => { value.modules.event_changes.data!.highlights[0]!.block_label = "  " },
      (value) => { value.modules.event_changes.data!.highlights[0]!.background_note = 5 as never },
      (value) => { value.modules.event_changes.data!.stale = "yes" as never },
      (value) => { value.modules.event_changes.data!.data_state_label = 7 as never },
      (value) => { value.modules.event_changes.data!.highlights[0]!.sources[0]!.observed_at = "bad" },
      (value) => { value.modules.news.data!.items[0]!.url = "https://news.example.invalid/a?signature=x" },
      (value) => { value.modules.news.data!.items[0]!.source = "http://rsshub:1200/?api_key=secret" },
      (value) => { value.modules.briefing.data!.themes[0]!.articles[0]!.url = "http://127.0.0.1/a" },
      (value) => { value.modules.briefing.data!.themes[0]!.articles[0]!.source = "token=secret" },
      (value) => { value.modules.event_changes.data!.highlights[0]!.sources[0]!.url = "http://localhost/a" },
      (value) => { value.modules.event_changes.data!.highlights[0]!.sources[0]!.publisher = "http://private.example/feed" },
    ]
    for (const mutate of cases) {
      const response = clone(readyHomeResponse())
      mutate(response)
      expect(validateHomeResponse(response).ok).toBe(false)
    }
  })
})
