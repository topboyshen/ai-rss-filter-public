import type { NewsItem } from "@/api/types"

export const SCORE_OPTIONS = ["7.5", "8", "8.5"] as const
export type ScoreOption = (typeof SCORE_OPTIONS)[number]
export type NewsSort = "" | "time"

export interface NewsFilter {
  source: string
  score: string
  sort: NewsSort
}

export const EMPTY_NEWS_FILTER: NewsFilter = { source: "", score: "", sort: "" }

export function sourcesOf(items: NewsItem[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const item of items) {
    if (!seen.has(item.source)) {
      seen.add(item.source)
      result.push(item.source)
    }
  }
  return result
}

/**
 * Read only whitelisted query keys. Unknown keys (for example a private feed
 * URL) are never carried into filter state.
 */
export function parseNewsQuery(query: Record<string, unknown>): NewsFilter {
  const sourceRaw = typeof query.source === "string" ? query.source : ""
  const scoreRaw = typeof query.score === "string" ? query.score : ""
  const sortRaw = typeof query.sort === "string" ? query.sort : ""
  const source = sourceRaw.length <= 120 && !sourceRaw.includes("://") ? sourceRaw : ""
  const score = (SCORE_OPTIONS as readonly string[]).includes(scoreRaw) ? scoreRaw : ""
  const sort: NewsSort = sortRaw === "time" ? "time" : ""
  return { source, score, sort }
}

/** A source that is not present in the loaded edition falls back to "all". */
export function normalizeNewsFilter(filter: NewsFilter, items: NewsItem[]): NewsFilter {
  const sources = sourcesOf(items)
  return {
    source: sources.includes(filter.source) ? filter.source : "",
    score: (SCORE_OPTIONS as readonly string[]).includes(filter.score) ? filter.score : "",
    sort: filter.sort === "time" ? "time" : "",
  }
}

export function filterNews(items: NewsItem[], filter: NewsFilter): NewsItem[] {
  const minScore = filter.score ? Number(filter.score) : null
  const matched = items
    .map((item, index) => ({ item, index }))
    .filter(({ item }) => {
      if (filter.source && item.source !== filter.source) return false
      if (minScore !== null && item.importance_score < minScore) return false
      return true
    })
  if (filter.sort === "time") {
    matched.sort((a, b) => {
      const diff = Date.parse(b.item.first_seen_at) - Date.parse(a.item.first_seen_at)
      return diff !== 0 ? diff : a.index - b.index
    })
  }
  return matched.map(({ item }) => item)
}

export const NEWS_QUERY_KEYS = ["source", "score", "sort"] as const

/** Clean keys, single values and value shapes before data is available. */
export function sanitizeNewsQuery(query: Record<string, unknown>): NewsFilter {
  const sourceRaw = query.source
  const scoreRaw = query.score
  const sortRaw = query.sort
  const source =
    typeof sourceRaw === "string" && sourceRaw.length <= 120 && !sourceRaw.includes("://")
      ? sourceRaw
      : ""
  const score =
    typeof scoreRaw === "string" && (SCORE_OPTIONS as readonly string[]).includes(scoreRaw)
      ? scoreRaw
      : ""
  const sort: NewsSort = sortRaw === "time" ? "time" : ""
  return { source, score, sort }
}

/**
 * True when the raw route query has unknown keys, repeated/array values,
 * empty values or invalid shapes that must be removed from the address bar.
 */
export function needsNewsQueryRewrite(query: Record<string, unknown>): boolean {
  for (const key of Object.keys(query)) {
    if (!(NEWS_QUERY_KEYS as readonly string[]).includes(key)) return true
    const value = query[key]
    if (typeof value !== "string" || value.length === 0) return true
    if (key === "source" && (value.length > 120 || value.includes("://"))) return true
    if (key === "score" && !(SCORE_OPTIONS as readonly string[]).includes(value)) return true
    if (key === "sort" && value !== "time") return true
  }
  return false
}

export function filterToQuery(filter: NewsFilter): Record<string, string> {
  const query: Record<string, string> = {}
  if (filter.source) query.source = filter.source
  if (filter.score) query.score = filter.score
  if (filter.sort === "time") query.sort = "time"
  return query
}

export function isDefaultFilter(filter: NewsFilter): boolean {
  return !filter.source && !filter.score && !filter.sort
}

export function describeFilterRange(filter: NewsFilter): string {
  const parts = [
    filter.source ? `来源：${filter.source}` : "全部来源",
    filter.score ? `最低 ${filter.score} 分` : "不限最低分",
    filter.sort === "time" ? "按收录时间" : "默认顺序",
  ]
  return parts.join(" · ")
}
