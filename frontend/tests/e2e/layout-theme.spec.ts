import { expect, test, type Page } from "@playwright/test"
import { U_BEIWANG, openReadyToday, selectScenario } from "./helpers"

async function expectNoHorizontalOverflow(page: Page): Promise<void> {
  const result = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }))
  expect(result.scrollWidth, `overflow: scrollWidth=${result.scrollWidth} innerWidth=${result.innerWidth}`).toBeLessThanOrEqual(result.innerWidth + 1)
}

test("主题：默认浅色，深色可切换且刷新后记住", async ({ page }) => {
  await openReadyToday(page)
  const html = page.locator("html")
  await expect(html).not.toHaveClass(/dark/)
  const toggle = page.getByTestId("theme-toggle")
  await expect(toggle).toContainText("深色")
  await toggle.click()
  await expect(html).toHaveClass(/dark/)
  await expect(toggle).toContainText("浅色")
  await expect(toggle).toHaveAttribute("aria-pressed", "true")
  await page.reload()
  await expect(page.getByTestId("edition-stamp")).toBeVisible()
  await expect(html).toHaveClass(/dark/)
  await expect(page.getByTestId("theme-toggle")).toContainText("浅色")
  await page.getByTestId("theme-toggle").click()
  await expect(html).not.toHaveClass(/dark/)
})

test("快讯：清空筛选恢复默认顺序，排序不改变入选集合，分享 URL 不保留私有参数", async ({ page }) => {
  await page.goto("/news")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")
  await page.locator("#filter-source").selectOption({ label: "河湾观察" })
  await page.locator("#filter-score").selectOption("8.5")
  await expect(page.getByTestId("news-empty")).toBeVisible()
  await page.getByTestId("empty-clear").click()
  await expect(page).toHaveURL(/\/news$/)
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 6 条")
  await expect(page.getByTestId("news-row-0")).toContainText("澄川材料披露储能新线试产进度")

  await page.locator("#filter-sort").selectOption("time")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条　·　匹配 6 条")
  await expect(page.getByTestId("news-row-0")).toContainText("澄川材料披露储能新线试产进度")
  await expect(page.getByTestId("news-row-2")).toContainText("示例市否认储能示范项目已暂停招标")
  await expect(page.getByTestId("filter-range")).toContainText("按收录时间")

  await page.goto("/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8&url=https://private.example.invalid/rss?token=secret")
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 1 条")
  await expect(page.locator("#filter-source")).toHaveValue("河湾观察")
  await expect(page.locator("#filter-score")).toHaveValue("8")
  await expect.poll(() => page.url()).not.toContain("private")
  await expect.poll(() => page.url()).not.toContain("url=")

  await page.goto("/news?score=8&score=7.5&sort=time&sort=time&source=")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")
  await expect.poll(() => page.url()).not.toContain("score=")
  await expect.poll(() => page.url()).not.toContain("sort=")
  await expect.poll(() => page.url()).not.toContain("source=")

  await page.goto("/news/?x=A&x=B&score=8")
  await expect(page.getByTestId("filter-counts")).toContainText("匹配 2 条")
  await expect.poll(() => page.url()).toBe("http://127.0.0.1:4173/news?score=8")
})

test("站内导航保留研究入口，合成构建显示清晰空态", async ({ page }) => {
  await page.goto("/")
  await expect(page.getByTestId("edition-stamp")).toBeVisible()
  await expect(page.getByTestId("nav-research")).toHaveAttribute("href", "/research")
  await expect(page.getByTestId("nav-quality")).toHaveAttribute("href", "/quality")
  await page.goto("/research")
  await expect(page.getByTestId("research-unconfigured")).toContainText("研究入口尚未配置")
})

test("未知地址显示 404 并返回首页", async ({ page }) => {
  await page.goto("/no-such-page")
  await expect(page.getByTestId("not-found")).toContainText("链接可能有误")
  await page.getByRole("link", { name: /返回今日/ }).click()
  await expect(page).toHaveURL(/\/$/)
  await expect(page.getByTestId("edition-stamp")).toBeVisible()
})

