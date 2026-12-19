// Applies the remembered local theme choice before first paint. No inline
// script, so a strict script-src CSP can keep allowing only same-origin files.
;(function () {
  try {
    if (window.localStorage.getItem("ai-filter-theme") === "dark") {
      document.documentElement.classList.add("dark")
    }
  } catch (error) {
    void error
  }
})()
