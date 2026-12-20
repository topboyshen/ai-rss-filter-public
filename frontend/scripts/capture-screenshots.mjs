import { chromium } from "@playwright/test"
import { mkdirSync } from "node:fs"
import { resolve } from "node:path"

const baseURL = process.env.BASE_URL ?? "http://127.0.0.1:4173"
const outDir = resolve(import.meta.dirname, "..", "evidence", "screenshots")
mkdirSync(outDir, { recursive: true })

const U_CHENGCHUAN = "11111111-1111-4111-8111-111111111111"
const U_BEIWANG = "33333333-3333-4333-8333-333333333333"

const browser = await chromium.launch()
const desktop = await browser.newContext({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 1 })
const mobile = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 1, isMobile: true, hasTouch: true })

async function waitReady(page) {
  await page.getByTestId("edition-stamp").waitFor({ state: "visible" })
  await page.waitForTimeout(250)
}

const page = await desktop.newPage()
await page.goto(`${baseURL}/`)
await waitReady(page)
await page.screenshot({ path: `${outDir}/01-today-desktop.png`, fullPage: true })

await page.goto(`${baseURL}/events?id=${U_CHENGCHUAN}&tab=overview`)
await page.getByTestId("tab-overview").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/02-event-desktop.png`, fullPage: true })

await page.goto(`${baseURL}/events?id=${U_BEIWANG}&tab=reaction`)
await page.getByTestId("tab-reaction").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/03-event-reaction-desktop.png`, fullPage: true })

await page.goto(`${baseURL}/news`)
await page.getByTestId("filter-counts").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/04-news-desktop.png`, fullPage: true })

await page.goto(`${baseURL}/`)
await waitReady(page)
await page.getByTestId("theme-toggle").click()
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/05-today-dark-desktop.png`, fullPage: true })
await page.getByTestId("theme-toggle").click()

await page.getByTestId("scenario-select").selectOption("stale")
await page.getByTestId("notice-stale").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/06-stale-desktop.png`, fullPage: true })

await page.getByTestId("scenario-select").selectOption("ready")
await waitReady(page)
await page.getByTestId("scenario-select").selectOption("update")
await page.getByTestId("update-notice").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/07-update-banner-desktop.png`, fullPage: false })

await page.getByTestId("scenario-select").selectOption("unavailable")
await page.getByTestId("initial-state").waitFor({ state: "visible" })
await page.waitForTimeout(200)
await page.screenshot({ path: `${outDir}/08-unavailable-503-desktop.png`, fullPage: true })

const mp = await mobile.newPage()
await mp.goto(`${baseURL}/`)
await waitReady(mp)
await mp.screenshot({ path: `${outDir}/09-today-mobile.png`, fullPage: true })

await mp.goto(`${baseURL}/news`)
await mp.getByTestId("filter-counts").waitFor({ state: "visible" })
await mp.waitForTimeout(200)
await mp.screenshot({ path: `${outDir}/10-news-mobile.png`, fullPage: true })

await mp.goto(`${baseURL}/events`)
await mp.getByTestId("event-list").waitFor({ state: "visible" })
await mp.waitForTimeout(200)
await mp.screenshot({ path: `${outDir}/11-events-list-mobile.png`, fullPage: true })

await mp.locator(`#choice-${U_CHENGCHUAN}`).click()
await mp.getByTestId("tab-overview").waitFor({ state: "visible" })
await mp.waitForTimeout(200)
await mp.screenshot({ path: `${outDir}/12-event-mobile.png`, fullPage: true })

await browser.close()
console.log("screenshots saved to", outDir)
