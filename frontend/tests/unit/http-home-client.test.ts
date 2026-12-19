import { describe, expect, it, vi } from "vitest"
import { createHttpHomeSource, parseRetryAfter } from "@/api/homeClient"
import { allUnavailableResponse, readyHomeResponse } from "@/api/synthetic/homeFixtures"

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  })
}

describe("parseRetryAfter", () => {
  const now = Date.parse("2026-12-19T07:00:00Z")
  it("parses delta seconds and HTTP dates without a one-hour cap", () => {
    expect(parseRetryAfter("20", now)).toBe(20)
    expect(parseRetryAfter("0", now)).toBe(0)
    expect(parseRetryAfter("7200", now)).toBe(7200)
    expect(parseRetryAfter("99999", now)).toBe(99999)
    expect(parseRetryAfter(new Date(now + 45_000).toUTCString(), now)).toBe(45)
    expect(parseRetryAfter("nonsense", now)).toBeNull()
    expect(parseRetryAfter(null, now)).toBeNull()
  })
})

describe("createHttpHomeSource", () => {
  it("requests the same-origin endpoint without cookies or query parameters", async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(readyHomeResponse()))
    const source = createHttpHomeSource({ fetchImpl: fetchImpl as unknown as typeof fetch, now: () => 1000 })
    const controller = new AbortController()
    const result = await source.fetchHome({ signal: controller.signal })
    expect(result.kind).toBe("ok")
    expect(fetchImpl).toHaveBeenCalledTimes(1)
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe("/api/v1/home")
    expect(url).not.toContain("?")
    expect(init.method).toBe("GET")
    expect(init.credentials).toBe("omit")
    expect(init.cache).toBe("no-store")
    expect(init.headers).toEqual({ Accept: "application/json" })
    expect(init.signal).toBe(controller.signal)
  })

  it("maps a 503 all-unavailable body with Retry-After", async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(allUnavailableResponse(), 503, { "Retry-After": "30" }))
    const source = createHttpHomeSource({ fetchImpl: fetchImpl as unknown as typeof fetch })
    const result = await source.fetchHome({ signal: new AbortController().signal })
    expect(result.kind).toBe("unavailable")
    if (result.kind === "unavailable") {
      expect(result.status).toBe(503)
      expect(result.retryAfterSeconds).toBe(30)
      expect(result.response.as_of).toBeNull()
    }
  })

  it("rejects corrupt bodies, wrong versions and timezone-less timestamps", async () => {
    const invalidJson = new Response("{not json", { status: 200 })
    const source1 = createHttpHomeSource({ fetchImpl: (async () => invalidJson) as unknown as typeof fetch })
    expect((await source1.fetchHome({ signal: new AbortController().signal })).kind).toBe("corrupt")

    const wrongVersion = readyHomeResponse() as unknown as { schema_version: number }
    wrongVersion.schema_version = 2
    const source2 = createHttpHomeSource({ fetchImpl: (async () => jsonResponse(wrongVersion)) as unknown as typeof fetch })
    expect((await source2.fetchHome({ signal: new AbortController().signal })).kind).toBe("corrupt")

    const noTimezone = readyHomeResponse()
    noTimezone.modules.news.data!.items[0]!.first_seen_at = "2026-12-18T15:12:00"
    const source3 = createHttpHomeSource({ fetchImpl: (async () => jsonResponse(noTimezone)) as unknown as typeof fetch })
    expect((await source3.fetchHome({ signal: new AbortController().signal })).kind).toBe("corrupt")
  })

  it("treats a 200 all-unavailable body as unavailable", async () => {
    const source = createHttpHomeSource({
      fetchImpl: (async () => jsonResponse(allUnavailableResponse(), 200)) as unknown as typeof fetch,
    })
    const result = await source.fetchHome({ signal: new AbortController().signal })
    expect(result.kind).toBe("unavailable")
  })

  it("handles 503 without a valid contract body, 429 and other status codes", async () => {
    const source503 = createHttpHomeSource({
      fetchImpl: (async () => new Response("<html>bad gateway</html>", { status: 503 })) as unknown as typeof fetch,
    })
    const r503 = await source503.fetchHome({ signal: new AbortController().signal })
    expect(r503.kind).toBe("http_error")
    if (r503.kind === "http_error") expect(r503.status).toBe(503)

    const source429 = createHttpHomeSource({
      fetchImpl: (async () => new Response("slow down", { status: 429, headers: { "Retry-After": "20" } })) as unknown as typeof fetch,
    })
    const r429 = await source429.fetchHome({ signal: new AbortController().signal })
    expect(r429).toEqual({ kind: "rate_limited", status: 429, retryAfterSeconds: 20 })

    const source500 = createHttpHomeSource({
      fetchImpl: (async () => new Response("err", { status: 500 })) as unknown as typeof fetch,
    })
    const r500 = await source500.fetchHome({ signal: new AbortController().signal })
    expect(r500.kind).toBe("http_error")
  })

  it("distinguishes aborts from network failures", async () => {
    const aborting = createHttpHomeSource({
      fetchImpl: (async () => {
        const error = new Error("aborted")
        error.name = "AbortError"
        throw error
      }) as unknown as typeof fetch,
    })
    expect((await aborting.fetchHome({ signal: new AbortController().signal })).kind).toBe("aborted")

    const offline = createHttpHomeSource({
      fetchImpl: (async () => {
        throw new TypeError("Failed to fetch")
      }) as unknown as typeof fetch,
    })
    const result = await offline.fetchHome({ signal: new AbortController().signal })
    expect(result.kind).toBe("network")
  })
})
