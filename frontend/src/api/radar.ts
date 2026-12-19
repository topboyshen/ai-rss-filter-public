import type { EventTab } from "./types"

export type { EventTab }

export interface RadarEventSummary {
  event_id: string
  title: string
  topic: string
  state: string
  publisher: string
  score: number
  collected_at: string
  stock: string | null
}

export interface RadarEvidence {
  kind: "current" | "prior"
  collected_at: string
  publisher: string
  title: string
  note: string
}

export interface RadarReactionSample {
  label: string
  window: string
  sample_size: number
  summary: string
}

export interface RadarQuote {
  label: string
  available: boolean
  value: string | null
  change_pct: number | null
  direction: "up" | "down" | "flat" | null
}

export interface RadarReaction {
  status: "window_open" | "available" | "no_sample"
  message: string
  samples: RadarReactionSample[]
  quote: RadarQuote
}

export interface RadarSimilarEvent {
  title: string
  note: string
}

export interface RadarEventDetail extends RadarEventSummary {
  fact: string
  original: {
    url: string
    title: string
    publisher: string
    collected_at: string
    body: string
  }
  evidence: RadarEvidence[]
  reaction: RadarReaction
  similar: {
    items: RadarSimilarEvent[]
    disclaimer: string
  }
}

export interface RadarSource {
  listEvents(options: { hasStocks: boolean; signal?: AbortSignal }): Promise<RadarEventSummary[]>
  fetchEventDetail(eventId: string, signal?: AbortSignal): Promise<RadarEventDetail | null>
}

export function isEventTab(value: unknown): value is EventTab {
  return value === "overview" || value === "reaction" || value === "similar"
}

export const EVENT_TAB_LABELS: Record<EventTab, string> = {
  overview: "概览",
  reaction: "市场反应",
  similar: "历史相似",
}
