import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import Ajv2020 from "ajv/dist/2020.js"
import addFormats from "ajv-formats"
import { describe, expect, it } from "vitest"
import { validateHomeResponse } from "@/api/validateHome"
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
} from "@/api/synthetic/homeFixtures"

const root = resolve(process.cwd())
const schema = JSON.parse(readFileSync(resolve(root, "contracts/home.v1.schema.json"), "utf8")) as object
const ajv = new Ajv2020({ allErrors: true, strict: false })
addFormats(ajv)
const schemaValidate = ajv.compile(schema)

const fixtureDir = resolve(root, "tests/fixtures/home")
function loadFixture(name: string): unknown {
  return JSON.parse(readFileSync(resolve(fixtureDir, name), "utf8")) as unknown
}
function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

const POSITIVE_FIXTURES = [
  "empty.json",
  "stale.json",
  "partial-ingestion.json",
  "noop-ingestion.json",
  "missing-briefing.json",
  "unavailable-503.json",
  "updated.json",
  "backend-event-changes.json",
  "backend-home-ready.json",
  "backend-home-partial.json",
]

const NEGATIVE_FIXTURES = [
  "corrupt-version.json",
  "corrupt-timestamp.json",
  "corrupt-ready-null-data.json",
  "corrupt-unavailable-data.json",
  "corrupt-url.json",
  "corrupt-highlights-overflow.json",
  "corrupt-no-evidence.json",
  "corrupt-extra-field.json",
  "backend-home-invalid-space-url.json",
]

