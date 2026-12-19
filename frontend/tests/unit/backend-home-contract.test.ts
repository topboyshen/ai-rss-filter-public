import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import Ajv2020 from "ajv/dist/2020.js"
import addFormats from "ajv-formats"
import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, it } from "vitest"
import TodayPage from "@/pages/TodayPage.vue"
import { createHttpHomeSource, type HomeSource } from "@/api/homeClient"
import { validateHomeResponse } from "@/api/validateHome"
import type { HomeResponse } from "@/api/types"
import { HomeFeedController, setSharedHomeFeed } from "@/composables/homeFeed"

const root = resolve(process.cwd())
const schema = JSON.parse(readFileSync(resolve(root, "contracts/home.v1.schema.json"), "utf8")) as object
const ajv = new Ajv2020({ allErrors: true, strict: false })
addFormats(ajv)
const schemaValidate = ajv.compile(schema)

function fixture(name: string): HomeResponse {
  return JSON.parse(readFileSync(resolve(root, "tests/fixtures/home", name), "utf8")) as HomeResponse
}

const ready = fixture("backend-home-ready.json")
const partial = fixture("backend-home-partial.json")
const invalid = fixture("backend-home-invalid-space-url.json")
const stubSource: HomeSource = { fetchHome: () => Promise.resolve({ kind: "aborted" }) }

function mountWith(response: HomeResponse) {
  const controller = new HomeFeedController({ source: stubSource })
  controller.state.snapshot = { response, receivedAt: 1, key: JSON.stringify(response) }
  setSharedHomeFeed(controller)
  return mount(TodayPage, {
    global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
  })
}

afterEach(() => {
  setSharedHomeFeed(null)
})

describe("real Python projection fixtures across schema, runtime and Vue", () => {
  it("accepts real all-ready and partial responses in both contract validators", () => {
    for (const response of [ready, partial]) {
      expect(schemaValidate(response)).toBe(true)
      expect(validateHomeResponse(response).ok).toBe(true)
    }
    expect(ready.modules.news.data!.items[0]!.url).toBe("https://news.example/Annual%20Report.pdf")
    expect(partial.modules.news.state).toBe("unavailable")
    expect(partial.modules.news.data).toBeNull()
  })

  it("rejects an unencoded whitespace URL in schema, runtime and HTTP client", async () => {
    expect(schemaValidate(invalid)).toBe(false)
    const validation = validateHomeResponse(invalid)
    expect(validation.ok).toBe(false)
    const source = createHttpHomeSource({
      fetchImpl: (async () => new Response(JSON.stringify(invalid), { status: 200 })) as unknown as typeof fetch,
    })
    const result = await source.fetchHome({ signal: new AbortController().signal })
    expect(result.kind).toBe("corrupt")
  })

  it("renders all three modules from the real all-ready response", async () => {
    const wrapper = mountWith(ready)
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain("澄川材料披露储能新线试产进度，量产时间仍待确认")
    expect(text).toContain("储能项目进展")
    expect(text).toContain("首次出现")
    expect(wrapper.get('[data-testid="edition-stamp"]').text()).toContain("10:00")
    expect(wrapper.find('[data-testid="news-unavailable"]').exists()).toBe(false)
  })

  it("renders both remaining modules when the rejected module is unavailable", async () => {
    const wrapper = mountWith(partial)
    await flushPromises()
    expect(wrapper.get('[data-testid="news-unavailable"]').text()).toContain("新闻暂不可用")
    const text = wrapper.text()
    expect(text).toContain("储能项目进展")
    expect(text).toContain("首次出现")
    expect(text).toContain("快讯当前不可用")
  })
})
