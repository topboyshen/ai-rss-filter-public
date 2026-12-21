import { expect, test } from "@playwright/test"
import { CHENGCHUAN, SONGYE, openReadyToday, selectScenario } from "./helpers"

test("跨日过期：保留原标题日期，不改标为今天", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "stale")
  await expect(page.getByTestId("notice-stale")).toContainText("已跨日，当前保留 12 月 18 日的上一版内容")
  await expect(page.getByTestId("notice-stale")).toContainText("事件与报告仍按原日期展示")
  const stamp = page.getByTestId("edition-stamp")
  await expect(stamp).toContainText("12 月 18 日 周五")
  await expect(stamp).toContainText("旧版快照")
  await expect(stamp).not.toContainText("采集完整")
  await expect(page.getByTestId("event-changes")).toContainText("12 月 18 日")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
})

test("简报缺失：其他模块继续阅读", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "missing")
  await expect(page.getByTestId("briefing-unavailable")).toHaveText("本版简报暂不可用，等待下次更新。")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
  await expect(page.getByTestId("event-changes")).toContainText("事件变化")
  await expect(page.getByTestId("event-changes")).toContainText("首次出现")
})

test("采集不完整与无采集任务：状态标签不写成完整", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "partial")
  await expect(page.getByTestId("notice-ingestion-incomplete")).toContainText("上轮抓取或评分未全部完成")
  await expect(page.getByTestId("edition-stamp")).toContainText("部分采集")
  await expect(page.getByTestId("edition-stamp")).not.toContainText("采集完整")

  await selectScenario(page, "noop")
  await expect(page.getByTestId("notice-ingestion-noop")).toContainText("本时段没有新的采集任务")
  await expect(page.getByTestId("edition-stamp")).toContainText("未采集")
})

test("空版面：明确空态，不显示虚构条目", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "empty")
  await expect(page.getByTestId("news-empty")).toContainText("本版暂无符合条件的新闻")
  await expect(page.getByTestId("briefing-empty")).toContainText("本版暂无符合条件的简报内容")
  await expect(page.getByTestId("changes-empty")).toContainText("暂无达到首页展示门槛的事件变化")
  await expect(page.getByTestId("notice-stale")).toHaveCount(0)
  await expect(page.locator("#lead-link")).toHaveCount(0)
})

test("服务端新闻分组：四组同版、仅回看与时间排序后仍可识别回看", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "sections")
  await expect(page.getByTestId("section-group-fresh_strong")).toContainText("近 12 小时 · 强信号")
  await expect(page.getByTestId("section-group-fresh_observe")).toContainText("近 12 小时 · 重点观察")
  await expect(page.getByTestId("section-group-fallback_strong")).toContainText("12–48 小时回看 · 强信号")
  await expect(page.getByTestId("section-group-fallback_observe")).toContainText("12–48 小时回看 · 重点观察")
  await page.getByTestId("more-link").click()
  await page.locator("#filter-sort").selectOption("time")
  const fallbackRow = page.locator('[data-testid^="news-row-"]', { hasText: "回看样例：储能示范项目公布阶段性验收结果" })
  await expect(fallbackRow.getByTestId("news-section")).toContainText("12–48 小时回看 · 强信号")
  await page.goto("/")
  await selectScenario(page, "fallback")
  await expect(page.getByTestId("lead-section")).toContainText("12–48 小时回看 · 强信号")
  await expect(page.getByTestId("section-group-fallback_observe")).toBeVisible()
})

test("快讯首载失败仍清理重复、空值和未知参数", async ({ page }) => {
  await page.goto("/news?scenario=unavailable&source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&source=other&score=&url=https://private.example.invalid/rss?token=secret")
  await expect(page.getByTestId("initial-state")).toContainText("本版内容暂时不可用")
  await expect.poll(() => page.url()).not.toContain("private")
  await expect.poll(() => page.url()).not.toContain("url=")
  await expect.poll(() => page.url()).not.toContain("source=")
  await expect.poll(() => page.url()).not.toContain("score=")
  await expect.poll(() => page.url()).toContain("/news")
})

