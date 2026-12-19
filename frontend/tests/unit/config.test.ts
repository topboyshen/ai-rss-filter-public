import { afterEach, describe, expect, it } from "vitest"
import { resolvePublicConfig, sanitizeExternalUrl } from "@/lib/config"

describe("public runtime configuration", () => {
  afterEach(() => {
    delete window.__AI_FILTER_CONFIG__
  })

  it("only accepts http(s) external URLs", () => {
    expect(sanitizeExternalUrl("https://research.example.invalid/reports")).toBe("https://research.example.invalid/reports")
    expect(sanitizeExternalUrl("http://research.example.invalid/")).toBe("http://research.example.invalid/")
    expect(sanitizeExternalUrl("javascript:alert(1)")).toBeNull()
    expect(sanitizeExternalUrl("data:text/html,hi")).toBeNull()
    expect(sanitizeExternalUrl("/relative/path")).toBeNull()
    expect(sanitizeExternalUrl("")).toBeNull()
    expect(sanitizeExternalUrl(42)).toBeNull()
  })

  it("hides unconfigured entries and sanitizes footer links", () => {
    const empty = resolvePublicConfig()
    expect(empty.researchUrl).toBeNull()
    expect(empty.eventsExternalUrl).toBeNull()
    expect(empty.footerLinks).toEqual([])

    window.__AI_FILTER_CONFIG__ = {
      researchUrl: "https://research.example.invalid/",
      eventsExternalUrl: "javascript:alert(1)",
      footerLinks: [
        { label: "备案样例", href: "https://beian.example.invalid/record" },
        { label: "坏链接", href: "javascript:alert(1)" },
        { label: "", href: "https://example.invalid/" },
      ],
    }
    const config = resolvePublicConfig()
    expect(config.researchUrl).toBe("https://research.example.invalid/")
    expect(config.eventsExternalUrl).toBeNull()
    expect(config.footerLinks).toEqual([{ label: "备案样例", href: "https://beian.example.invalid/record" }])
  })
})
