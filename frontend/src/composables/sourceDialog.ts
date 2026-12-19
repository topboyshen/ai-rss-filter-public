import { reactive } from "vue"
import { isMockDataSource } from "@/lib/config"
import { syntheticOriginal } from "@/api/synthetic/homeFixtures"

export interface SourceDialogPayload {
  title: string
  publisher: string
  collected_at: string
  body: string
  url: string
}

interface SourceDialogState {
  open: boolean
  payload: SourceDialogPayload | null
}

const state = reactive<SourceDialogState>({ open: false, payload: null })

export function openOriginal(input: { title: string; source: string; url: string; collectedAt: string }): void {
  if (!isMockDataSource()) {
    window.open(input.url, "_blank", "noopener,noreferrer")
    return
  }
  const original = syntheticOriginal({
    url: input.url,
    title: input.title,
    source: input.source,
    collectedAt: input.collectedAt,
  })
  state.payload = { ...original, url: input.url }
  state.open = true
}

export function closeOriginal(): void {
  state.open = false
}

export function useSourceDialog() {
  return { state, openOriginal, closeOriginal }
}
