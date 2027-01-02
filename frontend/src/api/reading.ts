/** Same-origin read-only clients for the public reading APIs. */
import type { EventTab } from "@/lib/events"

export class ReadingApiError extends Error {
  readonly status: number
  readonly code: string
  readonly retryAfterSeconds: number | null
  constructor(status: number, code: string, retryAfterSeconds: number | null = null) {
    super(code)
    this.name = "ReadingApiError"
    this.status = status
    this.code = code
    this.retryAfterSeconds = retryAfterSeconds
  }
}

function parseRetryAfter(value: string | null): number | null {
  if (!value) return null
  const trimmed = value.trim()
  if (/^\d+$/.test(trimmed)) return Math.max(0, Number(trimmed))
  const date = Date.parse(trimmed)
  if (Number.isNaN(date)) return null
  return Math.max(0, Math.round((date - Date.now()) / 1000))
}

function abortError(): Error {
  const error = new Error("aborted")
  error.name = "AbortError"
  return error
}

async function getJson(path: string, params: Record<string, string | number | undefined | null>, signal?: AbortSignal): Promise<unknown> {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue
    search.set(key, String(value))
  }
  const url = search.toString() ? `${path}?${search.toString()}` : path
  let response: Response
  try {
    response = await fetch(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal,
    })
  } catch (error) {
    if (signal?.aborted || (error instanceof Error && error.name === "AbortError")) throw abortError()
    throw new ReadingApiError(0, "network")
  }
  let payload: unknown
  try {
    const text = await response.text()
    payload = text ? JSON.parse(text) : null
  } catch {
    payload = null
  }
  if (!response.ok) {
    const code =
      payload && typeof payload === "object" && typeof (payload as Record<string, unknown>).error === "string"
        ? String((payload as Record<string, unknown>).error)
        : `http_${response.status}`
    throw new ReadingApiError(response.status, code, parseRetryAfter(response.headers.get("Retry-After")))
  }
  if (!payload || typeof payload !== "object") throw new ReadingApiError(502, "invalid_response")
  return payload
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

export interface RadarStockChip {
  name: string
  exchange: string
  ticker: string
  relation_type: string
  relation_label: string
  direction: string
  confidence: number | null
  relevance: number | null
}

export interface RadarEventSummary {
  event_id: string
  title: string
  event_type: string
  direction: string
  priority: number
  priority_label: string
  occurred_at: string | null
  occurred_at_label: string
  radar_at?: string
  has_stocks: boolean
  stocks: RadarStockChip[]
  source_count: number
}

export interface RadarPagination {
  limit: number
  cursor?: string
  next_cursor: string | null
  has_more: boolean
}

export interface DisclosureReview {
  checked: number
  partial: boolean
  truncated: boolean
  items: { id: string; title: string; day: string }[]
}

export interface RadarListResponse {
  disclosure_review?: DisclosureReview
  schema_version: 1
  scope: "all" | "mapped"
  events: RadarEventSummary[]
  pagination: RadarPagination
  filters: { has_stocks: boolean; min_priority?: number }
  read_at: string | null
}

export interface RadarSourceItem {
  publisher: string
  url: string
  claim_text: string
  excerpt: string
  stance: string
  stance_label: string
  observed_at: string | null
  observed_at_label: string
  announcement_at_label: string
  observation_count: number
  has_stance_conflict: boolean
}

export type RadarRelationEvidence = RadarSourceItem

export interface RadarStockRelation {
  relation_type: string
  relation_label: string
  direction: string
  expected_gap: number | null
  confidence: number | null
  relevance: number | null
  name_evidence: boolean
  evidence: RadarRelationEvidence[]
}

export interface RadarStockDetail {
  name: string
  exchange: string
  ticker: string
  industry: string
  best_relevance: number | null
  best_confidence: number | null
  has_direction_conflict: boolean
  relations: RadarStockRelation[]
}

export interface RadarOutcome {
  horizon: string
  security: { name: string; exchange: string; ticker: string }
  relation_type: string
  mapping_direction: string
  gross_return: number | null
  benchmark_return: number | null
  excess_return: number | null
  mfe: number | null
  mae: number | null
  direction_hit: boolean | null
  data_quality: number | null
  data_status: string
  tradability_status: string
  suspension_status: string
  limit_status: string
  sample_size: number
  independent_trading_days: number
  direction_hit_rate: number | null
  confidence_interval_low: number | null
  confidence_interval_high: number | null
  sample_sufficient: boolean
}

