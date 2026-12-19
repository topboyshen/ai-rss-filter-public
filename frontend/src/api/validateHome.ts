/**
 * Runtime validator for the home v1 contract.
 *
 * It is intentionally dependency-free so production bundles stay small. The
 * JSON Schema in contracts/home.v1.schema.json is the written contract; unit
 * tests check that both agree on positive and negative fixtures.
 */
import type { HomeResponse, IngestionState } from "./types"

export type ValidationResult =
  | { ok: true; value: HomeResponse }
  | { ok: false; errors: string[] }

const STATES = new Set(["ready", "stale", "unavailable"])
const INGESTION_STATES = new Set<IngestionState | null>([
  "complete",
  "incomplete",
  "noop",
  "unknown",
  null,
])

const TIMESTAMP_RE =
  /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$/
const DATE_ONLY_RE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/
const UUID_RE = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/

type Obj = Record<string, unknown>

function isObject(value: unknown): value is Obj {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function hasExactKeys(value: Obj, required: string[], optional: string[] = []): boolean {
  const keys = Object.keys(value)
  const allowed = new Set([...required, ...optional])
  return required.every((k) => k in value) && keys.every((k) => allowed.has(k))
}

function isValidDateParts(y: number, m: number, d: number): boolean {
  if (m < 1 || m > 12 || d < 1 || d > 31) return false
  const dt = new Date(Date.UTC(y, m - 1, d))
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d
}

export function isValidTimestamp(value: unknown): value is string {
  if (typeof value !== "string") return false
  const match = TIMESTAMP_RE.exec(value)
  if (!match) return false
  const [, y, m, d, hh, mm, ss, zone] = match
  if (!isValidDateParts(Number(y), Number(m), Number(d))) return false
  if (Number(hh) > 23 || Number(mm) > 59 || Number(ss) > 59) return false
  if (zone !== "Z") {
    const offH = Number(zone.slice(1, 3))
    const offM = Number(zone.slice(4, 6))
    if (offH > 14 || offM > 59) return false
  }
  return Number.isFinite(Date.parse(value))
}

export function isValidDateOnly(value: unknown): value is string {
  if (typeof value !== "string") return false
  const match = DATE_ONLY_RE.exec(value)
  if (!match) return false
  return isValidDateParts(Number(match[1]), Number(match[2]), Number(match[3]))
}

const SENSITIVE_QUERY_WORDS = [
  "apikey", "accesskey", "token", "authorization", "password", "passwd",
  "secret", "signature", "credential", "session", "jwt", "bearer",
]

function isSensitiveQueryKey(key: string): boolean {
  let decoded = key
  for (let i = 0; i < 3; i += 1) {
    try {
      const next = decodeURIComponent(decoded)
      if (next === decoded) break
      decoded = next
    } catch {
      break
    }
  }
  if (decoded.includes("%")) return true
  const normalized = decoded.normalize("NFKC").toLowerCase().replace(/[^a-z0-9]/g, "")
  return normalized === "key" || normalized === "sig" || normalized === "auth" ||
    SENSITIVE_QUERY_WORDS.some((word) => normalized.includes(word))
}

function isPrivateHostname(hostname: string): boolean {
  const host = hostname.toLowerCase().replace(/\.$/, "")
  if (!host || host.includes("%")) return true
  if (
    host === "localhost" ||
    [".localhost", ".local", ".internal", ".lan", ".home", ".localdomain"].some((suffix) => host.endsWith(suffix))
  ) return true
  const bare = host.startsWith("[") && host.endsWith("]") ? host.slice(1, -1) : host
  if (/^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$/i.test(bare)) {
    const parts = bare.split(".").map((part) => (part.toLowerCase().startsWith("0x") ? parseInt(part, 16) : Number(part)))
    if (parts.length !== 4 || parts.some((part) => !Number.isInteger(part) || part < 0 || part > 255)) return true
    const [a, b, c] = parts as [number, number, number]
    if (a === 0 || a === 10 || a === 127 || a >= 224) return true
    if (a === 100 && b >= 64 && b <= 127) return true
    if (a === 169 && b === 254) return true
    if (a === 172 && b >= 16 && b <= 31) return true
    if (a === 192 && b === 168) return true
    if (a === 192 && b === 0 && c === 0) return true
    if (a === 198 && (b === 18 || b === 19)) return true
    return false
  }
  if (bare.includes(":")) {
    if (bare === "::" || bare === "::1") return true
    const lower = bare.toLowerCase()
    if (lower.startsWith("fc") || lower.startsWith("fd") || lower.startsWith("fe80") || lower.startsWith("ff")) return true
    return !/^[0-9a-f:]+$/i.test(lower)
  }
  return !host.includes(".")
}

export function isPublicUrl(value: unknown): value is string {
  if (typeof value !== "string" || value.length === 0 || /\s/.test(value)) return false
  if (!/^https?:\/\//i.test(value)) return false
  try {
    const parsed = new URL(value)
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false
    if (parsed.username !== "" || parsed.password !== "") return false
    if (isPrivateHostname(parsed.hostname)) return false
    for (const component of [parsed.search.slice(1), parsed.hash.slice(1)]) {
      if (!component) continue
      for (const parameter of component.replace(/;/g, "&").split("&")) {
        if (parameter && isSensitiveQueryKey(parameter.split("=")[0] ?? "")) return false
      }
    }
    return true
  } catch {
    return false
  }
}

const PRIVATE_SOURCE_RE = /(?:\b[a-z][a-z0-9+.-]*\s*:\s*[/\\]{2}|^\s*[/\\]{2}|^\s*[a-z][a-z0-9+.-]*:\S|\b(?:api[-_ ]?key|access[-_ ]?token|authorization|password|secret|token|key|bearer|cookie|session(?:id)?|jwt)\s*[=:]|(?:密钥|密码|令牌)\s*[=:：]|\bbearer\s+\S+)/i
const PRIVATE_SOURCE_HOST_RE = /^(?:localhost|rsshub|ai-filter-web|127\.0\.0\.1|::1)(?::\d+)?$/i

export function isPublicSourceName(value: unknown): value is string {
  if (typeof value !== "string" || value.trim().length === 0) return false
  let decoded = value
  for (let i = 0; i < 2; i += 1) {
    try {
      const next = decodeURIComponent(decoded)
      if (next === decoded) break
      decoded = next
    } catch {
      break
    }
  }
  const hasControl = Array.from(decoded).some((char) => {
    const code = char.charCodeAt(0)
    return code < 0x20 || code === 0x7f
  })
  return !hasControl && !PRIVATE_SOURCE_RE.test(decoded) && !PRIVATE_SOURCE_HOST_RE.test(decoded.trim())
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0
}

function isScore(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 10
}

function isNullableUuid(value: unknown): boolean {
  return value === null || (typeof value === "string" && UUID_RE.test(value))
}

function isNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0
}

function checkKeys(
  value: Obj,
  required: string[],
  optional: string[],
  path: string,
  errors: string[],
): void {
  if (!hasExactKeys(value, required, optional)) {
    errors.push(`${path}: unexpected or missing fields`)
  }
}

function validateArticleRef(value: unknown, path: string, errors: string[]): void {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return
  }
  checkKeys(value, ["title", "url", "source", "first_seen_at"], [], path, errors)
  if (!isNonEmptyString(value.title)) errors.push(`${path}.title: expected non-empty string`)
  if (!isPublicUrl(value.url)) errors.push(`${path}.url: expected public http(s) URL`)
  if (!isPublicSourceName(value.source)) errors.push(`${path}.source: expected public source name`)
  if (!isValidTimestamp(value.first_seen_at)) errors.push(`${path}.first_seen_at: invalid timestamp`)
}

