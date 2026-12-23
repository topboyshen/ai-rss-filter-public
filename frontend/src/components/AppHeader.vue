<script setup lang="ts">
import { useRoute } from "vue-router"
import ThemeToggle from "./ThemeToggle.vue"

const route = useRoute()

function isActive(path: string): boolean {
  if (path === "/") return route.path === "/"
  return route.path === path || route.path.startsWith(`${path}/`)
}

const navItems = [
  { path: "/", label: "今日", testId: "nav-today" },
  { path: "/news", label: "快讯", testId: "nav-news" },
  { path: "/events", label: "事件", testId: "nav-events" },
  { path: "/research", label: "研究", testId: "nav-research" },
  { path: "/quality", label: "模型质量", testId: "nav-quality" },
] as const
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
    <nav aria-label="主导航" class="order-3 flex w-full items-stretch gap-6 overflow-x-auto lg:order-2 lg:w-auto lg:gap-8">
      <RouterLink
        v-for="item in navItems"
        :key="item.path"
        :to="item.path"
        :data-testid="item.testId"
        class="nav-link touch-target relative grid min-w-[42px] shrink-0 place-items-center px-0.5 text-[15px] font-semibold"
        :aria-current="isActive(item.path) ? 'page' : undefined"
        :class="{ 'nav-current': isActive(item.path) }"
      >{{ item.label }}</RouterLink>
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
