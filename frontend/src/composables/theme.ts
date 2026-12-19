import { ref } from "vue"

export type Theme = "light" | "dark"
export const THEME_STORAGE_KEY = "ai-filter-theme"

function safeLocalStorage(): Pick<Storage, "getItem" | "setItem"> | null {
  try {
    return typeof window !== "undefined" ? window.localStorage : null
  } catch {
    return null
  }
}

export function readStoredTheme(storage: Pick<Storage, "getItem"> | null = safeLocalStorage()): Theme {
  try {
    return storage?.getItem(THEME_STORAGE_KEY) === "dark" ? "dark" : "light"
  } catch {
    return "light"
  }
}

export function applyThemeToDocument(theme: Theme, root: HTMLElement = document.documentElement): void {
  root.classList.toggle("dark", theme === "dark")
  root.style.colorScheme = theme
}

export function persistTheme(theme: Theme, storage: Pick<Storage, "setItem"> | null = safeLocalStorage()): void {
  try {
    storage?.setItem(THEME_STORAGE_KEY, theme)
  } catch {
    // Private mode or blocked storage: keep the in-memory choice only.
  }
}

const themeState = ref<Theme>("light")

export function initTheme(): Theme {
  const theme = readStoredTheme()
  themeState.value = theme
  applyThemeToDocument(theme)
  return theme
}

export function useTheme() {
  function setTheme(next: Theme): void {
    themeState.value = next
    applyThemeToDocument(next)
    persistTheme(next)
  }
  function toggleTheme(): void {
    setTheme(themeState.value === "dark" ? "light" : "dark")
  }
  return { theme: themeState, setTheme, toggleTheme }
}