function validateNewsData(value: unknown, path: string, errors: string[]): void {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return
  }
  checkKeys(value, ["fresh_count", "fallback_count", "items"], [], path, errors)
  if (!isNonNegativeInteger(value.fresh_count)) errors.push(`${path}.fresh_count: expected integer >= 0`)
  if (!isNonNegativeInteger(value.fallback_count)) errors.push(`${path}.fallback_count: expected integer >= 0`)
  if (!Array.isArray(value.items)) {
    errors.push(`${path}.items: expected array`)
    return
  }
  if (value.items.length > 15) errors.push(`${path}.items: at most 15 items`)
  value.items.forEach((item, index) => {
    const itemPath = `${path}.items[${index}]`
    if (!isObject(item)) {
      errors.push(`${itemPath}: expected object`)
      return
    }
    checkKeys(
      item,
      ["event_id", "title", "url", "source", "first_seen_at", "importance_score", "direction", "section"],
      ["event_version", "reason", "uncertainty"],
      itemPath,
      errors,
    )
    if (!isNullableUuid(item.event_id)) errors.push(`${itemPath}.event_id: expected UUID or null`)
    if ("event_version" in item && item.event_version !== null && !isNonNegativeInteger(item.event_version)) {
      errors.push(`${itemPath}.event_version: expected non-negative integer or null`)
    }
    if (!isNonEmptyString(item.title)) errors.push(`${itemPath}.title: expected non-empty string`)
    if (!isPublicUrl(item.url)) errors.push(`${itemPath}.url: expected public http(s) URL`)
    if (!isPublicSourceName(item.source)) errors.push(`${itemPath}.source: expected public source name`)
    if (!isValidTimestamp(item.first_seen_at)) errors.push(`${itemPath}.first_seen_at: invalid timestamp`)
    if (!isScore(item.importance_score)) errors.push(`${itemPath}.importance_score: expected 0..10`)
    if (!isNonEmptyString(item.direction)) errors.push(`${itemPath}.direction: expected non-empty string`)
    if (!isNonEmptyString(item.section)) errors.push(`${itemPath}.section: expected non-empty string`)
    if ("reason" in item && item.reason !== null && typeof item.reason !== "string") {
      errors.push(`${itemPath}.reason: expected string or null`)
    }
    if ("uncertainty" in item && item.uncertainty !== null && typeof item.uncertainty !== "string") {
      errors.push(`${itemPath}.uncertainty: expected string or null`)
    }
  })
}