test("键盘：跳转到正文链接可见，焦点有可见轮廓", async ({ page, isMobile }) => {
  test.skip(isMobile, "keyboard focus check runs on desktop projects")
  await openReadyToday(page)
  await page.evaluate(() => window.scrollTo(0, 0))
  await page.keyboard.press("Tab")
  const skip = page.locator("a.skip-link")
  await expect(skip).toBeFocused()
  const box = await skip.boundingBox()
  expect(box?.y ?? -1).toBeGreaterThanOrEqual(0)
  const outline = await skip.evaluate((element) => {
    const style = getComputedStyle(element)
    return { style: style.outlineStyle, width: parseFloat(style.outlineWidth) }
  })
  expect(outline.style).not.toBe("none")
  expect(outline.width).toBeGreaterThanOrEqual(2)
  await page.keyboard.press("Enter")
  await expect(page).toHaveURL(/#main/)
})

test("桌面宽度扫描 320–1440px：无横向溢出", async ({ page }) => {
  test.skip(test.info().project.name !== "desktop-chromium", "width sweep runs once on desktop chromium")
  const pages = [
    "/",
    "/news?source=%E6%B2%B3%E6%B9%BE%E8%A7%82%E5%AF%9F&score=8",
    `/events?id=${U_BEIWANG}&tab=overview`,
    "/events",
  ]
  for (const width of [320, 390, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 900 })
    for (const path of pages) {
      await page.goto(path)
      await expect(page.locator("h1")).toBeVisible()
      await page.waitForLoadState("networkidle")
      await expectNoHorizontalOverflow(page)
    }
  }
})

test("当前设备视口下主要页面无横向溢出", async ({ page }) => {
  for (const path of ["/", "/news", `/events?id=${U_BEIWANG}&tab=overview`, "/events"]) {
    await page.goto(path)
    await expect(page.locator("h1")).toBeVisible()
    await page.waitForLoadState("networkidle")
    await expectNoHorizontalOverflow(page)
  }
})

test("1024px 双栏，1023px 单栏；事件页 35:65 分栏", async ({ page }) => {
  test.skip(test.info().project.name !== "desktop-chromium", "breakpoint check on desktop chromium")
  await page.setViewportSize({ width: 1024, height: 900 })
  await openReadyToday(page)
  const lead = await page.locator(".home-lead").boundingBox()
  const side = await page.locator(".home-side").boundingBox()
  expect(side!.x).toBeGreaterThan(lead!.x + 200)
  expect(Math.abs(side!.y - lead!.y)).toBeLessThan(5)

  await page.setViewportSize({ width: 1023, height: 900 })
  await page.waitForTimeout(100)
  const lead2 = await page.locator(".home-lead").boundingBox()
  const side2 = await page.locator(".home-side").boundingBox()
  expect(Math.abs(side2!.x - lead2!.x)).toBeLessThan(2)
  expect(side2!.y).toBeGreaterThan(lead2!.y + 50)

  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.goto(`/events?id=${U_BEIWANG}&tab=overview`)
  await expect(page.getByTestId("event-detail")).toContainText("北湾港")
  const choices = await page.locator(".choices").boundingBox()
  const detail = await page.locator(".detail-pane").boundingBox()
  expect(detail!.x).toBeGreaterThan(choices!.x)
  const ratio = choices!.width / (choices!.width + detail!.width)
  expect(ratio).toBeGreaterThan(0.3)
  expect(ratio).toBeLessThan(0.4)
  await page.setViewportSize({ width: 1023, height: 1000 })
  await page.waitForTimeout(100)
  await expect(page.getByTestId("event-list")).toBeHidden()
  await expect(page.getByTestId("event-detail")).toBeVisible()
})

