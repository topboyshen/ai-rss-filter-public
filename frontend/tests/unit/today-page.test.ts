import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, it } from "vitest"
import { newsRowKeys } from "@/lib/status"
import TodayPage from "@/pages/TodayPage.vue"
import NewsRow from "@/components/NewsRow.vue"
import FeedNotices from "@/components/FeedNotices.vue"
import UpdateBanner from "@/components/UpdateBanner.vue"
import { HomeFeedController, setSharedHomeFeed } from "@/composables/homeFeed"
import type { HomeFetchResult, HomeSource } from "@/api/homeClient"
import {
  fallbackOnlyHomeResponse,
  fourSectionHomeResponse,
  readyHomeResponse,
  updatedHomeResponse,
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
  it("keeps headlines for one event distinct without exposing article URLs in reading state", () => {
    const snapshot = fourSectionHomeResponse()
    const items = snapshot.modules.news.data!.items
    const sameEvent = { ...items[1], event_id: "00000000-0000-4000-8000-000000000042" }
    items[1] = { ...sameEvent, url: "https://source.test/1?tag=private" }
    items[2] = { ...sameEvent, url: "https://source.test/2" }
    installSnapshot(snapshot)
    const wrapper = mountToday()
    const ids = wrapper.findAll("[id]").map((node) => node.attributes("id"))
    expect(new Set(ids).size).toBe(ids.length)
    const keys = wrapper.findAll("article[data-reading-key]").map((node) => node.attributes("data-reading-key"))
    expect(new Set(keys).size).toBe(items.length)
    expect(keys.join(",")).toMatch(/^[a-z0-9,-]+$/)
    expect(newsRowKeys([...items].reverse()).map((row) => row.story)).toEqual([...keys].reverse())
    wrapper.unmount()
  })

  it("tracks ordinary stories independently of link tracking parameters and event assignment", () => {
    const item = readyHomeResponse().modules.news.data!.items[0]
    const revised = { ...item, event_id: null, url: item.url + "?tracking=123" }
    expect(newsRowKeys([item])[0].story).toBe(newsRowKeys([revised])[0].story)
    expect(newsRowKeys([item, item])[0].story).not.toBe(newsRowKeys([item, item])[1].story)
  })

  it("separates a wire headline from its introduction without shortening the original action", async () => {
    const response = readyHomeResponse()
    const item = response.modules.news.data!.items[0]!
    item.title = "【澄川材料披露新线试生产进展】公司同时表示，实际量产时间仍待确认。"
    installSnapshot(response)
    const wrapper = mountToday()
    await flushPromises()
    expect(wrapper.get("#lead-link").text()).toBe("澄川材料披露新线试生产进展")
    expect(wrapper.get(".lead-intro").text()).toBe("公司同时表示，实际量产时间仍待确认。")
    expect(wrapper.getComponent({ name: "OriginalAction" }).props("title")).toBe(item.title)
  })

  it.each(["【快讯】内河航线下周开行", "【北湾港新增两条内河航线】", "普通标题，不带前缀"])(
    "keeps short tags and standalone headlines intact: %s",
    async (title) => {
      const response = readyHomeResponse()
      response.modules.news.data!.items[0]!.title = title
      installSnapshot(response)
      const wrapper = mountToday()
      await flushPromises()
      expect(wrapper.get("#lead-link").text()).toBe(title)
      expect(wrapper.find(".lead-intro").exists()).toBe(false)
    },
  )

  it("keeps source caveats visible when related reports are collapsed", async () => {
    const response = readyHomeResponse()
    const theme = response.modules.briefing.data!.themes[0]!
    theme.articles.push({ ...theme.articles[0]!, title: "跟进报道", url: "https://example.org/follow-up" })
    installSnapshot(response)
    const wrapper = mountToday()
    const panel = wrapper.get('[data-testid="briefing-panel"]')
    const toggle = panel.get(".brief-sources")
    expect(panel.text()).toContain(theme.source_confirmation)
    expect(panel.text()).not.toContain("跟进报道")
    await toggle.trigger("click")
    expect(toggle.attributes("aria-expanded")).toBe("true")
    expect(panel.text()).toContain("跟进报道")
    await toggle.trigger("click")
    expect(panel.text()).not.toContain("跟进报道")
  })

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

describe("TodayPage retained state and event links", () => {
  it("marks retained event content when the module becomes unavailable", async () => {
    const degraded = readyHomeResponse()
    const retainedData = degraded.modules.event_changes.data
    degraded.modules.event_changes = {
      state: "unavailable",
      generated_at: degraded.modules.event_changes.generated_at,
      ingestion_state: "complete",
      data: retainedData,
    }
    installSnapshot(degraded)
    const wrapper = mountToday()
    await flushPromises()
    expect(wrapper.text()).toContain("事件变化当前不可用，以下为本地留存内容")
    expect(wrapper.text()).toContain("上次可核实 12 月 18 日 15:29")
    expect(wrapper.get('[data-testid="changes-retained"]').text()).toContain("本地留存内容")
    expect(wrapper.get('[data-testid="event-changes"]').text()).toContain("待验证")
  })

  it("does not render a station-event action for a null event id", () => {
    const item = { ...readyHomeResponse().modules.news.data!.items[0]!, event_id: null }
    const row = mount(NewsRow, {
      props: { item, referenceIso: null, index: 0 },
      global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
    })
    expect(row.find('[data-testid="news-event-0"]').exists()).toBe(false)
    expect(row.find("#news-link-idx-0").exists()).toBe(true)
  })

  it("keeps edition, warning, update button and scroll position coherent across pending arrival and invalidation", async () => {
    const current = readyHomeResponse()
    const next = updatedHomeResponse()
    next.modules.news.ingestion_state = "incomplete"
    next.modules.event_changes.data!.data_state = "truncated"
    next.modules.event_changes.data!.data_state_label = "证据不足：当日证据超过读取上限"
    next.modules.event_changes.data!.stale = true
    const withdrawn = updatedHomeResponse()
    withdrawn.modules.news.state = "stale"
    withdrawn.modules.briefing.state = "stale"
    withdrawn.modules.event_changes.state = "stale"
    const withdrawnRepeat = updatedHomeResponse()
    withdrawnRepeat.modules.news.state = "stale"
    withdrawnRepeat.modules.briefing.state = "stale"
    withdrawnRepeat.modules.event_changes.state = "stale"
    const steps: HomeFetchResult[] = [
      { kind: "ok", response: current, receivedAt: 1 },
      { kind: "ok", response: next, receivedAt: 2 },
      { kind: "ok", response: withdrawn, receivedAt: 3 },
      { kind: "ok", response: withdrawnRepeat, receivedAt: 4 },
      { kind: "network", message: "offline" },
    ]
    const source: HomeSource = { fetchHome: async () => steps.shift() ?? { kind: "aborted" } }
    const feed = new HomeFeedController({ source })
    setSharedHomeFeed(feed)
    const page = mountToday()
    const notices = mount(FeedNotices)
    const banner = mount(UpdateBanner)
    await feed.refresh({ force: true })
    await flushPromises()
    expect(page.get('[data-testid="edition-stamp"]').text()).toContain("15:29")
    expect(page.text()).toContain("澄川材料披露储能新线试产进度")
    expect(page.text()).not.toContain("松野电气完成配电改造项目首批设备交付")
    Object.defineProperty(window, "scrollY", { configurable: true, writable: true, value: 240 })

    await feed.refresh({ force: true })
    await flushPromises()
    expect(page.get('[data-testid="edition-stamp"]').text()).toContain("15:29")
    expect(notices.get('[data-testid="notice-ingestion-incomplete"]').text()).toContain("上轮抓取或评分未全部完成")
    expect(banner.get('[data-testid="update-notice"]').text()).toContain("有 1 条新快讯")
    expect(banner.get('[data-testid="apply-update"]').text()).toContain("查看新版")
    expect(window.scrollY).toBe(240)
    expect(page.text()).not.toContain("松野电气完成配电改造项目首批设备交付")

    await feed.refresh({ force: true })
    await flushPromises()
    expect(page.get('[data-testid="edition-stamp"]').text()).toContain("15:29")
    expect(page.text()).not.toContain("松野电气完成配电改造项目首批设备交付")
    expect(notices.text()).toContain("快讯数据已过期")
    expect(banner.find('[data-testid="update-notice"]').exists()).toBe(false)
    expect(window.scrollY).toBe(240)

    // Repeated expiry must not move the displayed edition to the unadopted time.
    await feed.refresh({ force: true })
    await flushPromises()
    expect(page.get('[data-testid="edition-stamp"]').text()).toContain("15:29")
    expect(page.get('[data-testid="edition-stamp"]').text()).not.toContain("15:36")
    expect(notices.text()).toContain("快讯数据已过期")
    expect(banner.find('[data-testid="update-notice"]').exists()).toBe(false)
    expect(window.scrollY).toBe(240)
    expect(page.text()).not.toContain("松野电气完成配电改造项目首批设备交付")

    // A later network failure retains the original displayed edition time.
    await feed.refresh({ force: true })
    await flushPromises()
    expect(page.get('[data-testid="edition-stamp"]').text()).toContain("15:29")
    expect(notices.get('[data-testid="retained-notice"]').text()).toContain("无法连接数据服务")
    expect(notices.get('[data-testid="retained-notice"]').text()).toContain("12 月 18 日 15:29")
    expect(banner.find('[data-testid="update-notice"]').exists()).toBe(false)
    expect(window.scrollY).toBe(240)
  })
})