function validateBriefingData(value: unknown, path: string, errors: string[]): void {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return
  }
  checkKeys(value, ["period_hours", "themes"], ["market_background"], path, errors)
  if (typeof value.period_hours !== "number" || !Number.isFinite(value.period_hours) || value.period_hours <= 0 || value.period_hours > 720) {
    errors.push(`${path}.period_hours: expected number in (0, 720]`)
  }
  if (!Array.isArray(value.themes)) {
    errors.push(`${path}.themes: expected array`)
  } else {
    value.themes.forEach((theme, index) => {
      const themePath = `${path}.themes[${index}]`
      if (!isObject(theme)) {
        errors.push(`${themePath}: expected object`)
        return
      }
      checkKeys(theme, ["theme_display_name", "importance", "direction", "source_confirmation", "articles"], [], themePath, errors)
      if (!isNonEmptyString(theme.theme_display_name)) errors.push(`${themePath}.theme_display_name: expected non-empty string`)
      if (!isScore(theme.importance)) errors.push(`${themePath}.importance: expected 0..10`)
      if (!isNonEmptyString(theme.direction)) errors.push(`${themePath}.direction: expected non-empty string`)
      if (typeof theme.source_confirmation !== "string") errors.push(`${themePath}.source_confirmation: expected string`)
      if (!Array.isArray(theme.articles) || theme.articles.length === 0) {
        errors.push(`${themePath}.articles: expected non-empty array`)
      } else {
        theme.articles.forEach((article, aIndex) =>
          validateArticleRef(article, `${themePath}.articles[${aIndex}]`, errors),
        )
      }
    })
  }
  if ("market_background" in value) {
    if (!Array.isArray(value.market_background)) {
      errors.push(`${path}.market_background: expected array`)
    } else {
      value.market_background.forEach((item, index) => {
        const itemPath = `${path}.market_background[${index}]`
        if (!isObject(item)) {
          errors.push(`${itemPath}: expected object`)
          return
        }
        checkKeys(item, ["label"], ["value", "change_pct", "direction", "note"], itemPath, errors)
        if (!isNonEmptyString(item.label)) errors.push(`${itemPath}.label: expected non-empty string`)
        if ("value" in item && item.value !== null && typeof item.value !== "string") errors.push(`${itemPath}.value: expected string or null`)
        if ("change_pct" in item && item.change_pct !== null && (typeof item.change_pct !== "number" || !Number.isFinite(item.change_pct))) errors.push(`${itemPath}.change_pct: expected number or null`)
        if ("direction" in item && ![null, "up", "down", "flat"].includes(item.direction as string | null)) errors.push(`${itemPath}.direction: expected up/down/flat/null`)
        if ("note" in item && item.note !== null && typeof item.note !== "string") errors.push(`${itemPath}.note: expected string or null`)
      })
    }
  }
}

