// Deployment-specific same-origin runtime configuration (replace /config.js).
// Only public filing links belong here; in-app navigation and APIs are built
// into the release. No keys, credentials, private origins or legacy config.
window.__AI_FILTER_CONFIG__ = {
  footerLinks: [
    { label: "备案样例（部署时替换）", href: "https://beian.example.invalid/record" },
  ],
}
