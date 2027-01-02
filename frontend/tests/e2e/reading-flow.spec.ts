import { expect, test } from "@playwright/test"
import {
  BEIWANG,
  CHENGCHUAN,
  JIYUAN,
  U_BEIWANG,
  U_CHENGCHUAN,
  U_JIYUAN,
  openReadyToday,
} from "./helpers"

test("桌面走查：今日 → 事件详情 → 原文 → 标签 → 返回今日原位", async ({ page, isMobile }) => {
  test.skip(isMobile, "desktop two-column walkthrough")
  await openReadyToday(page)
  await expect(page.getByTestId("edition-stamp")).toContainText("12 月 18 日 周五")
  await expect(page.getByTestId("edition-stamp")).toContainText("北京时间 15:29")
  const lead = page.locator("#lead-link")
  await expect(lead).toHaveText(CHENGCHUAN)

  const reason = page.getByTestId("lead-reason")
  await expect(reason).toBeVisible()
  expect(await reason.evaluate((element) => (element as HTMLDetailsElement).open)).toBe(false)
  await reason.locator("summary").click()
  expect(await reason.evaluate((element) => (element as HTMLDetailsElement).open)).toBe(true)
  await expect(reason).toContainText("评分理由")
  await expect(reason).toContainText("不确定性")

  await lead.click()
  await expect(page).toHaveURL(new RegExp(`/events\\?id=${U_CHENGCHUAN}&tab=overview`))
  await expect(page.getByTestId("event-detail")).toContainText("已知进展")
  await expect(page.getByTestId("event-detail")).toContainText("证据时间线")
  await expect(page.getByTestId("event-detail")).toContainText("早前进展")
  await expect(page.getByTestId("event-detail")).toContainText("原文提及")

  await page.getByTestId("detail-original").click()
  const dialog = page.getByTestId("source-dialog")
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText("合成原文 · 阅读样例")
  await expect(dialog).toContainText(CHENGCHUAN)
  await dialog.getByTestId("source-dialog-close").click()
  await expect(dialog).toBeHidden()

  await page.getByTestId("tab-link-reaction").click()
  await expect(page).toHaveURL(/tab=reaction/)
  await expect(page.getByTestId("tab-reaction")).toContainText("观察窗口尚未结束")
  await expect(page.getByTestId("quote-block")).toContainText("暂无行情")

  await page.getByTestId("tab-link-similar").click()
  await expect(page).toHaveURL(/tab=similar/)
  await expect(page.getByTestId("tab-similar")).toContainText("历史对照")
  await expect(page.getByTestId("tab-similar")).toContainText("不预测本次结果")

  await expect(page.locator("#event-back")).toContainText("返回今日")
  await page.locator("#event-back").click()
  await expect(page).toHaveURL(/\/$/)
  await expect(lead).toBeFocused()
  await expect(reason).toHaveJSProperty("open", true)
})

test("快讯筛选：无结果 → 降到 8 分 → 进入事件 → 切换标签 → 返回保留筛选与焦点", async ({ page }) => {
  await openReadyToday(page)
  await page.getByTestId("more-link").click()
  await expect(page).toHaveURL(/\/news$/)
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")

  await page.locator("#filter-source").selectOption({ label: "河湾观察" })
  await expect(page).toHaveURL(/source=/)
  await page.locator("#filter-score").selectOption("8.5")
  await expect(page).toHaveURL(/score=8.5/)
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 0 条")
  await expect(page.getByTestId("news-empty")).toContainText("本版没有符合这些条件的快讯")

  await page.locator("#filter-score").selectOption("8")
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 1 条")
  await expect(page.getByTestId("filter-range")).toContainText("来源：河湾观察 · 最低 8 分 · 默认顺序")
  await expect(page.getByTestId("news-row-0")).toContainText(BEIWANG)

  const link = page.locator(`#news-link-${U_BEIWANG}`)
  await expect(link).toBeVisible()
  const reason = page.getByTestId("news-reason-0")
  await reason.locator("summary").click()
  await expect(reason).toHaveJSProperty("open", true)
  await link.click()
  await expect(page).toHaveURL(new RegExp(`/events\\?id=${U_BEIWANG}&tab=overview`))
  await expect(page.getByTestId("event-detail")).toContainText(BEIWANG)

  await page.getByTestId("tab-link-reaction").click()
  await expect(page.getByTestId("tab-reaction")).toContainText("样本期内收盘平均变动")
  await expect(page.getByTestId("quote-block")).toContainText("▲ 涨 +1.24%")
  await page.getByTestId("tab-link-overview").click()
  await expect(page.getByTestId("tab-overview")).toBeVisible()

  await expect(page.locator("#event-back")).toContainText("返回快讯")
  await page.locator("#event-back").click()
  await expect(page).toHaveURL(/\/news\?/)
  await expect(page).toHaveURL(/source=/)
  await expect(page.locator("#filter-source")).toHaveValue("河湾观察")
  await expect(page.locator("#filter-score")).toHaveValue("8")
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 1 条")
  await expect(link).toBeFocused()
  await expect(reason).toHaveJSProperty("open", true)
})