export interface RadarSimilarItem {
  event_id: string
  title: string
  event_type: string
  direction: string
  priority: number
  occurred_at: string | null
  occurred_at_label: string
  similarity: number | null
  method: string
  common_securities: string[]
}

export interface RadarDetail {
  event: RadarEventSummary
  canonical_event_id: string
  requested_event_id: string
  canonicalized: boolean
  summary: string
  sources: RadarSourceItem[]
  sources_truncated: boolean
  stocks: RadarStockDetail[]
  outcomes: RadarOutcome[]
  outcomes_truncated: boolean
  outcome_contract_state: string
  outcome_contract_note: string
  similar: { items: RadarSimilarItem[]; truncated: boolean; disclaimer: string }
}

export interface RadarDetailResponse {
  schema_version: 1
  scope: "all" | "mapped"
  events: RadarEventSummary[]
  pagination: RadarPagination
  filters: { has_stocks: boolean }
  tab: EventTab
  selected_event_id: string | null
  read_at: string | null
  detail: RadarDetail | null
}

function parseRadarEvent(value: unknown): RadarEventSummary | null {
  if (!isRecord(value) || typeof value.event_id !== "string" || typeof value.title !== "string") return null
  return value as unknown as RadarEventSummary
}

function parseRadarDetail(value: unknown): RadarDetail | null {
  if (!isRecord(value) || !isRecord(value.event) || typeof value.event.event_id !== "string") return null
  if (!Array.isArray(value.sources) || !Array.isArray(value.stocks) || !Array.isArray(value.outcomes)) return null
  if (!isRecord(value.similar) || !Array.isArray(value.similar.items)) return null
  return value as unknown as RadarDetail
}

export async function fetchRadarList(options: {
  scope: "all" | "mapped"
  hasStocks?: boolean
  cursor?: string
  limit?: number
  signal?: AbortSignal
}): Promise<RadarListResponse> {
  const payload = await getJson(
    "/api/v1/radar",
    options.scope === "mapped"
      ? { scope: "mapped", limit: options.limit ?? 30, has_stocks: "1" }
      : {
          scope: "all",
          has_stocks: options.hasStocks ? "1" : "0",
          cursor: options.cursor,
          limit: options.limit ?? 30,
        },
    options.signal,
  )
  if (!isRecord(payload) || payload.schema_version !== 1 || !Array.isArray(payload.events) || !isRecord(payload.pagination)) {
    throw new ReadingApiError(502, "invalid_response")
  }
  const events = payload.events.map(parseRadarEvent).filter((item): item is RadarEventSummary => item !== null)
  if (events.length !== payload.events.length) throw new ReadingApiError(502, "invalid_response")
  return payload as unknown as RadarListResponse
}

export async function fetchRadarDetail(options: {
  eventId: string
  tab: EventTab
  signal?: AbortSignal
}): Promise<RadarDetailResponse> {
  const payload = await getJson("/api/v1/radar", { event_id: options.eventId, tab: options.tab }, options.signal)
  if (!isRecord(payload) || payload.schema_version !== 1 || !Array.isArray(payload.events) || !isRecord(payload.pagination)) {
    throw new ReadingApiError(502, "invalid_response")
  }
  const detail = parseRadarDetail(payload.detail)
  if (payload.detail !== null && detail === null) throw new ReadingApiError(502, "invalid_response")
  return { ...(payload as unknown as RadarDetailResponse), detail }
}

export interface ReportSource {
  publisher: string
  url: string
  claim_text: string
  stance: string
  correction_kind: string
  same_link_previous: string
  published_label: string
  observed_label: string
}

export interface ReportCell {
  claim_text: string
  time_label: string
}

export interface ReportEntry {
  block: string
  correction_kind: string
  event_id: string
  title: string
  event_type: string
  priority: number
  priority_label: string
  change: string
  previous: ReportCell | null
  earliest: ReportCell | null
  sources: ReportSource[]
  sources_more: number
  report_count: number
  merged_group_count: number
  uncertainties: string[]
  next_check: string
  latest_at: string | null
  companies: string[]
  rule_association_count: number
  unique_change_count?: number
}

