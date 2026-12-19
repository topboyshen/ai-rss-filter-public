import { fileURLToPath, URL } from "node:url"
import { defineConfig } from "vitest/config"
import vue from "@vitejs/plugin-vue"
import tailwindcss from "@tailwindcss/vite"

const srcPath = (relative: string) => fileURLToPath(new URL(relative, import.meta.url))

export default defineConfig(({ mode }) => {
  const mock = (process.env.VITE_DATA_SOURCE ?? (mode === "api" ? "api" : "mock")) !== "api"
  const apiAliases = mock ? [] : [
    { find: "@/components/DemoBar.vue", replacement: srcPath("./src/stubs/NoopComponent.vue") },
    { find: "@/components/SourceDialog.vue", replacement: srcPath("./src/stubs/NoopComponent.vue") },
    { find: "@/api/synthetic/syntheticSources", replacement: srcPath("./src/stubs/syntheticSources.ts") },
    { find: "@/api/synthetic/homeFixtures", replacement: srcPath("./src/stubs/homeFixtures.ts") },
    { find: "@/api/synthetic/session", replacement: srcPath("./src/stubs/session.ts") },
    { find: "@/pages/EventsPage.vue", replacement: srcPath("./src/pages/ExternalEventsPage.vue") },
  ]
  return {
    plugins: [vue(), tailwindcss()],
    define: {
      __AI_FILTER_MOCK__: JSON.stringify(mock),
    },
    resolve: {
      alias: [...apiAliases, { find: "@", replacement: srcPath("./src") }],
    },
    server: { host: "127.0.0.1", port: 5173, strictPort: true },
    preview: { host: "127.0.0.1", port: 4173, strictPort: true },
    build: { target: "es2022" },
    test: {
      environment: "happy-dom",
      include: ["tests/unit/**/*.test.ts"],
      restoreMocks: true,
    },
  }
})
