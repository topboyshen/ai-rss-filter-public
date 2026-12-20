<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue"
import { RouterLink, useRoute, useRouter } from "vue-router"
import MarketReactionPanel from "@/components/MarketReactionPanel.vue"
import OriginalAction from "@/components/OriginalAction.vue"
import { EventDetailLoader } from "@/composables/eventReader"
import { radarSource, useRadarList } from "@/composables/radarStore"
import { rememberFocus } from "@/composables/routeMemory"
import { EVENT_TAB_LABELS, isEventTab, type EventTab, type RadarEventSummary } from "@/api/radar"
import { formatCollectedTime, formatMonthDay, formatScore } from "@/lib/format"

const route = useRoute()
const router = useRouter()
const { events, loading: listLoading, failed: listFailed, ensureLoaded } = useRadarList()
const loader = new EventDetailLoader(radarSource())

const hasStocks = computed(() => route.query.stocks === "1")
const selectedId = computed(() =>
  typeof route.query.id === "string" && route.query.id.length > 0 ? route.query.id : null,
)
const activeTab = computed<EventTab>(() => (isEventTab(route.query.tab) ? route.query.tab : "overview"))
const visibleEvents = computed<RadarEventSummary[]>(() =>
  (events.value ?? []).filter((event) => !hasStocks.value || event.stock !== null),
)
const tabEntries = Object.entries(EVENT_TAB_LABELS) as Array<[EventTab, string]>
const radarMode = computed<"list" | "detail">(() => (selectedId.value ? "detail" : "list"))
const eventCountText = computed(() => {
  if (!events.value) return ""
  const date = events.value[0] ? formatMonthDay(events.value[0].collected_at) : ""
  return `${date}${date ? "　·　" : ""}${visibleEvents.value.length} 条事件`
})

function isDesktop(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(min-width: 1024px)").matches
    : false
}

function eventQuery(id: string | null, tab: EventTab, stocks: boolean): Record<string, string> {
  const query: Record<string, string> = {}
  if (stocks) query.stocks = "1"
  if (id) {
    query.id = id
    query.tab = tab
  }
  return query
}

function choiceLink(eventId: string): { path: string; query: Record<string, string> } {
  return { path: "/events", query: eventQuery(eventId, activeTab.value, hasStocks.value) }
}

function tabLink(tab: EventTab): { path: string; query: Record<string, string> } {
  return { path: "/events", query: eventQuery(selectedId.value, tab, hasStocks.value) }
}

function listLink(): { path: string; query: Record<string, string> } {
  return { path: "/events", query: hasStocks.value ? { stocks: "1" } : {} }
}

function normalizeQuery(): void {
  const allowed = ["id", "tab", "stocks"]
  const extraKeys = Object.keys(route.query).filter((key) => !allowed.includes(key))
  const rawTab = route.query.tab
  const invalidTab = rawTab !== undefined && !isEventTab(rawTab)
  const emptyId = route.query.id === ""
  const invalidStocks = route.query.stocks !== undefined && route.query.stocks !== "1"
  if (extraKeys.length > 0 || invalidTab || emptyId || invalidStocks) {
    void router.replace({ path: "/events", query: eventQuery(selectedId.value, activeTab.value, hasStocks.value) })
  }
}

function toggleStocks(): void {
  const nextStocks = !hasStocks.value
  let nextId = selectedId.value
  if (nextStocks && nextId) {
    const current = (events.value ?? []).find((item) => item.event_id === nextId)
    if (current && current.stock === null) nextId = null
  }
  void router.replace({ path: "/events", query: eventQuery(nextId, activeTab.value, nextStocks) })
}

const backInfo = ref<{ href: string; text: string; mode: "back" | "replace" }>({
  href: "/events",
  text: "返回事件列表",
  mode: "replace",
})

function computeBack(): void {
  const back = typeof window !== "undefined" ? (window.history.state as { back?: unknown } | null)?.back : null
  const listHref = router.resolve(listLink()).href
  if (typeof back === "string" && (back === "/news" || back.startsWith("/news?"))) {
    backInfo.value = { href: back, text: "返回快讯", mode: "back" }
    return
  }
  if (typeof back === "string" && (back === "/" || back.startsWith("/?"))) {
    backInfo.value = { href: back, text: "返回今日", mode: "back" }
    return
  }
  if (typeof back === "string" && back === listHref) {
    backInfo.value = { href: listHref, text: "返回事件列表", mode: "back" }
    return
  }
  backInfo.value = { href: listHref, text: "返回事件列表", mode: "replace" }
}

function goBack(): void {
  if (backInfo.value.mode === "back") router.back()
  else void router.replace(listLink())
}

