import { flushPromises, mount } from "@vue/test-utils"
import { afterEach, describe, expect, it, vi } from "vitest"
import QualityPage from "../../src/pages/QualityPage.vue"

function qualityPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    schema_version: 1,
    state: "ready",
    generated_at: "2026-12-23T04:00:00Z",
    published_at: "2026-12-23T04:00:00Z",
    strategy_version: "score-v1",
    mapping_version: "map-v1",
    overview: {
      available: true,
      hours: 24,
      strategy_version: "score-v1",
      observed_at: "2026-12-23T04:00:00Z",
      transport_attempts: 12,
      transport_succeeded: 11,
      transport_failed: 1,
      validation_attempts: 11,
      final_paths: {},
    },
    explanation_quality: { status: "not_evaluated", label: "尚未评估", note: "未接入人工核对。" },
    score_backtest: {},
    mapping_validation: {},
    ...overrides,
  }
}

function mountPage() {
  return mount(QualityPage, {
    global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
  })
}

function entryText(wrapper: ReturnType<typeof mount>, label: string): string {
  const dt = wrapper.findAll("dt").find((node) => node.text() === label)
  expect(dt, `missing field ${label}`).toBeTruthy()
  return dt!.element.parentElement?.textContent ?? ""
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe("QualityPage public classifications and metric eligibility", () => {
  it("renders every public classification and its total without private path names", async () => {
    const payload = qualityPayload({
      overview: {
        ...(qualityPayload().overview as Record<string, unknown>),
        final_paths: {
          llm: 10, stage2: 4, fixed_safe_neutral: 6, insufficient_input: 2,
          local_reject: 3, market_flash: 1, fast_pass: 2, unknown_path: 5,
        },
      },
    })
    vi.stubGlobal("fetch", vi.fn(async () => ({
      ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload),
    })))
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="quality-overview-total"]').text()).toContain("33 条")
    const text = wrapper.text()
    for (const label of ["模型直接结果 10 条", "二阶段模型结果 4 条", "保守中性 6 条",
      "信息不足（0分） 2 条", "本地拒绝规则 3 条", "行情快讯规则 1 条",
      "本地快速规则 2 条", "未知路径 5 条"]) {
      expect(text).toContain(label)
    }
  })

  it("shows 待积累 for old snapshots with numeric but ineligible metrics and keeps zero qualified values", async () => {
    const payload = qualityPayload({
      score_backtest: {
        buckets: [
          {
            bucket: "9.0+", samples: 30,
            direction_win_rate: 98.0, direction_samples: 30,
            direction_unique_days: 24, direction_sample_sufficient: false,
            asset_t1_direction_win_rate: 87.5, asset_t1_direction_samples: 30,
            asset_t1_direction_unique_days: 30, asset_t1_direction_sample_sufficient: true,
            t1_avg_signal_return_pct: 12.5, t1_signal_return_samples: 30,
            t1_signal_return_unique_days: 29, t1_signal_return_sample_sufficient: false,
            t2_avg_excess_return_pct: 0.0, t2_excess_return_samples: 30,
            t2_excess_return_unique_days: 30, t2_excess_return_sample_sufficient: true,
            theme_follow_rate: 98.0, theme_follow_samples: 30,
            theme_follow_unique_days: 24, theme_follow_sample_sufficient: false,
          },
          {
            bucket: "8.0-8.9", samples: 30,
            direction_win_rate: 0.0, direction_samples: 30,
            direction_unique_days: 30, direction_sample_sufficient: true,
            theme_follow_rate: 0.0, theme_follow_samples: 30,
            theme_follow_unique_days: 30, theme_follow_sample_sufficient: true,
          },
        ],
        theme_win_rates: {
          储能: {
            count: 8, t1_win_rate: 88.0, t1_samples: 30, t1_unique_days: 29,
            t1_sample_sufficient: false, t1_avg_signal_return_pct: 0.0,
            t1_signal_return_samples: 30, t1_signal_return_unique_days: 30,
            t1_signal_return_sample_sufficient: true,
          },
        },
      },
    })
    vi.stubGlobal("fetch", vi.fn(async () => ({
      ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload),
    })))
    const wrapper = mountPage()
    await flushPromises()
    const text = wrapper.text()

    expect(text).toContain("待积累")
    expect(text).not.toContain("98.0")
    expect(text).not.toContain("88.0")
    expect(text).not.toContain("12.5")
    expect(entryText(wrapper, "direction_win_rate")).toContain("待积累")
    expect(entryText(wrapper, "t1_avg_signal_return_pct")).toContain("待积累")
    expect(entryText(wrapper, "72小时主题复现").split("待积累").length - 1).toBeGreaterThanOrEqual(1)
    expect(wrapper.findAll("dt").filter((node) => node.text() === "72小时主题复现")
      .map((node) => node.element.parentElement?.textContent))
      .toEqual(expect.arrayContaining([expect.stringContaining("待积累"), expect.stringContaining("0")]))
    expect(wrapper.findAll("dt").filter((node) => node.text() === "direction_win_rate")
      .map((node) => node.element.parentElement?.textContent))
      .toEqual(expect.arrayContaining([expect.stringContaining("待积累"), expect.stringContaining("0")]))
    expect(text).toContain("30")
    expect(text).toContain("24")
    expect(text).toContain("29")
  })

  it("binds proxy coverage and evidence coverage to their own fields", async () => {
    const payload = qualityPayload({
      score_backtest: {
        selection_policy: "stored_aggregation_threshold", min_score: 7.0,
        proxy_coverage: 23.4, mapping_coverage: 23.4,
      },
      mapping_validation: { evidence_coverage: 91.2, formal_mapping_coverage: 12.3 },
    })
    vi.stubGlobal("fetch", vi.fn(async () => ({
      ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload),
    })))
    const wrapper = mountPage()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain("行情代理覆盖率 23.4%")
    expect(text).toContain("证据完备率 91.2%")
    expect(text).not.toContain("行情代理覆盖率 91.2%")
    expect(text).not.toContain("证据完备率 23.4%")
  })
})


