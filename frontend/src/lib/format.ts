/**
 * Time and number formatting. All display and day boundaries use Asia/Shanghai.
 * Date-only values (report_date / week) are parsed as calendar dates and are
 * never shifted through a timezone.
 */

const SHANGHAI = "Asia/Shanghai"
const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"] as const

const shanghaiDateFormatter = new Intl.DateTimeFormat("en-CA", {
  timeZone: SHANGHAI,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
})

const partsFormatter = new Intl.DateTimeFormat("en-CA", {
  timeZone: SHANGHAI,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
})

export interface ShanghaiParts {
  year: number
  month: number
  day: number
  hour: number
  minute: number
  dateKey: string
  weekday: string
}

export function shanghaiParts(iso: string): ShanghaiParts {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) throw new Error(`Invalid timestamp: ${iso}`)
  const map: Record<string, string> = {}
  for (const part of partsFormatter.formatToParts(date)) {
    if (part.type !== "literal") map[part.type] = part.value
  }
  const year = Number(map.year)
  const month = Number(map.month)
  const day = Number(map.day)
  const hour = Number(map.hour) % 24
  const minute = Number(map.minute)
  const weekdayIndex = new Date(Date.UTC(year, month - 1, day)).getUTCDay()
  return {
    year,
    month,
    day,
    hour,
    minute,
    dateKey: `${map.year}-${map.month}-${map.day}`,
    weekday: WEEKDAYS[weekdayIndex] ?? "",
  }
}

function parseDateOnly(dateOnly: string): { year: number; month: number; day: number; weekday: string } {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateOnly)
  if (!match) throw new Error(`Invalid date: ${dateOnly}`)
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const weekday = WEEKDAYS[new Date(Date.UTC(year, month - 1, day)).getUTCDay()] ?? ""
  return { year, month, day, weekday }
}

export function shanghaiDateKey(value: string | number | Date): string {
  const date = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(date.getTime())) return ""
  const map: Record<string, string> = {}
  for (const part of shanghaiDateFormatter.formatToParts(date)) {
    if (part.type !== "literal") map[part.type] = part.value
  }
  return `${map.year}-${map.month}-${map.day}`
}

export function formatShortDateTime(iso: string | null): string {
  if (!iso) return "时间未知"
  try {
    return `${formatMonthDay(iso)} ${formatTimeHm(iso)}`
  } catch {
    return "时间未知"
  }
}

export function formatTimeHm(iso: string): string {
  const p = shanghaiParts(iso)
  return `${String(p.hour).padStart(2, "0")}:${String(p.minute).padStart(2, "0")}`
}

export function formatMonthDay(isoOrDate: string): string {
  if (/^\d{4}-\d{2}-\d{2}$/.test(isoOrDate)) {
    const d = parseDateOnly(isoOrDate)
    return `${d.month} 月 ${d.day} 日`
  }
  const p = shanghaiParts(isoOrDate)
  return `${p.month} 月 ${p.day} 日`
}

export function formatReportDate(dateOnly: string): string {
  const d = parseDateOnly(dateOnly)
  return `${d.month} 月 ${d.day} 日`
}

/**
 * Format a collection ("收录") time. When the item is from another Shanghai
 * calendar day than the reference (snapshot time), the date is included so a
 * stale snapshot is never mistaken for today.
 */
export function formatCollectedTime(
  iso: string,
  referenceIso: string | null,
  options: { forceDate?: boolean } = {},
): string {
  const p = shanghaiParts(iso)
  const hm = formatTimeHm(iso)
  if (options.forceDate) return `${p.month} 月 ${p.day} 日 ${hm}`
  if (!referenceIso) return hm
  const ref = shanghaiParts(referenceIso)
  if (ref.dateKey !== p.dateKey) return `${p.month} 月 ${p.day} 日 ${hm}`
  return hm
}

export interface CollectedTimeParts {
  hm: string
  dateLabel: string | null
}

/** Split a collected time into a HH:mm value and an optional date label. */
export function collectedTimeParts(
  iso: string,
  referenceIso: string | null,
  options: { forceDate?: boolean } = {},
): CollectedTimeParts {
  const p = shanghaiParts(iso)
  const hm = formatTimeHm(iso)
  const ref = referenceIso ? shanghaiParts(referenceIso) : null
  const showDate = options.forceDate === true || (ref !== null && ref.dateKey !== p.dateKey)
  return { hm, dateLabel: showDate ? `${p.month} 月 ${p.day} 日` : null }
}

export function formatEditionStamp(iso: string): string {
  const p = shanghaiParts(iso)
  const hm = formatTimeHm(iso)
  return `${p.month} 月 ${p.day} 日 ${p.weekday} · 北京时间 ${hm}`
}

export function formatScore(score: number): string {
  return score.toFixed(1)
}

export function formatPercent(value: number): string {
  const sign = value > 0 ? "+" : value < 0 ? "−" : ""
  return `${sign}${Math.abs(value).toFixed(2)}%`
}