watch(() => route.query, normalizeQuery, { immediate: true, deep: true })
watch(() => route.fullPath, computeBack, { immediate: true })

watch(
  [events, hasStocks, selectedId],
  () => {
    if (!events.value) return
    if (selectedId.value && hasStocks.value) {
      const current = events.value.find((item) => item.event_id === selectedId.value)
      if (current && current.stock === null) {
        void router.replace({ path: "/events", query: eventQuery(null, activeTab.value, true) })
        return
      }
    }
    if (!selectedId.value && isDesktop() && visibleEvents.value.length > 0) {
      void router.replace({
        path: "/events",
        query: eventQuery(visibleEvents.value[0]!.event_id, activeTab.value, hasStocks.value),
      })
    }
  },
  { immediate: true },
)

watch(
  selectedId,
  (id) => {
    if (id) void loader.load(id)
    else loader.clear()
  },
  { immediate: true },
)

function retryDetail(): void {
  if (selectedId.value) void loader.retry(selectedId.value)
}

function retryList(): void {
  void ensureLoaded(true)
}

onMounted(() => {
  void ensureLoaded()
})
</script>

<template>
  <div>
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        事件雷达<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">EVENT RADAR</small>
      </h1>
      <div class="w-full text-[13px] text-muted tabular lg:w-auto" data-testid="events-count">{{ eventCountText }}</div>
    </div>

    <div class="radar" :data-mode="radarMode">
      <section class="choices border-t-2 border-navy" aria-label="事件列表" data-testid="event-list">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-rule py-2">
          <h2 class="text-xl font-semibold tracking-[0.025em]">事件列表</h2>
          <button
            type="button"
            class="link touch-target text-sm font-semibold"
            data-testid="stocks-toggle"
            :aria-pressed="hasStocks"
            @click="toggleStocks"
          >{{ hasStocks ? "显示全部" : "仅看有相关股票" }}</button>
        </div>
        <p v-if="listLoading && !events" class="py-6 text-sm text-muted" role="status">正在读取事件列表…</p>
        <p v-else-if="listFailed" class="py-6 text-sm text-muted" role="status">
          事件列表暂不可用。
          <button type="button" class="link font-semibold" @click="retryList">重试</button>
        </p>
        <p v-else-if="visibleEvents.length === 0" class="py-6 text-sm text-muted" data-testid="events-empty">
          {{ hasStocks ? "当前没有带相关股票的事件。" : "本版暂无事件。" }}
        </p>
        <ul v-else class="m-0 list-none p-0">
          <li v-for="event in visibleEvents" :key="event.event_id" class="border-b border-rule">
            <RouterLink
              :id="`choice-${event.event_id}`"
              :to="choiceLink(event.event_id)"
              class="touch-target block px-2.5 py-3.5"
              :class="selectedId === event.event_id ? 'bg-soft shadow-[inset_3px_0_var(--navy)]' : ''"
              :aria-current="selectedId === event.event_id ? 'true' : undefined"
              :data-testid="`event-choice-${event.event_id}`"
              @click="rememberFocus(`choice-${event.event_id}`)"
            >
              <span class="block text-[15px] font-bold leading-snug hover:underline hover:underline-offset-4">{{ event.title }}</span>
              <span class="mt-1.5 block text-[13px] text-muted tabular">
                {{ formatCollectedTime(event.collected_at, null) }} 收录　·　{{ event.state }}<template v-if="event.stock">　·　{{ event.stock }}</template>
              </span>
            </RouterLink>
          </li>
        </ul>
      </section>

      <article class="detail-pane border-t-2 border-navy pb-4 pt-4" data-testid="event-detail">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-[13px] font-semibold tracking-[0.06em] text-accent">站内事件</span>
          <a
            id="event-back"
            :href="backInfo.href"
            class="link touch-target text-sm font-semibold"
            @click.prevent="goBack"
          >← {{ backInfo.text }}</a>
        </div>

        <p v-if="!selectedId" class="mt-4 text-sm text-muted">请选择一条事件查看详情。</p>
        <div v-else-if="loader.loading.value" class="py-8 text-sm text-muted" role="status" data-testid="detail-loading">
          正在读取事件详情…
        </div>
        <div v-else-if="loader.failed.value" class="py-8 text-sm text-muted" role="status" data-testid="detail-failed">
          事件详情暂不可用，请稍后重试。
          <button type="button" class="link font-semibold" @click="retryDetail">立即重试</button>
        </div>
        <div v-else-if="loader.notFound.value" class="py-8" data-testid="detail-not-found">
          <h2 class="font-serif text-2xl font-bold">未找到该事件</h2>
          <p class="mt-2 text-muted">链接中的事件不存在，或已不在本版事件列表中。</p>
          <RouterLink :to="listLink()" class="link touch-target mt-3 inline-flex min-h-11 items-center text-sm font-semibold">返回事件列表 →</RouterLink>
        </div>
        <template v-else-if="loader.detail.value">
          <div class="mt-3">
            <div class="text-[13px] font-semibold text-accent">{{ loader.detail.value.state }}　·　{{ loader.detail.value.topic }}</div>
            <h2 class="mt-2 font-serif text-[24px] font-bold leading-[1.45] lg:text-[32px]">{{ loader.detail.value.title }}</h2>
          </div>
          <div class="mt-3 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[13px] text-muted tabular">
            <span>{{ loader.detail.value.publisher }}</span>
            <span>阅读优先级 {{ formatScore(loader.detail.value.score) }}</span>
            <OriginalAction
              :title="loader.detail.value.original.title"
              :source="loader.detail.value.original.publisher"
              :url="loader.detail.value.original.url"
              :collected-at="loader.detail.value.original.collected_at"
              test-id="detail-original"
            />
          </div>
          <nav class="mt-3 flex gap-7 border-b border-rule" aria-label="事件详情标签">
            <RouterLink
              v-for="[tabKey, label] in tabEntries"
              :id="`tab-${tabKey}`"
              :key="tabKey"
              :to="tabLink(tabKey)"
              replace
              class="tab-link touch-target relative py-3 text-[14px] lg:text-[15px]"
              :class="activeTab === tabKey ? 'tab-current font-bold' : ''"
              :aria-current="activeTab === tabKey ? 'page' : undefined"
              :data-testid="`tab-link-${tabKey}`"
            >{{ label }}</RouterLink>
          </nav>
          <div class="pt-1" aria-live="polite">
            <div v-if="activeTab === 'overview'" data-testid="tab-overview">
              <h3 class="mt-5 text-lg font-semibold">已知进展</h3>
              <p class="mt-2 text-muted">{{ loader.detail.value.fact }}</p>
              <p v-if="loader.detail.value.stock" class="mt-2 text-[15px]">
                原文提及　<strong class="font-semibold">{{ loader.detail.value.stock }}</strong>
              </p>
              <h3 class="mt-5 text-lg font-semibold">证据时间线</h3>
              <ol class="m-0 mt-3 list-none border-l-2 border-rule p-0 pl-4">
                <li v-for="(evidence, index) in loader.detail.value.evidence" :key="index" class="py-2">
                  <div class="text-[13px] text-muted tabular">
                    {{ formatCollectedTime(evidence.collected_at, null) }} 收录　·　{{ evidence.kind === "prior" ? "早前进展" : evidence.publisher }}
                  </div>
                  <template v-if="evidence.kind === 'current'">
                    <OriginalAction
                      :title="loader.detail.value.original.title"
                      :source="evidence.publisher"
                      :url="loader.detail.value.original.url"
                      :collected-at="evidence.collected_at"
                      class="text-left text-[15px] font-semibold text-ink"
                      test-id="evidence-original"
                    >{{ evidence.title }} ↗</OriginalAction>
                  </template>
                  <template v-else>
                    <div class="text-[15px] font-medium">{{ evidence.title }}</div>
                    <p class="mt-1 text-sm text-muted">{{ evidence.note }}</p>
                  </template>
                </li>
              </ol>
            </div>
            <div v-else-if="activeTab === 'reaction'" data-testid="tab-reaction">
              <MarketReactionPanel :reaction="loader.detail.value.reaction" />
            </div>
            <div v-else data-testid="tab-similar">
              <template v-if="loader.detail.value.similar.items.length > 0">
                <div v-for="(item, index) in loader.detail.value.similar.items" :key="index">
                  <h3 class="mt-5 text-lg font-semibold">{{ item.title }}</h3>
                  <p class="mt-2 text-muted">{{ item.note }}</p>
                </div>
              </template>
              <template v-else>
                <h3 class="mt-5 text-lg font-semibold">暂无可比事件</h3>
                <p class="mt-2 text-muted">当前没有满足匹配条件的历史样本。</p>
              </template>
              <p class="mt-3 text-[13px] text-muted">{{ loader.detail.value.similar.disclaimer }}</p>
            </div>
          </div>
        </template>
        <p v-else class="mt-4 text-sm text-muted">请选择一条事件查看详情。</p>
      </article>
    </div>
  </div>
</template>

<style scoped>
.tab-link[aria-current="page"]::after,
.tab-link.tab-current::after {
  content: "";
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 3px;
  background: var(--navy);
}
</style>
