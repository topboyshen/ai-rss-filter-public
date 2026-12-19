<script setup lang="ts">
import { computed, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import {
  EVENT_TABS,
  externalEventDetailUrl,
  externalEventsListUrl,
  normalizeEventsRouteQuery,
} from "@/lib/events"

const route = useRoute()
const router = useRouter()
const listUrl = externalEventsListUrl()

const normalizedQuery = computed(() => normalizeEventsRouteQuery(route.query as Record<string, unknown>))
const eventId = computed(() => normalizedQuery.value.id ?? null)
const rawTab = route.query.tab
const tab = computed(() =>
  typeof rawTab === "string" && (EVENT_TABS as readonly string[]).includes(rawTab)
    ? rawTab
    : "overview",
)
const targetUrl = computed(() => externalEventDetailUrl(eventId.value, tab.value) ?? listUrl)

watch(
  [() => route.name, () => route.fullPath, () => route.query],
  () => {
    if (route.name !== "events") return
    const resolved = router.resolve({ name: "events", query: normalizedQuery.value })
    if (route.fullPath !== resolved.fullPath) {
      void router.replace({ name: "events", query: normalizedQuery.value })
    }
  },
  { immediate: true },
)
</script>

<template>
  <div>
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        事件雷达<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">EVENT RADAR</small>
      </h1>
    </div>
    <div class="border-t-2 border-navy pt-4">
      <template v-if="listUrl && targetUrl">
        <p class="text-muted">事件列表、日报、周报与原文证据继续由原公开事件入口提供。打开后将离开本站。</p>
        <a
          :href="targetUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="touch-target mt-3 inline-flex min-h-11 items-center rounded border border-rule bg-paper px-4 py-2 text-[15px] font-semibold text-ink hover:bg-soft"
          data-testid="external-events-link"
        >前往原公开事件入口 ↗<span class="sr-only">（外部站点，在新窗口打开）</span></a>
      </template>
      <template v-else>
        <p class="text-muted" data-testid="events-unconfigured">事件入口尚未配置。</p>
        <p class="mt-2 text-sm text-muted">本版没有可用的事件阅读地址，请返回首页继续阅读。</p>
        <RouterLink to="/" class="link touch-target mt-3 inline-flex min-h-11 items-center text-sm font-semibold">返回今日 →</RouterLink>
      </template>
    </div>
  </div>
</template>
