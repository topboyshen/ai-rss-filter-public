import { describe, expect, it } from "vitest"
import {
  buildStatusNotices,
  changeBlockLabel,
  describeFeedError,
  describeMarketItem,
  groupNewsBySection,
  pendingNotice,
  retainedNotice,
  retryHint,
  sectionLabel,
  statusLabel,
} from "@/lib/status"
import {
  emptyHomeResponse,
  fallbackOnlyHomeResponse,
  fourSectionHomeResponse,
  missingBriefingResponse,
  noopIngestionResponse,
  partialIngestionResponse,
  readyHomeResponse,
  staleHomeResponse,
} from "@/api/synthetic/homeFixtures"
import type { HomeFeedError, HomeSnapshot } from "@/composables/homeFeed"

function snapshotOf(response = readyHomeResponse(), receivedAt = 1): HomeSnapshot {
  return { response, receivedAt, key: JSON.stringify(response) }
}

describe("home status labels and notices", () => {
  it("labels complete, partial, noop, stale and empty editions", () => {
    expect(statusLabel(readyHomeResponse())).toBe("采集完整")
    expect(statusLabel(partialIngestionResponse())).toBe("部分采集")
    const live = { finished: 50, failed: 0, notQueued: 0, queue: { asOf: 60, active: 0, staged: 0 } }
    expect(statusLabel(partialIngestionResponse(), live)).toBe("待评队列已清空")
    expect(statusLabel(partialIngestionResponse(), { ...live, failed: 1 })).toBe("部分采集")
    expect(statusLabel(partialIngestionResponse(), { ...live, notQueued: 1 })).toBe("部分采集")
    expect(statusLabel(partialIngestionResponse(), { ...live, queue: { ...live.queue, active: 5 } })).toBe("仍有待评")
    expect(statusLabel(noopIngestionResponse())).toBe("未采集")
    expect(statusLabel(staleHomeResponse())).toBe("旧版快照")
    expect(statusLabel(emptyHomeResponse())).toBe("采集完整")
  })

  it("shows cross-day only when the event report date crossed and uses original times otherwise", () => {
    const now = new Date("2026-12-19T09:00:00+08:00")
    const notices = buildStatusNotices(staleHomeResponse(), { now })
    expect(notices.map((notice) => notice.id)).toEqual(["stale-news", "stale-briefing", "stale"])
    expect(notices.find((notice) => notice.id === "stale")!.text)
      .toBe("已跨日，当前保留 12 月 18 日的上一版内容。事件与报告仍按原日期展示。")
    expect(notices.find((notice) => notice.id === "stale-news")!.text)
      .toBe("快讯数据已过期（生成于 12 月 18 日 15:29），当前内容仅供参考。")
    const sameDay = buildStatusNotices(staleHomeResponse(), { now: new Date("2026-12-18T16:00:00+08:00") })
    expect(sameDay.some((notice) => notice.id === "stale")).toBe(false)
    expect(sameDay.find((notice) => notice.id === "stale-event_changes")!.text)
      .toBe("事件变化数据已过期（生成于 12 月 18 日 15:29），当前内容仅供参考。")
  })

  it("uses module labels and marks unavailable modules without claiming complete", () => {
    const missing = missingBriefingResponse()
    expect(statusLabel(missing)).toBe("部分不可用")
    const notices = buildStatusNotices(missing, { now: new Date("2026-12-18T16:00:00+08:00") })
    expect(notices.find((notice) => notice.id === "unavailable-briefing")?.text)
      .toContain("简报当前不可用，其余模块仍可阅读")
    const mixed = readyHomeResponse()
    mixed.modules.event_changes.ingestion_state = "noop"
    expect(statusLabel(mixed)).toBe("部分未采集")
    expect(buildStatusNotices(mixed, { now: new Date("2026-12-18T16:00:00+08:00") })
      .find((notice) => notice.id === "ingestion-noop")?.text).toContain("部分模块")
  })

  it("reports incomplete and noop ingestion, and stays silent when complete", () => {
    expect(buildStatusNotices(readyHomeResponse())).toEqual([])
    const partial = buildStatusNotices(partialIngestionResponse())
    expect(partial.map((notice) => notice.id)).toEqual(["ingestion-incomplete"])
    expect(partial[0]!.text).toContain("上轮抓取或评分未全部完成")
    expect(partial[0]!.text).toContain("快照生成时间 12 月 18 日 15:29")
    expect(partial[0]!.text).not.toContain("数据时间")
    const noop = buildStatusNotices(noopIngestionResponse())
    expect(noop.map((notice) => notice.id)).toEqual(["ingestion-noop"])
  })

  it("does not invent notices for an empty but ready edition", () => {
    expect(buildStatusNotices(emptyHomeResponse())).toEqual([])
  })

  it("maps all four server news sections and event-change blocks to public labels", () => {
    expect(sectionLabel("fresh_strong")).toBe("近 12 小时 · 强信号")
    expect(sectionLabel("fresh_observe")).toBe("近 12 小时 · 重点观察")
    expect(sectionLabel("fallback_strong")).toBe("12–48 小时回看 · 强信号")
    expect(sectionLabel("fallback_observe")).toBe("12–48 小时回看 · 重点观察")
    expect(changeBlockLabel({ block: "new", correction_kind: "" })).toBe("新增")
    expect(changeBlockLabel({ block: "pending", correction_kind: "" })).toBe("待验证")
    expect(changeBlockLabel({ block: "advanced", correction_kind: "" })).toBe("推进")
    expect(changeBlockLabel({ block: "correction", correction_kind: "request" })).toBe("要求澄清／问询 · 非否认")
    expect(changeBlockLabel({ block: "correction", correction_kind: "denial" })).toBe("澄清／更正线索")
    expect(changeBlockLabel({ block: "pending", correction_kind: "", block_label: "后端分类" })).toBe("后端分类")
  })

  it("preserves server order across four sections and fallback-only editions", () => {
    const four = fourSectionHomeResponse().modules.news.data!.items
    const groups = groupNewsBySection(four)
    expect(groups.map((group) => group.section)).toEqual([
      "fresh_strong", "fresh_observe", "fallback_strong", "fallback_observe",
    ])
    expect(groups.map((group) => group.items.length)).toEqual([2, 2, 1, 1])
    expect(groups[0]!.items.map((entry) => entry.index)).toEqual([0, 1])
    expect(groups[0]!.items.map((entry) => entry.item.importance_score)).toEqual([8.7, 8.6])
    expect(groups.flatMap((group) => group.items.map((entry) => entry.item.title)))
      .toEqual(four.map((item) => item.title))
    const fallback = fallbackOnlyHomeResponse()
    expect(fallback.modules.news.data!.fresh_count).toBe(0)
    expect(groupNewsBySection(fallback.modules.news.data!.items).map((group) => group.section))
      .toEqual(["fallback_strong", "fallback_observe"])
  })
})

