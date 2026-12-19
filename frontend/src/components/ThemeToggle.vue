<script setup lang="ts">
import { useTheme } from "@/composables/theme"

const { theme, toggleTheme } = useTheme()
</script>

<template>
  <button
    type="button"
    class="touch-target order-2 ml-auto inline-flex min-h-11 items-center gap-1.5 text-sm font-medium lg:order-3"
    :aria-label="theme === 'dark' ? '切换浅色主题' : '切换深色主题'"
    :aria-pressed="theme === 'dark'"
    data-testid="theme-toggle"
    @click="toggleTheme"
  >
    <svg class="h-[18px] w-[18px] shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
      <path v-if="theme !== 'dark'" d="M20 15A9 9 0 0 1 9 3a9 9 0 1 0 11 12Z" />
      <g v-else>
        <circle cx="12" cy="12" r="4" />
        <path d="M12 1v3m0 16v3M1 12h3m16 0h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2" />
      </g>
    </svg>
    <span>{{ theme === "dark" ? "浅色" : "深色" }}</span>
  </button>
</template>
