import { ref, shallowRef, type Ref, type ShallowRef } from "vue"
import { resolveRadarSource } from "@/api"
import type { RadarEventSummary, RadarSource } from "@/api/radar"

const source: RadarSource = resolveRadarSource()
const events: ShallowRef<RadarEventSummary[] | null> = shallowRef(null)
const loading: Ref<boolean> = ref(false)
const failed: Ref<boolean> = ref(false)
let inflight: Promise<void> | null = null

export function useRadarList() {
  async function ensureLoaded(force = false): Promise<void> {
    if (events.value !== null && !force) return
    if (inflight && !force) return inflight
    loading.value = true
    failed.value = false
    const run = source
      .listEvents({ hasStocks: false })
      .then((list) => {
        events.value = list
      })
      .catch(() => {
        failed.value = true
      })
      .finally(() => {
        loading.value = false
        if (inflight === run) inflight = null
      })
    inflight = run
    return run
  }
  return { events, loading, failed, ensureLoaded }
}

export function radarSource(): RadarSource {
  return source
}

export function resetRadarStoreForTests(): void {
  events.value = null
  loading.value = false
  failed.value = false
  inflight = null
}
