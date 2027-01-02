import type { CollectionProgress } from "@/api/collectionProgress"
import type { EventChangeItem, HomeResponse, MarketBackgroundItem, ModuleKey, NewsItem } from "@/api/types"
import { MODULE_KEYS, isUsableModule } from "@/api/types"
import type { HomeFeedError, HomeSnapshot } from "@/composables/homeFeed"
import {
  formatMonthDay,
  formatPercent,
  formatReportDate,
  formatShortDateTime,
  formatTimeHm,
  shanghaiDateKey,
} from "./format"

export interface StatusNotice {
  id: string
  tone: "info" | "warn"
  text: string
}

const MODULE_LABELS: Record<ModuleKey, string> = {
  news: "快讯",
  briefing: "简报",
  event_changes: "事件变化",
}

export function moduleStates(response: HomeResponse): Record<ModuleKey, string> {
  return {
    news: response.modules.news.state,
    briefing: response.modules.briefing.state,
    event_changes: response.modules.event_changes.state,
  }
}

export function hasStaleModule(response: HomeResponse): boolean {
  return MODULE_KEYS.some((key) => response.modules[key].state === "stale")
}

export function statusLabel(response: HomeResponse, progress?: CollectionProgress | null): string {
  const modules = MODULE_KEYS.map((key) => response.modules[key])
  if (modules.some((module) => module.state === "stale")) return "旧版快照"
  if (modules.some((module) => module.state === "unavailable")) return "部分不可用"
  const ingestion = modules.map((module) => module.ingestion_state).filter((value) => value !== null)
  if (ingestion.includes("incomplete")) {
    if (progress?.queue && !progress.failed && !progress.notQueued) {
      return progress.queue.active || progress.queue.staged ? "仍有待评" : "待评队列已清空"
    }
    return "部分采集"
  }
  if (ingestion.includes("unknown")) return "采集状态未知"
  if (ingestion.length > 0 && ingestion.every((value) => value === "noop")) return "未采集"
  if (ingestion.length > 0 && ingestion.every((value) => value === "complete")) return "采集完整"
  if (ingestion.includes("noop")) return "部分未采集"
  return ""
}

export interface StatusNoticeOptions {
  now?: Date
}

export function buildStatusNotices(
  response: HomeResponse,
  options: StatusNoticeOptions = {},
): StatusNotice[] {
  const notices: StatusNotice[] = []
  const now = options.now ?? new Date()
  const today = shanghaiDateKey(now)
  for (const key of MODULE_KEYS) {
    const module = response.modules[key]
    const name = MODULE_LABELS[key]
    if (module.state === "unavailable") {
      const retained = module.data !== null
      notices.push({
        id: `unavailable-${key}`,
        tone: "warn",
        text: retained
          ? `${name}当前不可用，以下为本地留存内容（上次可核实 ${formatShortDateTime(module.generated_at)}）。`
          : `${name}当前不可用，其余模块仍可阅读。`,
      })
      continue
    }
    if (module.state !== "stale") continue
    if (key === "event_changes") {
      const changes = response.modules.event_changes
      if (isUsableModule(changes) && changes.data && changes.data.report_date !== today) {
        notices.push({
          id: "stale",
          tone: "warn",
          text: `已跨日，当前保留 ${formatReportDate(changes.data.report_date)}的上一版内容。事件与报告仍按原日期展示。`,
        })
        continue
      }
    }
    notices.push({
      id: `stale-${key}`,
      tone: "warn",
      text: `${name}数据已过期（生成于 ${formatShortDateTime(module.generated_at)}），当前内容仅供参考。`,
    })
  }
  const ingestionStates = new Set(
    MODULE_KEYS.map((key) => response.modules[key].ingestion_state).filter((value) => value !== null),
  )
  if (ingestionStates.has("incomplete")) {
    const affected = MODULE_KEYS.filter((key) => response.modules[key].ingestion_state === "incomplete")
    const stamps = affected
      .map((key) => response.modules[key].generated_at)
      .filter((value): value is string => Boolean(value))
      .sort()
    const snapshotTime = stamps.length > 0 ? formatShortDateTime(stamps[stamps.length - 1]!) : null
    notices.push({
      id: "ingestion-incomplete",
      tone: "info",
      text: snapshotTime
        ? `上轮抓取或评分未全部完成（快照生成时间 ${snapshotTime}，只代表本版发布时间）。`
        : "上轮抓取或评分未全部完成；当前只有上轮汇总，无法区分抓取失败与待评分。",
    })
  }
  if (ingestionStates.has("unknown")) {
    notices.push({
      id: "ingestion-unknown",
      tone: "info",
      text: "采集状态未知，内容可能不完整。",
    })
  }
  if (ingestionStates.size > 0 && [...ingestionStates].every((value) => value === "noop")) {
    notices.push({
      id: "ingestion-noop",
      tone: "info",
      text: "本时段没有新的采集任务，本版内容沿用上一版。",
    })
  } else if (ingestionStates.has("noop")) {
    notices.push({
      id: "ingestion-noop",
      tone: "info",
      text: "部分模块本时段没有新的采集任务，相关内容沿用上一版。",
    })
  }
  return notices
}

export function sectionLabel(section: string): string {
  if (section === "fresh_strong") return "近 12 小时 · 强信号"
  if (section === "fresh_observe") return "近 12 小时 · 重点观察"
  if (section === "fallback_strong") return "12–48 小时回看 · 强信号"
  if (section === "fallback_observe") return "12–48 小时回看 · 重点观察"
  return "本版重点"
}

export interface NewsRowKey {
  story: string
  link: string
}