describe("home v1 contract schema and runtime validator", () => {
  it("compiles the JSON Schema and accepts the handoff example", () => {
    const example = loadFixture("home.example.json")
    expect(schemaValidate(example)).toBe(true)
    expect(validateHomeResponse(example).ok).toBe(true)
  })

  it.each(POSITIVE_FIXTURES)("accepts positive fixture %s in both schema and runtime validator", (name) => {
    const fixture = loadFixture(name)
    expect(schemaValidate(fixture)).toBe(true)
    const result = validateHomeResponse(fixture)
    expect(result.ok).toBe(true)
  })

  it.each(NEGATIVE_FIXTURES)("rejects negative fixture %s in both schema and runtime validator", (name) => {
    const fixture = loadFixture(name)
    expect(schemaValidate(fixture)).toBe(false)
    expect(validateHomeResponse(fixture).ok).toBe(false)
  })

  it("keeps cross-field as_of rules beyond JSON Schema", () => {
    const mismatch = loadFixture("corrupt-as-of-mismatch.json")
    // JSON Schema cannot compare timestamps; the runtime validator must reject it.
    expect(schemaValidate(mismatch)).toBe(true)
    expect(validateHomeResponse(mismatch).ok).toBe(false)

    const allNull = clone(loadFixture("unavailable-503.json")) as { as_of: unknown; modules: Record<string, { state: string }> }
    allNull.as_of = "2026-12-18T15:29:53+08:00"
    expect(validateHomeResponse(allNull).ok).toBe(false)
  })

  it("validates every synthetic scenario response", () => {
    const responses = [
      readyHomeResponse(),
      updatedHomeResponse(),
      staleHomeResponse(),
      missingBriefingResponse(),
      partialIngestionResponse(),
      noopIngestionResponse(),
      emptyHomeResponse(),
      fourSectionHomeResponse(),
      fallbackOnlyHomeResponse(),
      allUnavailableResponse(),
    ]
    for (const response of responses) {
      expect(schemaValidate(response)).toBe(true)
      expect(validateHomeResponse(response).ok).toBe(true)
    }
  })

  it("keeps stale snapshots on their original calendar date and week", () => {
    const stale = loadFixture("stale.json") as {
      modules: { event_changes: { state: string; data: { report_date: string; week: string } } }
    }
    expect(stale.modules.event_changes.state).toBe("stale")
    expect(stale.modules.event_changes.data.report_date).toBe("2026-12-18")
    expect(stale.modules.event_changes.data.week).toBe("2026-12-14")
  })

  it("agrees on additional contract edge cases", () => {
    const base = readyHomeResponse()
    const cases: Array<[string, unknown]> = []

    const missingModule = clone(base) as unknown as { modules: Record<string, unknown> }
    delete missingModule.modules.briefing
    cases.push(["missing module", missingModule])

    const badState = clone(base)
    ;(badState.modules.news as { state: string }).state = "ok"
    cases.push(["unknown state", badState])

    const badIngestion = clone(base)
    ;(badIngestion.modules.news as { ingestion_state: string }).ingestion_state = "partial"
    cases.push(["unknown ingestion_state", badIngestion])

    const negativeScore = clone(base)
    negativeScore.modules.news.data!.items[0]!.importance_score = -1
    cases.push(["negative score", negativeScore])

    const highScore = clone(base)
    highScore.modules.news.data!.items[0]!.importance_score = 10.5
    cases.push(["score over 10", highScore])

    const tooManyItems = clone(base)
    const item = tooManyItems.modules.news.data!.items[0]!
    tooManyItems.modules.news.data!.items = Array.from({ length: 16 }, () => clone(item))
    cases.push(["16 news items", tooManyItems])

    const themeNoArticles = clone(base)
    themeNoArticles.modules.briefing.data!.themes[0]!.articles = []
    cases.push(["theme without articles", themeNoArticles])

    const noSources = clone(base)
    noSources.modules.event_changes.data!.highlights[0]!.sources = []
    cases.push(["event change without evidence", noSources])

    const whitespaceTitle = clone(base)
    whitespaceTitle.modules.news.data!.items[0]!.title = "   "
    cases.push(["whitespace title", whitespaceTitle])

    const badUrl = clone(base)
    badUrl.modules.news.data!.items[0]!.url = "data:text/html,hi"
    cases.push(["data URL", badUrl])

    const badDate = clone(base)
    badDate.modules.event_changes.data!.report_date = "2026-02-30"
    cases.push(["impossible report date", badDate])

    const badReason = clone(base) as unknown as { modules: { news: { data: { items: Array<Record<string, unknown>> } } } }
    badReason.modules.news.data.items[0]!.reason = 42
    cases.push(["non-string reason", badReason])

    const badVersion = clone(base)
    ;(badVersion.modules.news.data!.items[0] as unknown as Record<string, unknown>).event_version = -1
    cases.push(["negative event version", badVersion])

    const badObserved = clone(base)
    ;(badObserved.modules.event_changes.data!.highlights[0]!.sources[0] as unknown as Record<string, unknown>).observed_at = "not-a-time"
    cases.push(["bad source observed_at", badObserved])

    const blankBlockLabel = clone(base)
    ;(blankBlockLabel.modules.event_changes.data!.highlights[0] as unknown as Record<string, unknown>).block_label = "  "
    cases.push(["blank block_label", blankBlockLabel])

    const badStale = clone(base)
    ;(badStale.modules.event_changes.data as unknown as Record<string, unknown>).stale = "false"
    cases.push(["non-boolean stale", badStale])

    const badBackgroundNote = clone(base)
    ;(badBackgroundNote.modules.event_changes.data!.highlights[0] as unknown as Record<string, unknown>).background_note = 7
    cases.push(["non-string background_note", badBackgroundNote])

    for (const [label, value] of cases) {
      const schemaOk = schemaValidate(value)
      const runtime = validateHomeResponse(value)
      expect(runtime.ok, `${label}: runtime validator should reject`).toBe(false)
      expect(schemaOk, `${label}: schema should reject`).toBe(false)
    }
  })

  it("rejects ready or stale modules without a trusted generated_at", () => {
    const response = clone(readyHomeResponse())
    response.modules.news.generated_at = null
    expect(schemaValidate(response)).toBe(false)
    expect(validateHomeResponse(response).ok).toBe(false)
  })

  it("allows empty ready collections without inventing zero placeholders", () => {
    const response = emptyHomeResponse()
    expect(response.modules.news.state).toBe("ready")
    expect(response.modules.news.data?.items).toEqual([])
    expect(validateHomeResponse(response).ok).toBe(true)
  })
})
