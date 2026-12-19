import { beforeEach, describe, expect, it } from "vitest"
import {
  THEME_STORAGE_KEY,
  applyThemeToDocument,
  initTheme,
  persistTheme,
  readStoredTheme,
  useTheme,
} from "@/composables/theme"

function memoryStorage(initial: Record<string, string> = {}) {
  const data = new Map<string, string>(Object.entries(initial))
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => void data.set(key, value),
  }
}

describe("theme preference", () => {
  beforeEach(() => {
    window.localStorage.clear()
    document.documentElement.classList.remove("dark")
    document.documentElement.style.colorScheme = ""
    applyThemeToDocument("light")
  })

  it("defaults to light and remembers an explicit dark choice", () => {
    expect(readStoredTheme(memoryStorage())).toBe("light")
    const storage = memoryStorage()
    persistTheme("dark", storage)
    expect(storage.getItem(THEME_STORAGE_KEY)).toBe("dark")
    expect(readStoredTheme(storage)).toBe("dark")
  })

  it("falls back to light when storage throws", () => {
    const broken = {
      getItem: () => {
        throw new Error("blocked")
      },
      setItem: () => {
        throw new Error("blocked")
      },
    }
    expect(readStoredTheme(broken)).toBe("light")
    expect(() => persistTheme("dark", broken)).not.toThrow()
  })

  it("applies the dark class on the document root", () => {
    applyThemeToDocument("dark")
    expect(document.documentElement.classList.contains("dark")).toBe(true)
    expect(document.documentElement.style.colorScheme).toBe("dark")
    applyThemeToDocument("light")
    expect(document.documentElement.classList.contains("dark")).toBe(false)
    expect(document.documentElement.style.colorScheme).toBe("light")
  })

  it("toggles and persists through the composable", () => {
    initTheme()
    const { theme, toggleTheme } = useTheme()
    expect(theme.value).toBe("light")
    toggleTheme()
    expect(theme.value).toBe("dark")
    expect(document.documentElement.classList.contains("dark")).toBe(true)
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark")
    toggleTheme()
    expect(theme.value).toBe("light")
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("light")
  })

  it("initialises from the stored dark choice", () => {
    window.localStorage.setItem(THEME_STORAGE_KEY, "dark")
    expect(initTheme()).toBe("dark")
    expect(document.documentElement.classList.contains("dark")).toBe(true)
  })
})
