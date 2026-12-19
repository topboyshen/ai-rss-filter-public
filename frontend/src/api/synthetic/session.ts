/** State for the synthetic (mock) data source. Excluded from API builds. */

export type ScenarioId =
  | "ready"
  | "update"
  | "stale"
  | "missing"
  | "partial"
  | "noop"
  | "empty"
  | "unavailable"
  | "ratelimited"
  | "corrupt"
  | "offline"
  | "sections"
  | "fallback"

export interface ScenarioOption {
  id: ScenarioId
  label: string
}

export const SCENARIO_OPTIONS: readonly ScenarioOption[] = [
  { id: "ready", label: "正常阅读" },
  { id: "update", label: "有新版本" },
  { id: "stale", label: "跨日过期" },
  { id: "missing", label: "简报缺失" },
  { id: "partial", label: "采集不完整" },
  { id: "noop", label: "无采集任务" },
  { id: "empty", label: "本版暂无内容" },
  { id: "unavailable", label: "全部不可用 503" },
  { id: "ratelimited", label: "限流 429" },
  { id: "corrupt", label: "数据损坏" },
  { id: "offline", label: "断网" },
  { id: "sections", label: "四组新闻分组" },
  { id: "fallback", label: "仅回看分组" },
]

export function isScenarioId(value: unknown): value is ScenarioId {
  return typeof value === "string" && SCENARIO_OPTIONS.some((option) => option.id === value)
}

export function readScenarioFromLocation(search: string): ScenarioId {
  const params = new URLSearchParams(search)
  const value = params.get("scenario")
  return isScenarioId(value) ? value : "ready"
}

let currentScenario: ScenarioId = "ready"
let sessionHomeFetches = 0

export function initScenario(scenario: ScenarioId): void {
  currentScenario = scenario
  sessionHomeFetches = 0
}

export function getScenario(): ScenarioId {
  return currentScenario
}

export function setScenario(scenario: ScenarioId): void {
  currentScenario = scenario
}

export function beginHomeFetch(): number {
  sessionHomeFetches += 1
  return sessionHomeFetches
}

export function homeFetchCount(): number {
  return sessionHomeFetches
}
