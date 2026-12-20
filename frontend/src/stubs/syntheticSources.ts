import type { HomeFetchResult } from "../api/homeClient"
import type { RadarEventDetail, RadarEventSummary } from "../api/radar"

export class SyntheticHomeSource {
  async fetchHome(): Promise<HomeFetchResult> {
    return { kind: "aborted" }
  }
}

export class SyntheticRadarSource {
  async listEvents(): Promise<RadarEventSummary[]> {
    return []
  }

  async fetchEventDetail(): Promise<RadarEventDetail | null> {
    return null
  }
}
