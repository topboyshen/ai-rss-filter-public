import { afterEach, describe, expect, it } from "vitest"
import viteConfig from "../../vite.config"

const original = process.env.VITE_DATA_SOURCE

function loadConfig(mode: string) {
  const factory = viteConfig as unknown as (env: { mode: string; command: string }) => {
    build: { outDir: string }
    define: { __AI_FILTER_MOCK__: string }
  }
  return factory({ mode, command: "build" })
}

afterEach(() => {
  if (original === undefined) delete process.env.VITE_DATA_SOURCE
  else process.env.VITE_DATA_SOURCE = original
})

describe("build mode and output separation", () => {
  it("uses distinct output dirs and mode-owned mock flag", () => {
    delete process.env.VITE_DATA_SOURCE
    const api = loadConfig("api")
    expect(api.build.outDir).toBe("dist-api")
    expect(api.define.__AI_FILTER_MOCK__).toBe("false")
    const mock = loadConfig("production")
    expect(mock.build.outDir).toBe("dist-mock")
    expect(mock.define.__AI_FILTER_MOCK__).toBe("true")
  })

  it("rejects VITE_DATA_SOURCE conflicts with the Vite mode", () => {
    process.env.VITE_DATA_SOURCE = "mock"
    expect(() => loadConfig("api")).toThrow(/conflicts with Vite mode/)
    process.env.VITE_DATA_SOURCE = "api"
    expect(() => loadConfig("production")).toThrow(/conflicts with Vite mode/)
    process.env.VITE_DATA_SOURCE = "other"
    expect(() => loadConfig("api")).toThrow(/unsupported/)
  })
})
