import { expect, type Page } from "@playwright/test"

export const U_CHENGCHUAN = "11111111-1111-4111-8111-111111111111"
export const U_CLARIFICATION = "22222222-2222-4222-8222-222222222222"
export const U_BEIWANG = "33333333-3333-4333-8333-333333333333"
export const U_JIYUAN = "44444444-4444-4444-8444-444444444444"

export const CHENGCHUAN = "澄川材料披露储能新线试产进度，量产时间仍待确认"
export const BEIWANG = "北湾港新增两条内河航线，首批班次下周开行"
export const JIYUAN = "霁原装备完成首批样机测试，客户验收尚未结束"
export const SONGYE = "松野电气完成配电改造项目首批设备交付"

export async function openReadyToday(page: Page): Promise<void> {
  await page.goto("/")
  await expect(page.getByTestId("edition-stamp")).toContainText("采集完整")
}

export async function selectScenario(page: Page, value: string): Promise<void> {
  await page.getByTestId("scenario-select").selectOption(value)
}
