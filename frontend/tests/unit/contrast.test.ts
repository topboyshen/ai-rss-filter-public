import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"

const css = ["main", "today"].map((name) => readFileSync(resolve(process.cwd(), `src/styles/${name}.css`), "utf8")).join("\n")

function parseTokens(selector: string): Record<string, string> {
  const index = css.indexOf(`${selector} {`)
  if (index < 0) throw new Error(`selector not found: ${selector}`)
  const body = css.slice(css.indexOf("{", index) + 1, css.indexOf("}", index))
  const tokens: Record<string, string> = {}
  for (const match of body.matchAll(/--([a-z-]+):\s*(#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6})\s*;/g)) {
    const raw = match[2]!.toLowerCase()
    tokens[match[1]!] = raw.length === 4 ? `#${raw[1]}${raw[1]}${raw[2]}${raw[2]}${raw[3]}${raw[3]}` : raw
  }
  return tokens
}

function channel(value: number): number {
  const s = value / 255
  return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
}

function luminance(hex: string): number {
  const r = parseInt(hex.slice(1, 3), 16)
  const g = parseInt(hex.slice(3, 5), 16)
  const b = parseInt(hex.slice(5, 7), 16)
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
}

function contrast(a: string, b: string): number {
  const la = luminance(a)
  const lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

const light = parseTokens(":root")
const dark = parseTokens(":root.dark")

const TEXT_PAIRS: Array<[string, string]> = [
  ["ink", "paper"],
  ["ink", "bg"],
  ["ink", "soft"],
  ["muted", "paper"],
  ["muted", "bg"],
  ["muted", "soft"],
  ["muted", "alert"],
  ["accent", "paper"],
  ["accent", "bg"],
  ["accent", "alert"],
  ["up", "paper"],
  ["down", "paper"],
  ["bar-ink", "bar"],
]

describe("theme token contrast", () => {
  it("defines the same semantic tokens for light and dark themes", () => {
    expect(Object.keys(light).sort()).toEqual(Object.keys(dark).sort())
    for (const token of ["paper", "bg", "navy", "ink", "muted", "rule", "accent", "soft", "alert"]) {
      expect(light[token], `light ${token}`).toBeDefined()
      expect(dark[token], `dark ${token}`).toBeDefined()
    }
  })

  it.each(TEXT_PAIRS)("light theme %s on %s reaches 4.5:1", (fg, bg) => {
    expect(contrast(light[fg]!, light[bg]!)).toBeGreaterThanOrEqual(4.5)
  })

  it.each(TEXT_PAIRS)("dark theme %s on %s reaches 4.5:1", (fg, bg) => {
    expect(contrast(dark[fg]!, dark[bg]!)).toBeGreaterThanOrEqual(4.5)
  })

  it("keeps focus outlines visible with at least 3:1 against paper", () => {
    expect(contrast(light.focus!, light.paper!)).toBeGreaterThanOrEqual(3)
    expect(contrast(dark.focus!, dark.paper!)).toBeGreaterThanOrEqual(3)
  })

  it.each([
    { mode: "light", tokens: { ...light, ...parseTokens("body:has(.reading-home)") } },
    { mode: "dark", tokens: { ...dark, ...parseTokens(".dark body:has(.reading-home)") } },
  ])("keeps reading-home text legible in $mode mode", ({ tokens }) => {
    for (const [fg, bg] of [
      ["ink", "canvas"], ["muted", "canvas"], ["muted", "paper"], ["blue", "tint"],
      ["blue", "paper"], ["blue", "canvas"], ["warning", "alert"],
    ] as const) {
      expect(contrast(tokens[fg]!, tokens[bg]!), `${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5)
    }
  })

  it("matches the handoff light palette", () => {
    expect(light.paper).toBe("#ffffff")
    expect(light.bg).toBe("#f5f4f0")
    expect(light.navy).toBe("#102c41")
    expect(light.ink).toBe("#132f44")
    expect(light.muted).toBe("#52636d")
    expect(light.rule).toBe("#d4d9da")
  })
})