test("快讯尾斜杠路径在首载失败时仍清理重复、空值和未知参数", async ({ page }) => {
  await page.goto("/news/?scenario=unavailable&x=A&x=B&score=8")
  await expect(page.getByTestId("initial-state")).toContainText("本版内容暂时不可用")
  await expect.poll(() => page.url()).toBe("http://127.0.0.1:4173/news?score=8")
  await expect.poll(() => page.url()).not.toContain("x=")
})

test("全部不可用 503：全页降级并可重试恢复", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "unavailable")
  await expect(page.getByTestId("initial-state")).toContainText("本版内容暂时不可用")
  await expect(page.getByTestId("initial-state")).toContainText("数据服务暂时不可用")
  await expect(page.getByTestId("initial-state")).toContainText("自动重试")
  await expect(page.getByTestId("initial-retry")).toBeVisible()
  await expect(page.getByTestId("edition-stamp")).toHaveCount(0)

  await selectScenario(page, "ready")
  await expect(page.getByTestId("edition-stamp")).toContainText("采集完整")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
})

test("限流 429：保留当前版本并标注本地留存内容", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "ratelimited")
  await expect(page.getByTestId("retained-notice")).toContainText("请求过于频繁")
  await expect(page.getByTestId("retained-notice")).toContainText("当前显示本地留存内容")
  await expect(page.getByTestId("retained-notice")).toContainText("自动重试")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
  await page.getByTestId("retry-now").click()
  await expect(page.getByTestId("retained-notice")).toBeVisible()
  await expect(page.getByTestId("retained-notice")).toContainText("本地留存内容")
})

test("数据损坏：拒绝新响应并保留已核实内容", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "corrupt")
  await expect(page.getByTestId("retained-notice")).toContainText("未通过校验")
  await expect(page.getByTestId("retained-notice")).toContainText("本地留存内容")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
})

test("断网：保留当前版本并提示本地留存", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "offline")
  await expect(page.getByTestId("retained-notice")).toContainText("无法连接数据服务")
  await expect(page.getByTestId("retained-notice")).toContainText("本地留存内容（上次可核实 12 月 18 日 15:29）")
  await expect(page.locator("#lead-link")).toHaveText(CHENGCHUAN)
})

test("有新版本：阅读位置不动，确认后才替换", async ({ page }) => {
  await openReadyToday(page)
  const lead = page.locator("#lead-link")
  await expect(lead).toHaveText(CHENGCHUAN)
  const before = await lead.boundingBox()

  await selectScenario(page, "update")
  const notice = page.getByTestId("update-notice")
  await expect(notice).toBeVisible()
  await expect(notice).toContainText("有 1 条新快讯，阅读位置已保留")
  await expect(lead).toHaveText(CHENGCHUAN)
  const during = await lead.boundingBox()
  expect(Math.round(during?.y ?? -1)).toBe(Math.round(before?.y ?? -2))
  await expect(page.getByTestId("edition-stamp")).toContainText("15:29")

  await page.getByTestId("apply-update").click()
  await expect(notice).toBeHidden()
  await expect(lead).toHaveText(SONGYE)
  await expect(page.getByTestId("edition-stamp")).toContainText("北京时间 15:36")
  await expect(page.getByTestId("more-link")).toContainText("本版快讯 7 条")
})

test("直接打开带场景参数的地址可复现过期状态", async ({ page }) => {
  await page.goto("/?scenario=stale")
  await expect(page.getByTestId("notice-stale")).toContainText("已跨日")
  await expect(page.getByTestId("edition-stamp")).toContainText("旧版快照")
})

test("快讯页在缺失、过期、空版面上的表现", async ({ page }) => {
  await openReadyToday(page)
  await page.goto("/news")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")
  await selectScenario(page, "stale")
  await expect(page.getByTestId("notice-stale")).toContainText("12 月 18 日")
  await expect(page.getByTestId("news-row-0")).toContainText("12 月 18 日")
  await expect(page.getByTestId("news-row-0")).toContainText("15:12")
  await selectScenario(page, "empty")
  await expect(page.getByTestId("news-empty")).toContainText("本版暂无符合条件的快讯")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 0 条")
  await selectScenario(page, "unavailable")
  await expect(page.getByTestId("initial-state")).toContainText("本版内容暂时不可用")
})
