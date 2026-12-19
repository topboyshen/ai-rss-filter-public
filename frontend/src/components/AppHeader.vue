<script setup lang="ts">
import { useRoute } from "vue-router"
import ThemeToggle from "./ThemeToggle.vue"
import { MOCK_MODE, publicConfig } from "@/lib/config"
import { externalEventsListUrl } from "@/lib/events"

const mockMode = MOCK_MODE
const eventsExternalUrl = externalEventsListUrl()

const route = useRoute()

function isActive(path: string): boolean {
  if (path === "/") return route.path === "/"
  return route.path === path || route.path.startsWith(`${path}/`)
}
</script>

<template>
  <header class="flex flex-wrap items-center gap-x-10 border-b border-rule py-1.5 lg:min-h-20 lg:flex-nowrap lg:gap-x-17 lg:py-0">
    <RouterLink
      to="/"
      class="order-1 flex items-center gap-2.5 whitespace-nowrap text-[23px] font-bold leading-none tracking-[-1px] lg:text-[28px]"
      aria-label="AI Filter 首页"
    >
      <svg class="h-7 w-[26px] lg:h-8 lg:w-[31px]" viewBox="0 0 34 32" fill="currentColor" aria-hidden="true">
        <path d="M0 3h34l-4 6H4zm6 9h22l-4 6H10zm6 9h10l-4 7h-2z" />
      </svg>
      <span class="font-serif">AI Filter</span>
    </RouterLink>
    <nav aria-label="主导航" class="order-3 flex w-full items-stretch gap-8 lg:order-2 lg:w-auto lg:gap-9">
      <RouterLink
        to="/"
        class="nav-link touch-target relative grid min-w-[42px] place-items-center px-0.5 text-[15px] font-semibold lg:min-h-12"
        :aria-current="isActive('/') ? 'page' : undefined"
        :class="{ 'nav-current': isActive('/') }"
      >今日</RouterLink>
      <RouterLink
        to="/news"
        class="nav-link touch-target relative grid min-w-[42px] place-items-center px-0.5 text-[15px] font-semibold lg:min-h-12"
        :aria-current="isActive('/news') ? 'page' : undefined"
        :class="{ 'nav-current': isActive('/news') }"
      >快讯</RouterLink>
      <RouterLink
        v-if="mockMode"
        to="/events"
        class="nav-link touch-target relative grid min-w-[42px] place-items-center px-0.5 text-[15px] font-semibold lg:min-h-12"
        :aria-current="isActive('/events') ? 'page' : undefined"
        :class="{ 'nav-current': isActive('/events') }"
      >事件</RouterLink>
      <a
        v-else-if="eventsExternalUrl"
        :href="eventsExternalUrl"
        target="_blank"
        rel="noopener noreferrer"
        class="nav-link touch-target relative grid min-w-[42px] place-items-center px-0.5 text-[15px] font-semibold lg:min-h-12"
        data-testid="nav-events-external"
      >
        事件<span aria-hidden="true" class="ml-0.5 text-[0.8em]">↗</span>
        <span class="sr-only">（原公开事件站点，在新窗口打开）</span>
      </a>
      <a
        v-if="publicConfig.researchUrl"
        :href="publicConfig.researchUrl"
        target="_blank"
        rel="noopener noreferrer"
        class="nav-link touch-target relative grid min-w-[42px] place-items-center px-0.5 text-[15px] font-semibold lg:min-h-12"
        :class="{ 'nav-current': isActive('/research') }"
        data-testid="nav-research"
      >
        研究<span aria-hidden="true" class="ml-0.5 text-[0.8em]">↗</span>
        <span class="sr-only">（外部研究站点，在新窗口打开）</span>
      </a>
    </nav>
    <ThemeToggle />
  </header>
</template>

<style scoped>
.nav-link[aria-current="page"]::after,
.nav-link.nav-current::after {
  content: "";
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 3px;
  background: var(--navy);
}
</style>