export interface ReportBlock {
  key: string
  label: string
  total: number
  hidden_low_priority: number
  hidden_overflow: number
  empty_label: string
  pagination: { page: number; page_count: number; eligible_total: number; start_index: number; end_index: number }
  entries: ReportEntry[]
}

export interface ReportFreshness {
  latest_label: string
  age_label: string
  stale: boolean
}

export interface DailyReport {
  schema_version: 1
  report_type: "daily"
  date: string
  prev_date: string | null
  next_date: string | null
  min_date: string | null
  max_date: string | null
  is_today: boolean
  cutoff: string | null
  cutoff_label: string
  generated_at: string | null
  generated_at_label: string
  data_state: string
  data_state_label: string
  freshness: ReportFreshness
  partial: boolean
  is_historical: boolean
  historical_note: string
  coverage_label: string
  notes: string[]
  evidence_count: number
  event_group_count: number
  duplicate_groups_folded: number
  repeat_event_count: number
  display_min_priority: number | null
  pagination_block: string | null
  pagination_notice: string
  blocks: ReportBlock[]
}

export interface WeeklyReport extends Omit<DailyReport, "report_type" | "date" | "prev_date" | "next_date" | "min_date" | "max_date" | "is_today"> {
  report_type: "weekly"
  week: string
  start_date: string
  end_date: string
  prev_week: string | null
  next_week: string | null
  min_week: string | null
  max_week: string | null
  is_current_week: boolean
  coverage_complete: boolean
  coverage_days: Array<{ date: string; has_evidence: boolean; partial: boolean; evidence_count: number | null }>
  missing_dates: string[]
  highlights: ReportEntry[]
  highlights_label: string
}

function parseReport(payload: unknown, type: "daily" | "weekly"): DailyReport | WeeklyReport {
  if (!isRecord(payload) || payload.schema_version !== 1 || payload.report_type !== type || !Array.isArray(payload.blocks) || !isRecord(payload.freshness)) {
    throw new ReadingApiError(502, "invalid_response")
  }
  return payload as unknown as DailyReport | WeeklyReport
}

export async function fetchDailyReport(options: {
  date?: string
  block?: string
  page?: number
  signal?: AbortSignal
}): Promise<DailyReport> {
  const payload = await getJson("/api/v1/reports/daily", { date: options.date, block: options.block, page: options.page }, options.signal)
  return parseReport(payload, "daily") as DailyReport
}

export async function fetchWeeklyReport(options: {
  week?: string
  block?: string
  page?: number
  signal?: AbortSignal
}): Promise<WeeklyReport> {
  const payload = await getJson("/api/v1/reports/weekly", { week: options.week, block: options.block, page: options.page }, options.signal)
  return parseReport(payload, "weekly") as WeeklyReport
}

export interface QualityOverview {
  available: boolean
  hours: number
  strategy_version: string
  observed_at: string | null
  transport_attempts: number | null
  transport_succeeded: number | null
  transport_failed: number | null
  validation_attempts: number | null
  final_paths: Record<string, number>
}

export interface ExplanationQuality {
  status: string
  label: string
  note: string
  reviewed_on?: string
  human?: { reviewed: number; supported: number }
  blind?: { start?: string; end?: string; events: number; important: number; missed_before: number; missed_after: number }
  audit?: { start?: string; end?: string; cases: number; titles_accepted: number; false_claims_accepted: number; originals_missing: number }
}

export interface QualityResponse {
  schema_version: 1
  state: "ready" | "stale"
  generated_at: string
  published_at: string
  strategy_version: string
  mapping_version: string
  overview: QualityOverview
  explanation_quality: ExplanationQuality
  score_backtest: Record<string, unknown>
  mapping_validation: Record<string, unknown>
}

export async function fetchQuality(signal?: AbortSignal): Promise<QualityResponse> {
  const payload = await getJson("/api/v1/quality", {}, signal)
  if (!isRecord(payload) || payload.schema_version !== 1 || (payload.state !== "ready" && payload.state !== "stale")) {
    throw new ReadingApiError(502, "invalid_response")
  }
  if (!isRecord(payload.overview) || !isRecord(payload.explanation_quality) || !isRecord(payload.score_backtest) || !isRecord(payload.mapping_validation)) {
    throw new ReadingApiError(502, "invalid_response")
  }
  return payload as unknown as QualityResponse
}