test("手机触控目标至少 44px", async ({ page, isMobile }) => {
  test.skip(!isMobile, "mobile touch targets")
  await page.goto("/")
  await expect(page.getByTestId("edition-stamp")).toBeVisible()
  const targets = [
    page.getByTestId("theme-toggle"),
    page.getByRole("link", { name: "今日", exact: true }),
    page.getByRole("link", { name: "快讯", exact: true }),
    page.getByRole("link", { name: "事件", exact: true }),
    page.getByTestId("lead-original"),
  ]
  for (const target of targets) {
    const box = await target.boundingBox()
    expect(box?.height ?? 0, "touch target height").toBeGreaterThanOrEqual(43.5)
  }
  await page.goto("/news")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")
  for (const selector of ["#filter-source", "#filter-score", "#filter-sort"]) {
    const box = await page.locator(selector).boundingBox()
    expect(box?.height ?? 0, selector).toBeGreaterThanOrEqual(43.5)
  }
  const clear = await page.getByTestId("clear-filters").boundingBox()
  expect(clear?.height ?? 0).toBeGreaterThanOrEqual(43.5)
  const original = await page.getByTestId("news-original-0").boundingBox()
  expect(original?.height ?? 0).toBeGreaterThanOrEqual(43.5)
  await page.goto(`/events?id=${U_BEIWANG}&tab=overview`)
  await expect(page.getByTestId("event-detail")).toContainText("北湾港")
  for (const target of [page.locator("#event-back"), page.getByTestId("tab-link-overview"), page.getByTestId("tab-link-reaction")]) {
    const box = await target.boundingBox()
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(43.5)
  }
})

test("320px 窄屏：标题与长来源名不顶破页面", async ({ page }) => {
  test.skip(!test.info().project.name.includes("chromium"), "narrow width check on chromium")
  await page.setViewportSize({ width: 320, height: 720 })
  await openReadyToday(page)
  await expectNoHorizontalOverflow(page)
  await page.goto("/news?source=%E7%A4%BA%E4%BE%8B%E5%B8%82%E4%BA%A7%E4%B8%9A%E9%80%9A%E8%AE%AF")
  await expect(page.getByTestId("filter-counts")).toContainText("本版入选 6 条")
  await expectNoHorizontalOverflow(page)
  await page.goto(`/events?id=${U_BEIWANG}&tab=overview`)
  await expect(page.getByTestId("event-detail")).toContainText("北湾港")
  await expectNoHorizontalOverflow(page)
})

test("减少动效偏好下不强制动画", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" })
  await openReadyToday(page)
  const duration = await page.getByTestId("theme-toggle").evaluate((element) => getComputedStyle(element).transitionDuration)
  expect(["0s", "1e-05s", "0.00001s"]).toContain(duration)
})

test("场景切换后回到正常并清空留存提示", async ({ page }) => {
  await openReadyToday(page)
  await selectScenario(page, "offline")
  await expect(page.getByTestId("retained-notice")).toBeVisible()
  await selectScenario(page, "ready")
  await expect(page.getByTestId("retained-notice")).toHaveCount(0)
  await expect(page.locator("#lead-link")).toHaveText("澄川材料披露储能新线试产进度，量产时间仍待确认")
})

test("手机首页可在快讯、简报和事件变化之间直接跳转，标题不被遮挡", async ({ page, isMobile }) => {
  test.skip(!isMobile, "single column reading shortcuts")
  await openReadyToday(page)
  const jumps = page.getByRole("navigation", { name: "本页速览" })
  for (const [name, heading] of [["简报", "briefing-heading"], ["事件变化", "changes-heading"], ["快讯", "more-heading"]] as const) {
    await jumps.getByRole("button", { name }).click()
    const title = page.locator(`#${heading}`)
    await expect(title).toBeFocused()
    await expect(title).toBeInViewport()
    const bar = await jumps.boundingBox()
    expect((await title.boundingBox())!.y).toBeGreaterThanOrEqual(bar!.y + bar!.height)
  }
})
