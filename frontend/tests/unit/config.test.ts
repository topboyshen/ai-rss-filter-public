import { describe, expect, it } from "vitest"
import { resolvePublicConfig } from "@/lib/config"

describe("runtime public config", () => {
  it("keeps unknown fields out and sanitizes footer links", () => {
    window.__AI_FILTER_CONFIG__ = {}
    const empty = resolvePublicConfig()
    expect(Object.keys(empty)).toEqual(["footerLinks"])
    expect(empty.footerLinks).toEqual([])
    window.__AI_FILTER_CONFIG__ = {
      eventsExternalUrl: "https://events.example.invalid",
      researchUrl: "https://research.example.invalid/",
      footerLinks: [
        { label: "备案样例", href: "https://beian.example.invalid/record" },
        { label: "坏链接", href: "javascript:alert(1)" },
        { label: "凭据链接", href: "https://user:pass@example.invalid/" },
        { label: "", href: "https://example.invalid/" },
      ],
    }
    const config = resolvePublicConfig()
    expect(Object.keys(config)).toEqual(["footerLinks"])
    expect(config.footerLinks).toEqual([{ label: "备案样例", href: "https://beian.example.invalid/record" }])
    delete window.__AI_FILTER_CONFIG__
  })
})
