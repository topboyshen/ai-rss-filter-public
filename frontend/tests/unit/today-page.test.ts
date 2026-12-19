import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, it } from "vitest"
import TodayPage from "@/pages/TodayPage.vue"
import NewsRow from "@/components/NewsRow.vue"
import { HomeFeedController, setSharedHomeFeed } from "@/composables/homeFeed"
import type { HomeSource } from "@/api/homeClient"
import {
  fallbackOnlyHomeResponse,
  fourSectionHomeResponse,
} from "@/api/synthetic/homeFixtures"
import type { HomeResponse } from "@/api/types"

const backendFixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/home/backend-event-changes.json"), "utf8"),
) as HomeResponse

const stubSource: HomeSource = { fetchHome: () => Promise.resolve({ kind: "aborted" }) }

function installSnapshot(response: HomeResponse): void {
  const controller = new HomeFeedController({ source: stubSource })
  controller.state.snapshot = { response, receivedAt: 1, key: JSON.stringify(response) }
  setSharedHomeFeed(controller)
}

function mountToday() {
  return mount(TodayPage, {
    global: {
      stubs: {
        RouterLink: { template: "<a><slot /></a>" },
      },
    },
  })
}

afterEach(() => {
  setSharedHomeFeed(null)
})

describe("TodayPage renders server groups and backend event fields", () => {
  it("shows all four server news sections in order with multiple strong items", async () => {
    installSnapshot(fourSectionHomeResponse())
    const wrapper = mountToday()
    await flushPromises()
    expect(wrapper.get('[data-testid="lead-section"]').text()).toBe("近 12 小时 · 强信号")
    const headings = ["fresh_strong", "fresh_observe", "fallback_strong", "fallback_observe"].map((section) =>
      wrapper.get(`[data-testid="section-group-${section}"] h3`).text(),
    )
    expect(headings).toEqual([
      "近 12 小时 · 强信号",
      "近 12 小时 · 重点观察",
      "12–48 小时回看 · 强信号",
      "12–48 小时回看 · 重点观察",
    ])
    const strongGroup = wrapper.get('[data-testid="section-group-fresh_strong"]')
    expect(strongGroup.text()).toContain("松野电气完成配电改造项目首批设备交付")
    expect(wrapper.get('[data-testid="more-link"]').text()).toContain("本版快讯 6 条")
  })

  it("keeps fallback-only editions identifiable when sorted by collected time", async () => {
    installSnapshot(fallbackOnlyHomeResponse())
    const wrapper = mountToday()
    await flushPromises()
    expect(wrapper.get('[data-testid="lead-section"]').text()).toBe("12–48 小时回看 · 强信号")
    expect(wrapper.get('[data-testid="section-group-fallback_observe"] h3').text()).toBe("12–48 小时回看 · 重点观察")
    const fallbackObserve = fallbackOnlyHomeResponse().modules.news.data!.items[1]!
    const row = mount(NewsRow, {
      props: { item: fallbackObserve, referenceIso: null, index: 0 },
      global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
    })
    expect(row.get('[data-testid="news-section"]').text()).toBe("12–48 小时回看 · 重点观察")
  })

  it("consumes backend-projected event changes and keeps evidence time separate", async () => {
    installSnapshot(backendFixture)
    const wrapper = mountToday()
    await flushPromises()
    const panel = wrapper.get('[data-testid="event-changes"]')
    expect(panel.text()).toContain("要求澄清／问询 · 非否认")
    expect(panel.text()).toContain("待验证")
    expect(panel.text()).toContain("此前已有否认／更正，新增报道不代表推翻")
    const sourceMeta = panel.findAll('[data-testid="change-source-meta"]')
    expect(sourceMeta[0]!.text()).toContain("证据入库 12 月 18 日 15:08")
  })
})