test("浏览器前进后退保留筛选与事件位置", async ({ page }) => {
  await openReadyToday(page)
  await page.goto("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 1 条")
  await page.locator(`#news-link-${U_BEIWANG}`).click()
  await expect(page.getByTestId("event-detail")).toContainText(BEIWANG)
  await page.getByTestId("tab-link-reaction").click()
  await expect(page).toHaveURL(/tab=reaction/)

  await page.goBack()
  await expect(page).toHaveURL(/\/news\?/)
  await expect(page.locator("#filter-source")).toHaveValue("河湾观察")
  await expect(page.locator("#filter-score")).toHaveValue("8")
  await page.goForward()
  await expect(page).toHaveURL(new RegExp(`id=${U_BEIWANG}`))
  await expect(page).toHaveURL(/tab=reaction/)
  await expect(page.getByTestId("tab-reaction")).toBeVisible()
})

test("快速切换 A→B：迟到的 A 响应不覆盖 B", async ({ page, isMobile }) => {
  test.skip(isMobile, "race uses the desktop two-column list")
  await page.goto(`/events?id=${U_JIYUAN}&tab=overview`)
  await expect(page.getByTestId("event-detail")).toContainText(JIYUAN)
  await page.getByTestId(`event-choice-${U_CHENGCHUAN}`).click()
  await page.getByTestId(`event-choice-${U_BEIWANG}`).click()
  await expect(page.getByTestId("event-detail")).toContainText(BEIWANG)
  await page.waitForTimeout(700)
  await expect(page.getByTestId("event-detail")).toContainText(BEIWANG)
  await expect(page.getByTestId("event-detail")).not.toContainText(CHENGCHUAN)
  await expect(page).toHaveURL(new RegExp(`id=${U_BEIWANG}`))
})

test("切换标签不堆积历史：从快讯进入后点过三个标签，一次返回即回快讯", async ({ page, isMobile }) => {
  test.skip(isMobile, "desktop history check")
  await page.goto("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8")
  await page.locator(`#news-link-${U_BEIWANG}`).click()
  await expect(page.getByTestId("event-detail")).toContainText(BEIWANG)
  await page.getByTestId("tab-link-reaction").click()
  await page.getByTestId("tab-link-similar").click()
  await page.getByTestId("tab-link-overview").click()
  await page.goBack()
  await expect(page).toHaveURL(/\/news\?/)
  await expect(page.locator("#filter-source")).toHaveValue("河湾观察")
})

test("未知事件与未知参数安全降级", async ({ page, isMobile }) => {
  test.skip(isMobile, "desktop event URL checks")
  await page.goto(`/events?id=${U_CHENGCHUAN}&tab=reaction&unexpected=1`)
  await expect(page.getByTestId("tab-reaction")).toBeVisible()
  await expect(page).toHaveURL(/tab=reaction/)
  await expect(page).not.toHaveURL(/unexpected/)

  await page.goto("/events?id=00000000-0000-4000-8000-000000000000&tab=overview")
  await expect(page.getByTestId("detail-not-found")).toBeVisible()
  await expect(page.getByTestId("detail-not-found")).toContainText("未找到该事件")
  await page.getByTestId("detail-not-found").getByRole("link", { name: /返回事件列表/ }).click()
  await expect(page).toHaveURL(/\/events\?id=/)
})

test("手机：先开筛选 → 独立详情 → 返回保留筛选、滚动位置与焦点，再系统后退不回详情", async ({ page, isMobile }) => {
  test.skip(!isMobile, "mobile single-column flow")
  await page.goto("/")
  await page.getByRole("link", { name: "事件", exact: true }).click()
  await expect(page).toHaveURL(/\/events$/)
  await expect(page.getByTestId("event-list")).toBeVisible()
  await expect(page.getByTestId("event-detail")).toBeHidden()
  await page.getByTestId("stocks-toggle").click()
  await expect(page).toHaveURL(/stocks=1/)
  await expect(page.locator("[data-testid^='event-choice-']")).toHaveCount(4)

  const target = page.locator(`#choice-${U_JIYUAN}`)
  await target.scrollIntoViewIfNeeded()
  await page.evaluate(() => window.scrollBy(0, 80))
  const scrollBefore = await page.evaluate(() => Math.round(window.scrollY))
  expect(scrollBefore).toBeGreaterThan(0)

  await target.click()
  await expect(page).toHaveURL(new RegExp(`id=${U_JIYUAN}`))
  await expect(page.getByTestId("event-detail")).toBeVisible()
  await expect(page.getByTestId("event-list")).toBeHidden()
  await expect(page.getByTestId("event-detail")).toContainText("已知进展")

  await page.getByTestId("tab-link-similar").click()
  await expect(page.getByTestId("tab-similar")).toContainText("暂无可比事件")

  await page.locator("#event-back").click()
  await expect(page).toHaveURL(/\/events\?stocks=1$/)
  await expect(page.getByTestId("event-list")).toBeVisible()
  await expect(target).toBeFocused()
  await expect
    .poll(async () => Math.abs(
      (await page.evaluate(() => Math.round(window.scrollY))) - scrollBefore,
    ))
    .toBeLessThanOrEqual(2)

  await page.goBack()
  await expect(page).toHaveURL(/\/$/)
  await expect(page.getByTestId("event-detail")).toHaveCount(0)
})

test("手机：直接打开详情返回使用替换，系统后退不再进入详情", async ({ page, isMobile }) => {
  test.skip(!isMobile, "mobile direct detail check")
  await page.goto(`/events?id=${U_JIYUAN}&tab=overview`)
  await expect(page.getByTestId("event-detail")).toBeVisible()
  await page.locator("#event-back").click()
  await expect(page).toHaveURL(/\/events$/)
  await expect(page.getByTestId("event-list")).toBeVisible()
  await page.goBack().catch(() => null)
  expect(page.url()).not.toContain("id=")
  await expect(page.getByTestId("event-detail")).toHaveCount(0)
})
