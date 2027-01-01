import { formatShortDateTime } from "@/lib/format"

export interface CollectionProgress {
  finished: number
  failed: number
  notQueued: number
  queue: { asOf: number; active: number; staged: number } | null
}

export function parseProgress(value: string | null, now: number): CollectionProgress | null {
  if (!value || value.length > 128 || !/^v1,\d+,\d+,\d+(?:,\d+,\d+,\d+)?$/.test(value)) return null
  const [finished, failed, notQueued, asOf, active, staged] = value.slice(3).split(",").map(Number)
  const isCount = (n: number | undefined): n is number => n !== undefined && n >= 0 && n <= 10_000_000
  if (!finished || finished * 1000 > now + 60_000 || !isCount(failed) || !isCount(notQueued)) return null
  const queue =
    asOf && asOf >= finished && asOf * 1000 <= now + 60_000 && now - asOf * 1000 <= 2_400_000 &&
    isCount(active) && isCount(staged) ? { asOf, active, staged } : null
  return { finished, failed, notQueued, queue }
}

export function progressText(progress: CollectionProgress | null): string {
  if (!progress) return "当前评分进度未知。"
  const stamp = (seconds: number) => formatShortDateTime(new Date(seconds * 1000).toISOString())
  const { finished, failed, notQueued, queue } = progress
  const attempt = `最近一轮（${stamp(finished)}）失败源 ${failed} 个，未入队 ${notQueued} 条。`
  if (!queue) return attempt + "当前评分进度未知。"
  const status = queue.active || queue.staged ? `待评 ${queue.active} 条，暂存 ${queue.staged} 条` : "待评队列已清空"
  return attempt + `${stamp(queue.asOf)} 核对，${status}。`
}
