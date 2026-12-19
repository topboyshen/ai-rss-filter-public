import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { mount } from "@vue/test-utils"
import { afterEach, describe, expect, it } from "vitest"
import EventChangesPanel from "@/components/EventChangesPanel.vue"
import { closeOriginal, useSourceDialog } from "@/composables/sourceDialog"
import type { EventChangesData, HomeModule, HomeResponse } from "@/api/types"

const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), "tests/fixtures/home/backend-event-changes.json"), "utf8"),
) as HomeResponse

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function mountPanel(module: HomeModule<EventChangesData>) {
  return mount(EventChangesPanel, {
    props: { module },
    global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
  })
}

afterEach(() => {
  closeOriginal()
})

describe("EventChangesPanel consumes backend projection fields", () => {
  it("renders backend labels, background notes, and the evidence's own time", async () => {
    const module = clone(fixture.modules.event_changes)
    const first = module.data!.highlights[0]!
    first.latest_at = "2026-12-18T15:10:00+08:00"
    first.sources[0]!.observed_at = "2026-12-18T15:08:00+08:00"
    first.sources[0]!.url = "https://news.example.invalid/evidence-own-time"
    const wrapper = mountPanel(module)
    const text = wrapper.text()
    for (const label of ["待验证", "推进", "新增", "要求澄清／问询 · 非否认", "澄清／更正线索"]) {
      expect(text).toContain(label)
    }
    expect(text).not.toContain("pending")
    expect(text).not.toContain("advanced")
    expect(text).toContain("此前已有否认／更正，新增报道不代表推翻")
    const sourceMeta = wrapper.findAll('[data-testid="change-source-meta"]')
    expect(sourceMeta[0]!.text()).toContain("news.example.invalid")
    expect(sourceMeta[0]!.text()).toContain("证据入库 12 月 18 日 15:08")
    const latestMeta = wrapper.findAll('[data-testid="change-latest-time"]')
    expect(latestMeta[0]!.text()).toContain("组内最新入库 12 月 18 日 15:10")
    const evidenceButton = wrapper.findAll("button").find((button) => button.text().includes("证据原文"))
    expect(evidenceButton).toBeTruthy()
    await evidenceButton!.trigger("click")
    expect(useSourceDialog().state.payload?.collected_at).toBe("2026-12-18T15:08:00+08:00")
  })

  it("shows evidence-insufficient and stale states instead of raw codes or false empty copy", () => {
    const module = clone(fixture.modules.event_changes)
    module.data!.data_state = "no_ingestion"
    module.data!.data_state_label = "证据不足：当日没有任何入库记录（可能是采集中断），不代表没有发生"
    module.data!.stale = true
    module.data!.highlights = []
    module.data!.corrections = []
    const insufficient = mountPanel(module)
    expect(insufficient.text()).toContain("证据不足：当日没有任何入库记录")
    expect(insufficient.text()).toContain("证据不足，暂无法判断当前事件变化；不代表没有发生。")
    expect(insufficient.text()).not.toContain("no_ingestion")
    expect(insufficient.text()).not.toContain("暂无达到首页展示门槛")

    const stale = clone(fixture.modules.event_changes)
    stale.data!.data_state = "ok"
    stale.data!.stale = true
    const staleWrapper = mountPanel(stale)
    expect(staleWrapper.get('[data-testid="changes-stale"]').text()).toContain("事件数据可能已过期")

    const empty = clone(fixture.modules.event_changes)
    empty.data!.data_state = "ok"
    empty.data!.stale = false
    empty.data!.highlights = []
    empty.data!.corrections = []
    const emptyWrapper = mountPanel(empty)
    expect(emptyWrapper.get('[data-testid="changes-empty"]').text())
      .toBe("暂无达到首页展示门槛的事件变化，更多内容见日报")
  })

  it("keeps retained content marked when the module becomes unavailable", () => {
    const module = clone(fixture.modules.event_changes)
    module.state = "unavailable"
    module.generated_at = "2026-12-18T15:29:53+08:00"
    const retained = mountPanel(module)
    expect(retained.get('[data-testid="changes-retained"]').text()).toContain("本")
    expect(retained.get('[data-testid="changes-retained"]').text()).toContain("本地留存内容")
    expect(retained.text()).toContain("要求澄清／问询 · 非否认")

    const gone = clone(fixture.modules.event_changes)
    gone.state = "unavailable"
    gone.data = null
    const unavailable = mountPanel(gone)
    expect(unavailable.get('[data-testid="changes-unavailable"]').text()).toContain("事件变化暂不可用")
  })
})
