import { describe, expect, it } from "vitest"
import {
  formatCollectedTime,
  formatEditionStamp,
  formatMonthDay,
  formatPercent,
  formatReportDate,
  formatScore,
  formatTimeHm,
  collectedTimeParts,
  shanghaiParts,
} from "@/lib/format"

describe("Asia/Shanghai formatting", () => {
  it("converts UTC input to Shanghai time", () => {
    expect(formatTimeHm("2026-12-18T07:12:00Z")).toBe("15:12")
    expect(formatEditionStamp("2026-12-18T07:29:53Z")).toBe("12 月 18 日 周五 · 北京时间 15:29")
    expect(shanghaiParts("2026-12-18T16:05:00Z")).toMatchObject({ month: 12, day: 19, hour: 0, minute: 5, dateKey: "2026-12-19" })
  })

  it("keeps date-only report dates on their original calendar day", () => {
    expect(formatReportDate("2026-12-18")).toBe("12 月 18 日")
    expect(formatMonthDay("2026-12-14")).toBe("12 月 14 日")
    expect(formatMonthDay("2026-12-18T15:29:53+08:00")).toBe("12 月 18 日")
  })

  it("adds the date when a collected time crosses the Shanghai day boundary", () => {
    const reference = "2026-12-18T23:59:00+08:00"
    expect(formatCollectedTime("2026-12-18T15:12:00+08:00", reference)).toBe("15:12")
    expect(formatCollectedTime("2026-12-18T15:12:00+08:00", "2026-12-19T00:05:00+08:00")).toBe("12 月 18 日 15:12")
    expect(formatCollectedTime("2026-12-18T15:12:00+08:00", reference, { forceDate: true })).toBe("12 月 18 日 15:12")
    expect(formatCollectedTime("2026-12-18T15:12:00+08:00", null)).toBe("15:12")
  })

  it("splits collected time into hh:mm and an optional date label", () => {
    expect(collectedTimeParts("2026-12-18T15:12:00+08:00", "2026-12-18T15:29:53+08:00")).toEqual({ hm: "15:12", dateLabel: null })
    expect(collectedTimeParts("2026-12-18T15:12:00+08:00", "2026-12-19T00:05:00+08:00")).toEqual({ hm: "15:12", dateLabel: "12 月 18 日" })
    expect(collectedTimeParts("2026-12-18T15:12:00+08:00", "2026-12-18T15:29:53+08:00", { forceDate: true })).toEqual({ hm: "15:12", dateLabel: "12 月 18 日" })
  })

  it("formats scores and signed percentages", () => {
    expect(formatScore(8.7)).toBe("8.7")
    expect(formatScore(7)).toBe("7.0")
    expect(formatPercent(1.24)).toBe("+1.24%")
    expect(formatPercent(-0.5)).toBe("−0.50%")
    expect(formatPercent(0)).toBe("0.00%")
  })

  it("throws on invalid input", () => {
    expect(() => formatTimeHm("not-a-date")).toThrow()
    expect(() => formatReportDate("2026/12/18")).toThrow()
  })
})
