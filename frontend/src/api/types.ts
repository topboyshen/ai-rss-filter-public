/**
 * Type definitions for the read-only home contract (GET /api/v1/home).
 * These types mirror contracts/home.v1.schema.json.
 */

export type IsoDateTime = string
export type ModuleState = "ready" | "stale" | "unavailable"
export type IngestionState = "complete" | "incomplete" | "noop" | "unknown"
export type EventTab = "overview" | "reaction" | "similar"

export interface NewsItem {
  event_id: string | null
  /** Canonical persisted event version paired with event_id, when resolved. */
  event_version?: number | null
  title: string
  url: string
  source: string
  first_seen_at: IsoDateTime
  importance_score: number
  direction: string
  section: string
  /** Optional public explanation; rendered collapsed by default. */
  reason?: string | null
  /** Optional public uncertainty note; rendered collapsed by default. */
  uncertainty?: string | null
}

export interface NewsData {
  fresh_count: number
  fallback_count: number
  items: NewsItem[]
}

export interface BriefingArticle {
  title: string
  url: string
  source: string
  first_seen_at: IsoDateTime
}

export interface BriefingTheme {
  theme_display_name: string
  importance: number
  direction: string
  source_confirmation: string
  articles: BriefingArticle[]
}

export type MarketDirection = "up" | "down" | "flat" | null

export interface MarketBackgroundItem {
  label: string
  value?: string | null
  change_pct?: number | null
  direction?: MarketDirection
  note?: string | null
}

export interface BriefingData {
  period_hours: number
  themes: BriefingTheme[]
  market_background?: MarketBackgroundItem[]
}

export interface EventSource {
  url: string
  publisher: string
  /** Ingest time of this evidence source, separate from the group latest_at. */
  observed_at?: IsoDateTime
}

export interface EventChangeItem {
  event_id: string | null
  title: string
  block: string
  /** Backend-provided public change classification label. */
  block_label?: string
  correction_kind: string
  change: string
  background_note?: string
  priority: number
  latest_at: IsoDateTime
  companies: string[]
  sources: EventSource[]
}

export interface EventChangesData {
  report_date: string
  week: string
  cutoff: IsoDateTime
  data_state: string
  data_state_label?: string
  stale?: boolean
  highlights: EventChangeItem[]
  corrections: EventChangeItem[]
}

export interface HomeModule<T> {
  state: ModuleState
  generated_at: IsoDateTime | null
  ingestion_state: IngestionState | null
  data: T | null
}

export interface HomeModules {
  news: HomeModule<NewsData>
  briefing: HomeModule<BriefingData>
  event_changes: HomeModule<EventChangesData>
}

export interface HomeResponse {
  schema_version: 1
  as_of: IsoDateTime | null
  modules: HomeModules
}

export type ModuleKey = keyof HomeModules
export const MODULE_KEYS: readonly ModuleKey[] = ["news", "briefing", "event_changes"]

export function isUsableModule<T>(module: HomeModule<T>): boolean {
  return module.state !== "unavailable" && module.data !== null
}

export function allModulesUnavailable(response: HomeResponse): boolean {
  return MODULE_KEYS.every((key) => response.modules[key].state === "unavailable")
}