describe("market background quotes", () => {
  it("shows 暂无行情 for missing quotes and never 0%", () => {
    const view = describeMarketItem({ label: "样本指数", value: null, change_pct: null, direction: null })
    expect(view.valueText).toBe("暂无行情")
    expect(view.changeText).toBe("")
    expect(view.tone).toBe("missing")
    expect(view.changeText).not.toContain("0%")
  })

  it("pairs red/green with symbols and words", () => {
    const up = describeMarketItem({ label: "样本指数", value: "3,120.50", change_pct: 1.24, direction: "up" })
    expect(up.tone).toBe("up")
    expect(up.changeText).toBe("▲ 涨 +1.24%")
    const down = describeMarketItem({ label: "样本指数", value: "3,100.00", change_pct: -0.8, direction: "down" })
    expect(down.tone).toBe("down")
    expect(down.changeText).toBe("▼ 跌 −0.80%")
    const flat = describeMarketItem({ label: "样本指数", value: "3,110.00", change_pct: 0, direction: "flat" })
    expect(flat.tone).toBe("flat")
    expect(flat.changeText).toBe("▬ 平 0.00%")
  })

  it("derives direction from change_pct when direction is absent", () => {
    const up = describeMarketItem({ label: "样本指数", change_pct: 2 })
    expect(up.tone).toBe("up")
    expect(up.changeText).toBe("▲ 涨 +2.00%")
  })

  it("renders qualitative public background values without inventing a quote", () => {
    const view = describeMarketItem({ label: "方向关系", value: "双轴独立观察", note: "非当日涨跌判断" })
    expect(view.tone).toBe("plain")
    expect(view.valueText).toBe("双轴独立观察")
    expect(view.changeText).toBe("")
    expect(view.changeText).not.toContain("暂无行情")
    expect(view.changeText).not.toContain("0%")
  })
})

describe("feed error and update copy", () => {
  it("describes each error kind and retry hint in Shanghai time", () => {
    const error: HomeFeedError = {
      kind: "rate_limited",
      status: 429,
      retryAfterSeconds: 20,
      retryAt: Date.parse("2026-12-19T07:30:00Z"),
      at: Date.parse("2026-12-19T07:29:40Z"),
    }
    expect(describeFeedError(error)).toBe("请求过于频繁，服务要求稍后重试。")
    expect(retryHint(error)).toBe("将在 15:30 自动重试。")
    expect(retryHint(null)).toBe("")
  })

  it("marks local retained content with the last verifiable time", () => {
    const snapshot = snapshotOf(readyHomeResponse(), 0)
    const error: HomeFeedError = { kind: "network", status: null, retryAfterSeconds: null, retryAt: null, at: 0 }
    expect(retainedNotice(snapshot, error)).toBe("无法连接数据服务。当前显示本地留存内容（上次可核实 12 月 18 日 15:29）。")
  })

  it("describes pending updates with the new item count", () => {
    const current = snapshotOf(readyHomeResponse())
    const updated = readyHomeResponse()
    updated.modules.news.data!.items.unshift({ ...updated.modules.news.data!.items[0]!, title: "新增示例" })
    const pending = snapshotOf(updated)
    expect(pendingNotice(current, pending)).toBe("有 1 条新快讯，阅读位置已保留。")
    expect(pendingNotice(current, snapshotOf(readyHomeResponse()))).toBe("有新版本，阅读位置已保留。")
  })
})
