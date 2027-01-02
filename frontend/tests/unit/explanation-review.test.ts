import { mount } from "@vue/test-utils"
import { describe, expect, it } from "vitest"
import type { ExplanationQuality } from "../../src/api/reading"
import ExplanationReview from "../../src/components/ExplanationReview.vue"

const pending: ExplanationQuality = {
  status: "partial", label: "待人工复核", note: "本版未定稿。",
  reviewed_on: "2025-02-01",
}

function render(report: ExplanationQuality) {
  return mount(ExplanationReview, { props: { report } })
}

describe("ExplanationReview evidence boundaries", () => {
  it("uses important events as denominator and keeps the audit separate", () => {
    const wrapper = render({
      ...pending,
      blind: { start: "2025-01-02", end: "2025-01-05", events: 90, important: 30, missed_before: 5, missed_after: 2 },
      audit: { start: "2025-01-10", end: "2025-01-12", cases: 9, titles_accepted: 8, false_claims_accepted: 3, originals_missing: 6 },
    })
    const text = wrapper.text()
    expect(text).toContain("复核于 2025-02-01")
    expect(text).toContain("待人工复核")
    const [audit, replay] = wrapper.findAll("section > section")
    expect(audit!.text()).toContain("收录于 2025-01-10 至 2025-01-12")
    expect(replay!.text()).toContain("收录于 2025-01-02 至 2025-01-05")
    expect(text).toContain("不能推算全站漏项率")
    expect(text).toContain("回放候选漏项 2 件")
    expect(text).toContain("故意写错断言后仍通过 3 件")
    expect(text).toContain("6 件缺少原始答复")
    expect(text).toContain("无法评定解释是否准确")
    expect(wrapper.findAll("dd").map(node => node.text())).toEqual(["16.67%", "6.67%"])
    expect(text).not.toContain("原文支持")
  })

  it("only shows source support for a finalized review and clears it when switching reports", async () => {
    const human = { reviewed: 250, supported: 219 }
    const wrapper = render({ ...pending, status: "human_reviewed", human })
    expect(wrapper.text()).toContain("219 / 250")
    expect(wrapper.text()).toContain("87.60%")
    await wrapper.setProps({ report: { ...pending, human } })
    expect(wrapper.text()).toContain(pending.note)
    expect(wrapper.text()).not.toContain("219 / 250")
  })

  it("never substitutes a zero rate for an empty denominator", () => {
    const wrapper = render({
      ...pending, blind: { events: 80, important: 0, missed_before: 0, missed_after: 0 },
    })
    expect(wrapper.text()).toContain("没有重要事件")
    expect(wrapper.text()).not.toContain("收录于")
    expect(wrapper.text()).not.toContain("%")
  })

  it("preserves the explanation on an older snapshot without counts or a review date", () => {
    const wrapper = render({ status: "not_evaluated", label: "尚未评估", note: "样本待补。" })
    expect(wrapper.text()).toContain("尚未评估")
    expect(wrapper.text()).toContain("样本待补。")
    expect(wrapper.text()).not.toContain("复核于")
    expect(wrapper.find("dl").exists()).toBe(false)
  })
})