// A compact UI key, never a raw article URL in the DOM or route memory.
function shortKey(text: string): string {
  let hash = 0xcbf29ce484222325n
  for (let i = 0; i < text.length; i++) {
    hash = BigInt.asUintN(64, (hash ^ BigInt(text.charCodeAt(i))) * 0x100000001b3n)
  }
  return hash.toString(36)
}

export function newsRowKeys(items: NewsItem[]): NewsRowKey[] {
  const stories = items.map((item) => shortKey(JSON.stringify([item.source, item.first_seen_at, item.title])))
  const events = items.map((item) => item.event_id)
  const occurrences = new Map<string, number>()
  return items.map((item, index) => {
    // Several articles may describe one event. Consult the URL only to
    // disambiguate otherwise identical headlines from the same source and time.
    const base = stories[index]
    const key = stories.indexOf(base) === stories.lastIndexOf(base) ? base : base + "-" + shortKey(item.url)
    const count = occurrences.get(key) ?? 0
    occurrences.set(key, count + 1)
    const id = item.event_id
    return {
      story: count ? key + "-" + count : key,
      link: id && events.indexOf(id) === events.lastIndexOf(id) ? id : `idx-${index}`,
    }
  })
}

export interface NewsSectionGroup {
  section: string
  items: Array<{ item: NewsItem; index: number }>
}

/** Group consecutive news items by their server-provided section, keeping order. */
export function groupNewsBySection(items: NewsItem[], startIndex = 0): NewsSectionGroup[] {
  const groups: NewsSectionGroup[] = []
  items.forEach((item, offset) => {
    const index = startIndex + offset
    const last = groups[groups.length - 1]
    if (last && last.section === item.section) last.items.push({ item, index })
    else groups.push({ section: item.section, items: [{ item, index }] })
  })
  return groups
}

export function changeBlockLabel(
  item: Pick<EventChangeItem, "block" | "correction_kind" | "block_label">,
): string {
  if (item.block_label && item.block_label.trim()) return item.block_label
  if (item.correction_kind === "request") return "要求澄清／问询 · 非否认"
  if (item.correction_kind === "denial") return "澄清／更正线索"
  if (item.block === "pending" || item.block === "verify" || item.block === "verification") return "待验证"
  if (item.block === "advanced") return "推进"
  if (item.block === "correction") return "澄清／更正线索"
  if (item.block === "new") return "新增"
  if (item.block === "observe") return "待观察"
  if (item.block === "update") return "更新"
  return "事件变化"
}

export interface MarketItemView {
  label: string
  valueText: string
  changeText: string
  tone: "up" | "down" | "flat" | "missing" | "plain"
  symbol: string
}

export function describeMarketItem(item: MarketBackgroundItem): MarketItemView {
  const valueText = (item.value ?? "").trim()
  const hasChange =
    (item.change_pct !== null && item.change_pct !== undefined) ||
    (item.direction !== null && item.direction !== undefined)
  if (!valueText && !hasChange) {
    return { label: item.label, valueText: "暂无行情", changeText: "", tone: "missing", symbol: "" }
  }
  if (!hasChange) {
    return { label: item.label, valueText, changeText: "", tone: "plain", symbol: "" }
  }
  const direction = item.direction ?? (item.change_pct == null ? null : item.change_pct > 0 ? "up" : item.change_pct < 0 ? "down" : "flat")
  const tone: MarketItemView["tone"] = direction ?? "missing"
  const symbol = direction === "up" ? "▲ 涨" : direction === "down" ? "▼ 跌" : direction === "flat" ? "▬ 平" : ""
  const changeText = item.change_pct !== null && item.change_pct !== undefined ? `${symbol} ${formatPercent(item.change_pct)}`.trim() : direction ? symbol : ""
  return {
    label: item.label,
    valueText,
    changeText,
    tone,
    symbol,
  }
}

export function describeFeedError(error: HomeFeedError): string {
  switch (error.kind) {
    case "unavailable":
      return "数据服务暂时不可用。"
    case "rate_limited":
      return "请求过于频繁，服务要求稍后重试。"
    case "server":
      return "数据服务返回错误。"
    case "corrupt":
      return "返回的数据未通过校验，本版没有采用。"
    case "network":
      return "无法连接数据服务。"
  }
}

export function retryHint(error: HomeFeedError | null): string {
  if (!error || error.retryAt === null) return ""
  return `将在 ${formatTimeHm(new Date(error.retryAt).toISOString())} 自动重试。`
}

export function retainedNotice(snapshot: HomeSnapshot, error: HomeFeedError | null): string {
  const asOf = snapshot.response.as_of
  const verified = asOf ? `上次可核实 ${formatMonthDay(asOf)} ${formatTimeHm(asOf)}` : "无可核实时间"
  const reason = error ? describeFeedError(error) : ""
  return `${reason}当前显示本地留存内容（${verified}）。`.trim()
}

export function pendingNewsCount(current: HomeResponse, pending: HomeResponse): number {
  const a = current.modules.news.data?.items.length ?? 0
  const b = pending.modules.news.data?.items.length ?? 0
  return b - a
}

export function pendingNotice(current: HomeSnapshot, pending: HomeSnapshot): string {
  const diff = pendingNewsCount(current.response, pending.response)
  if (diff > 0) return `有 ${diff} 条新快讯，阅读位置已保留。`
  return "有新版本，阅读位置已保留。"
}

export function usableNewsItems(response: HomeResponse) {
  const module = response.modules.news
  return isUsableModule(module) && module.data ? module.data.items : []
}