function validateEventChangeItem(value: unknown, path: string, errors: string[]): void {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return
  }
  checkKeys(
    value,
    ["event_id", "title", "block", "correction_kind", "change", "priority", "latest_at", "companies", "sources"],
    ["block_label", "background_note"],
    path,
    errors,
  )
  if (!isNullableUuid(value.event_id)) errors.push(`${path}.event_id: expected UUID or null`)
  if (!isNonEmptyString(value.title)) errors.push(`${path}.title: expected non-empty string`)
  if (!isNonEmptyString(value.block)) errors.push(`${path}.block: expected non-empty string`)
  if ("block_label" in value && !isNonEmptyString(value.block_label)) errors.push(`${path}.block_label: expected non-empty string`)
  if (typeof value.correction_kind !== "string") errors.push(`${path}.correction_kind: expected string`)
  if (!isNonEmptyString(value.change)) errors.push(`${path}.change: expected non-empty string`)
  if ("background_note" in value && typeof value.background_note !== "string") errors.push(`${path}.background_note: expected string`)
  if (!isScore(value.priority)) errors.push(`${path}.priority: expected 0..10`)
  if (!isValidTimestamp(value.latest_at)) errors.push(`${path}.latest_at: invalid timestamp`)
  if (!Array.isArray(value.companies) || !value.companies.every(isNonEmptyString)) {
    errors.push(`${path}.companies: expected array of non-empty strings`)
  }
  if (!Array.isArray(value.sources) || value.sources.length === 0) {
    errors.push(`${path}.sources: expected non-empty array`)
  } else {
    value.sources.forEach((source, index) => {
      const sourcePath = `${path}.sources[${index}]`
      if (!isObject(source)) {
        errors.push(`${sourcePath}: expected object`)
        return
      }
      checkKeys(source, ["url", "publisher"], ["observed_at"], sourcePath, errors)
      if (!isPublicUrl(source.url)) errors.push(`${sourcePath}.url: expected public http(s) URL`)
      if (!isPublicSourceName(source.publisher)) errors.push(`${sourcePath}.publisher: expected public source name`)
      if ("observed_at" in source && !isValidTimestamp(source.observed_at)) errors.push(`${sourcePath}.observed_at: invalid timestamp`)
    })
  }
}

function validateEventChangesData(value: unknown, path: string, errors: string[]): void {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return
  }
  checkKeys(value, ["report_date", "week", "cutoff", "data_state", "highlights", "corrections"], ["data_state_label", "stale"], path, errors)
  if (!isValidDateOnly(value.report_date)) errors.push(`${path}.report_date: expected YYYY-MM-DD`)
  if (!isValidDateOnly(value.week)) errors.push(`${path}.week: expected YYYY-MM-DD`)
  if (!isValidTimestamp(value.cutoff)) errors.push(`${path}.cutoff: invalid timestamp`)
  if (!isNonEmptyString(value.data_state)) errors.push(`${path}.data_state: expected non-empty string`)
  if ("data_state_label" in value && typeof value.data_state_label !== "string") errors.push(`${path}.data_state_label: expected string`)
  if ("stale" in value && typeof value.stale !== "boolean") errors.push(`${path}.stale: expected boolean`)
  if (!Array.isArray(value.highlights)) {
    errors.push(`${path}.highlights: expected array`)
  } else {
    if (value.highlights.length > 3) errors.push(`${path}.highlights: at most 3 items`)
    value.highlights.forEach((item, index) => validateEventChangeItem(item, `${path}.highlights[${index}]`, errors))
  }
  if (!Array.isArray(value.corrections)) {
    errors.push(`${path}.corrections: expected array`)
  } else {
    if (value.corrections.length > 2) errors.push(`${path}.corrections: at most 2 items`)
    value.corrections.forEach((item, index) => validateEventChangeItem(item, `${path}.corrections[${index}]`, errors))
  }
}