describe("QualityPage per-metric eligibility matrix", () => {
  const cases: Array<[string, number, number, boolean | undefined, string]> = [
    ["1/1", 1, 1, false, "待积累"],
    ["30/29", 30, 29, false, "待积累"],
    ["30/30", 30, 30, true, "75.5"],
    ["missing eligibility", 30, 30, undefined, "待积累"],
    ["qualified real zero", 30, 30, true, "0"],
  ]

  it.each(cases)("shows %s for direction, return and theme recurrence", async (
    _name, samples, days, flag, expected,
  ) => {
    const value = expected === "0" ? 0 : 75.5
    const row: Record<string, unknown> = {
      bucket: "9.0+", samples,
      direction_win_rate: value, direction_samples: samples,
      direction_unique_days: days,
      asset_t1_direction_win_rate: value, asset_t1_direction_samples: samples,
      asset_t1_direction_unique_days: days,
      t1_avg_signal_return_pct: value, t1_signal_return_samples: samples,
      t1_signal_return_unique_days: days,
      theme_follow_rate: value, theme_follow_samples: samples,
      theme_follow_unique_days: days,
    }
    if (flag !== undefined) {
      row.direction_sample_sufficient = flag
      row.asset_t1_direction_sample_sufficient = flag
      row.t1_signal_return_sample_sufficient = flag
      row.theme_follow_sample_sufficient = flag
    }
    const payload = qualityPayload({ score_backtest: { buckets: [row] } })
    vi.stubGlobal("fetch", vi.fn(async () => ({
      ok: true, status: 200, headers: new Headers(), text: async () => JSON.stringify(payload),
    })))
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-testid="quality-research"]').exists()).toBe(true)
    for (const label of ["direction_win_rate", "asset_t1_direction_win_rate",
      "t1_avg_signal_return_pct", "72小时主题复现"]) {
      expect(entryText(wrapper, label)).toContain(expected)
    }
    expect(wrapper.text()).toContain(String(samples))
    expect(wrapper.text()).toContain(String(days))
  })
})
