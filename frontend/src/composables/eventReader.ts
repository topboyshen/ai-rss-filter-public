import { ref, shallowRef, type Ref, type ShallowRef } from "vue"
import type { RadarEventDetail, RadarSource } from "@/api/radar"

function isAbortLike(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError"
}

/**
 * Loads event details with request-sequence protection: if A is requested and
 * then B, a late A response can never overwrite B.
 */
export class EventDetailLoader {
  readonly detail: ShallowRef<RadarEventDetail | null> = shallowRef(null)
  readonly loading: Ref<boolean> = ref(false)
  readonly notFound: Ref<boolean> = ref(false)
  readonly failed: Ref<boolean> = ref(false)
  private readonly source: RadarSource
  private seq = 0
  private controller: AbortController | null = null

  constructor(source: RadarSource) {
    this.source = source
  }

  async load(eventId: string): Promise<void> {
    const seq = ++this.seq
    this.controller?.abort()
    const controller = new AbortController()
    this.controller = controller
    this.loading.value = true
    this.notFound.value = false
    this.failed.value = false
    this.detail.value = null
    try {
      const result = await this.source.fetchEventDetail(eventId, controller.signal)
      if (seq !== this.seq) return
      if (result === null) this.notFound.value = true
      else this.detail.value = result
    } catch (error) {
      if (seq !== this.seq) return
      if (isAbortLike(error)) return
      this.failed.value = true
    } finally {
      if (seq === this.seq) this.loading.value = false
    }
  }

  retry(eventId: string): Promise<void> {
    return this.load(eventId)
  }

  clear(): void {
    this.seq += 1
    this.controller?.abort()
    this.controller = null
    this.loading.value = false
    this.detail.value = null
    this.notFound.value = false
    this.failed.value = false
  }
}