const MODULE_DATA_VALIDATORS: Record<string, (value: unknown, path: string, errors: string[]) => void> = {
  news: validateNewsData,
  briefing: validateBriefingData,
  event_changes: validateEventChangesData,
}

function validateModule(
  key: string,
  value: unknown,
  path: string,
  errors: string[],
): { usable: boolean; generatedAt: string | null } {
  if (!isObject(value)) {
    errors.push(`${path}: expected object`)
    return { usable: false, generatedAt: null }
  }
  checkKeys(value, ["state", "generated_at", "ingestion_state", "data"], [], path, errors)
  const state = value.state
  if (typeof state !== "string" || !STATES.has(state)) {
    errors.push(`${path}.state: expected ready/stale/unavailable`)
  }
  if (!INGESTION_STATES.has(value.ingestion_state as IngestionState | null)) {
    errors.push(`${path}.ingestion_state: expected complete/incomplete/noop/unknown/null`)
  }
  const generatedAt = value.generated_at
  if (generatedAt !== null && !isValidTimestamp(generatedAt)) {
    errors.push(`${path}.generated_at: invalid timestamp`)
  }
  if (state === "unavailable") {
    if (value.data !== null) errors.push(`${path}.data: must be null when state is unavailable`)
    return { usable: false, generatedAt: null }
  }
  if (!isValidTimestamp(generatedAt)) {
    errors.push(`${path}.generated_at: required for ready/stale modules`)
  }
  if (value.data === null || value.data === undefined) {
    errors.push(`${path}.data: required for ready/stale modules`)
    return { usable: false, generatedAt: null }
  }
  MODULE_DATA_VALIDATORS[key](value.data, `${path}.data`, errors)
  return { usable: true, generatedAt: typeof generatedAt === "string" && isValidTimestamp(generatedAt) ? generatedAt : null }
}

export function validateHomeResponse(raw: unknown): ValidationResult {
  const errors: string[] = []
  if (!isObject(raw)) return { ok: false, errors: ["root: expected object"] }
  checkKeys(raw, ["schema_version", "as_of", "modules"], [], "root", errors)
  if (raw.schema_version !== 1) errors.push("schema_version: expected 1")
  const asOf = raw.as_of
  if (asOf !== null && !isValidTimestamp(asOf)) errors.push("as_of: expected timestamp or null")
  if (!isObject(raw.modules)) {
    errors.push("modules: expected object")
    return { ok: false, errors }
  }
  checkKeys(raw.modules, ["news", "briefing", "event_changes"], [], "modules", errors)

  const usableGenerated: string[] = []
  for (const key of ["news", "briefing", "event_changes"]) {
    const result = validateModule(key, raw.modules[key], `modules.${key}`, errors)
    if (result.usable && result.generatedAt !== null) usableGenerated.push(result.generatedAt)
  }

  if (usableGenerated.length === 0) {
    if (asOf !== null) errors.push("as_of: must be null when every module is unavailable")
  } else {
    if (asOf === null || typeof asOf !== "string" || !isValidTimestamp(asOf)) {
      errors.push("as_of: required when any module is usable")
    } else {
      const maxEpoch = Math.max(...usableGenerated.map((value) => Date.parse(value)))
      if (Date.parse(asOf) !== maxEpoch) {
        errors.push("as_of: must equal the latest generated_at among usable modules")
      }
    }
  }

  if (errors.length > 0) return { ok: false, errors }
  return { ok: true, value: raw as unknown as HomeResponse }
}
