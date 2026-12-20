/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_DATA_SOURCE?: string
  readonly VITE_RESEARCH_URL?: string
  readonly VITE_EVENTS_EXTERNAL_URL?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
declare const __AI_FILTER_MOCK__: boolean
