// Deployment-specific same-origin runtime configuration (replace /config.js).
// Use only explicitly configured public entries; unconfigured entries stay null
// and the UI hides the corresponding actions. No keys or credentials here.
window.__AI_FILTER_CONFIG__ = {
  eventsExternalUrl: "https://events.example.invalid",
  researchUrl: "https://research.example.invalid",
  footerLinks: [
    { label: "备案样例（部署时替换）", href: "https://beian.example.invalid/record" },
  ],
}
