import { fileURLToPath, URL } from "node:url"
import { defineConfig } from "vitest/config"
import vue from "@vitejs/plugin-vue"
import tailwindcss from "@tailwindcss/vite"

const srcPath = (relative: string) => fileURLToPath(new URL(relative, import.meta.url))

export default defineConfig(({ mode }) => {
  const apiMode = mode === "api"
  const requested = (process.env.VITE_DATA_SOURCE ?? "").trim().toLowerCase()
  if (requested && requested !== "api" && requested !== "mock") {
    throw new Error(`VITE_DATA_SOURCE=${requested} is unsupported; use api or mock.`)
  }
  if (requested && (requested === "api") !== apiMode) {
    throw new Error(
      `VITE_DATA_SOURCE=${requested} conflicts with Vite mode ${mode}; use --mode api for the release build and omit VITE_DATA_SOURCE for mock builds.`,
    )
  }
  const mock = !apiMode
  const mockAliases = mock ? [
    { find: "@/pages/EventsPage.vue", replacement: srcPath("./src/pages/MockEventsPage.vue") },
    { find: "@/pages/ResearchPage.vue", replacement: srcPath("./src/pages/MockResearchPage.vue") },
    { find: "@/pages/QualityPage.vue", replacement: srcPath("./src/pages/MockQualityPage.vue") },
  ] : []
  const apiAliases = mock ? [] : [
    { find: "@/components/DemoBar.vue", replacement: srcPath("./src/stubs/NoopComponent.vue") },
    { find: "@/components/SourceDialog.vue", replacement: srcPath("./src/stubs/NoopComponent.vue") },
    { find: "@/api/synthetic/syntheticSources", replacement: srcPath("./src/stubs/syntheticSources.ts") },
    { find: "@/api/synthetic/homeFixtures", replacement: srcPath("./src/stubs/homeFixtures.ts") },
    { find: "@/api/synthetic/session", replacement: srcPath("./src/stubs/session.ts") },
  ]
  return {
    // The API build is served both at the private root and under /reading/ on the public host.
    // Relative asset URLs let one immutable artifact work at either mount point.
    base: apiMode ? "./" : "/",
    plugins: [vue(), tailwindcss()],
    define: {
      __AI_FILTER_MOCK__: JSON.stringify(mock),
    },
    resolve: {
      alias: [...mockAliases, ...apiAliases, { find: "@", replacement: srcPath("./src") }],
    },
    server: { host: "127.0.0.1", port: 5173, strictPort: true },
    preview: { host: "127.0.0.1", port: 4173, strictPort: true },
    build: {
      outDir: apiMode ? "dist-api" : "dist-mock",
      emptyOutDir: true,
      target: "es2022",
    },
    test: {
      environment: "happy-dom",
      include: ["tests/unit/**/*.test.ts"],
      restoreMocks: true,
    },
  }
})
