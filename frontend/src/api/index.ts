import { createHttpHomeSource, type HomeSource } from "./homeClient"
import type { RadarSource } from "./radar"
import { SyntheticHomeSource, SyntheticRadarSource } from "@/api/synthetic/syntheticSources"
import { isMockDataSource } from "@/lib/config"

export function resolveHomeSource(): HomeSource {
  if (isMockDataSource()) return new SyntheticHomeSource({ latencyMs: 120 })
  return createHttpHomeSource()
}

function unavailableRadarSource(): RadarSource {
  const fail = () => Promise.reject(new Error("Radar API is not part of the Batch 01 deliverable"))
  return { listEvents: fail, fetchEventDetail: fail }
}

export function resolveRadarSource(): RadarSource {
  if (isMockDataSource()) return new SyntheticRadarSource()
  return unavailableRadarSource()
}
