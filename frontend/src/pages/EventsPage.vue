<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue"
import { RouterLink, useRoute, useRouter } from "vue-router"
import OriginalAction from "@/components/OriginalAction.vue"
import {
  fetchRadarDetail,
  fetchRadarList,
  ReadingApiError,
  type DisclosureReview,
  type RadarDetail,
  type RadarEventSummary,
  type RadarOutcome,
  type RadarStockDetail,
} from "@/api/reading"
import {
  EVENT_TAB_LABELS,
  type EventTab,
  hasInvalidEventsQuery,
  isEventTab,
  normalizeEventsRouteQuery,
} from "@/lib/events"
import { rememberFocus } from "@/composables/routeMemory"
import { formatCollectedTime, formatPercent, formatScore } from "@/lib/format"

const route = useRoute()
const router = useRouter()

const review = ref<DisclosureReview | null>(null)
const listEvents = ref<RadarEventSummary[] | null>(null)
const loadedListKey = ref("")
const listLoading = ref(false)
const listError = ref<string | null>(null)
const nextCursor = ref<string | null>(null)
const hasMore = ref(false)
const cursorHistory = ref<string[]>([])

const detail = ref<RadarDetail | null>(null)
const detailLoading = ref(false)
const detailError = ref<string | null>(null)
const detailNotFound = ref(false)
const detailSeq = ref(0)
let listController: AbortController | null = null
let detailController: AbortController | null = null
let loadedDetailKey = ""

const canonicalQuery = computed(() => normalizeEventsRouteQuery(route.query as Record<string, unknown>))
const scope = computed<"all" | "mapped">(() => (canonicalQuery.value.scope === "mapped" ? "mapped" : "all"))
const hasStocks = computed(() => scope.value === "all" && canonicalQuery.value.stocks === "1")
const selectedId = computed(() => canonicalQuery.value.id ?? null)
const activeTab = computed<EventTab>(() => (isEventTab(canonicalQuery.value.tab) ? canonicalQuery.value.tab : "overview"))
const cursor = computed(() => (scope.value === "mapped" ? "" : canonicalQuery.value.cursor ?? ""))
const currentListKey = computed(() => `${scope.value}|${hasStocks.value ? "1" : "0"}|${cursor.value}`)
const visibleEvents = computed(() => listEvents.value ?? [])
const tabEntries = Object.entries(EVENT_TAB_LABELS) as Array<[EventTab, string]>
const radarMode = computed<"list" | "detail">(() => (selectedId.value ? "detail" : "list"))

const eventCountText = computed(() => {
  if (!listEvents.value) return ""
  const first = listEvents.value[0]
  const stamp = first?.radar_at ?? first?.occurred_at
  const date = stamp ? formatCollectedTime(stamp, null) + (first?.radar_at ? " 收录" : "") : ""
  return `${date}${date ? "　·　" : ""}${visibleEvents.value.length} 条事件`
})

const firstSource = computed(() => detail.value?.sources[0] ?? null)

function isDesktop(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(min-width: 1024px)").matches
    : false
}

function errorText(error: unknown): string {
  if (error instanceof ReadingApiError) {
    if (error.status === 429) return "请求较多，请稍后再试。"
    if (error.status === 503) return "事件服务暂不可用，请稍后再试。"
    if (error.status === 404) return "未找到该事件。"
  }
  return "事件数据读取失败，请稍后再试。"
}

function buildQuery(overrides: Record<string, string | undefined | null>): Record<string, string> {
  const query: Record<string, string> = {}
  const base: Record<string, string | undefined | null> = {
    scope: scope.value === "mapped" ? "mapped" : undefined,
    stocks: scope.value === "all" && hasStocks.value ? "1" : undefined,
    cursor: scope.value === "all" && cursor.value ? cursor.value : undefined,
    id: selectedId.value ?? undefined,
    tab: selectedId.value ? activeTab.value : undefined,
    ...overrides,
  }
  for (const [key, value] of Object.entries(base)) {
    if (typeof value === "string" && value.length > 0) query[key] = value
  }
  return query
}

function listLink(): { path: string; query: Record<string, string> } {
  return {
    path: "/events",
    query: buildQuery({ id: undefined, tab: undefined, cursor: undefined }),
  }
}

function choiceLink(eventId: string): { path: string; query: Record<string, string> } {
  const query = buildQuery({ id: eventId, tab: activeTab.value })
  return { path: "/events", query }
}

function tabLink(tab: EventTab): { path: string; query: Record<string, string> } {
  const query = buildQuery({ id: selectedId.value, tab, cursor: scope.value === "all" ? cursor.value : undefined })
  return { path: "/events", query }
}

function switchScope(next: "all" | "mapped"): { path: string; query: Record<string, string> } {
  return {
    path: "/events",
    query: next === "mapped" ? { scope: "mapped" } : {},
  }
}

function toggleStocks(): void {
  if (scope.value === "mapped") return
  let nextId = selectedId.value
  const nextStocks = !hasStocks.value
  if (nextStocks && nextId) {
    const current = loadedListKey.value === currentListKey.value
      ? listEvents.value?.find((item) => item.event_id === nextId)
      : undefined
    if (current && !current.has_stocks) nextId = null
  }
  void router.replace({
    path: "/events",
    query: buildQuery({ stocks: nextStocks ? "1" : undefined, id: nextId ?? undefined, tab: nextId ? activeTab.value : undefined, cursor: undefined }),
  })
}

function goNextPage(): void {
  if (!nextCursor.value) return
  cursorHistory.value.push(cursor.value)
  void router.replace({ path: "/events", query: buildQuery({ cursor: nextCursor.value }) })
}

function goPrevPage(): void {
  const previous = cursorHistory.value.pop() ?? ""
  void router.replace({ path: "/events", query: buildQuery({ cursor: previous || undefined }) })
}

const backInfo = ref<{ href: string; text: string; mode: "back" | "replace" }>({
  href: "/events",
  text: "返回事件列表",
  mode: "replace",
})

const listResolvedHref = computed(() => router.resolve(listLink()).fullPath)

function computeBack(): void {
  const back = typeof window !== "undefined" ? (window.history.state as { back?: unknown } | null)?.back : null
  const listHref = listResolvedHref.value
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

function goBack(event: MouseEvent): void {
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return
  event.preventDefault()
  if (backInfo.value.mode === "back") router.back()
  else void router.replace(listLink())
}

function normalizeRoute(): void {
  if (route.name !== "events") return
  const canonical = canonicalQuery.value
  const target: Record<string, string> = {}
  if (canonical.scope === "mapped") target.scope = "mapped"
  else if (canonical.stocks === "1" && scope.value === "all") target.stocks = "1"
  if (canonical.scope !== "mapped" && canonical.cursor) target.cursor = canonical.cursor
  if (canonical.id) {
    target.id = canonical.id
    if (canonical.tab) target.tab = canonical.tab
  }
  const current = route.query as Record<string, unknown>
  const same =
    !hasInvalidEventsQuery(current) &&
    Object.keys(current).length === Object.keys(target).length &&
    Object.entries(target).every(([key, value]) => current[key] === value)
  if (!same) void router.replace({ path: "/events", query: target })
}

async function loadList(): Promise<void> {
  listController?.abort()
  const controller = new AbortController()
  const requestedKey = currentListKey.value
  listController = controller
  listLoading.value = true
  listError.value = null
  try {
    const response =
      scope.value === "mapped"
        ? await fetchRadarList({ scope: "mapped", limit: 30, signal: controller.signal })
        : await fetchRadarList({
            scope: "all",
            hasStocks: hasStocks.value,
            cursor: cursor.value || undefined,
            limit: 30,
            signal: controller.signal,
          })
    if (controller.signal.aborted) return
    review.value = response.disclosure_review ?? null
    listEvents.value = response.events
    loadedListKey.value = requestedKey
    nextCursor.value = response.pagination.next_cursor ?? null
    hasMore.value = Boolean(response.pagination.has_more && response.pagination.next_cursor)
    if (scope.value === "all" && !cursor.value) cursorHistory.value = []
  } catch (error) {
    if (controller.signal.aborted) return
    loadedListKey.value = ""
    listEvents.value = listEvents.value ?? []
    listError.value = errorText(error)
  } finally {
    if (listController === controller) listLoading.value = false
  }
}

async function loadDetail(): Promise<void> {
  detailController?.abort()
  const seq = ++detailSeq.value
  const requestedId = selectedId.value
  const requestedTab = activeTab.value
  if (!requestedId) {
    loadedDetailKey = ""
    detail.value = null
    detailLoading.value = false
    detailError.value = null
    detailNotFound.value = false
    return
  }
  const detailKey = `${requestedId}|${requestedTab}`
  if (detail.value && loadedDetailKey === detailKey) {
    detailLoading.value = false
    detailError.value = null
    detailNotFound.value = false
    return
  }
  const controller = new AbortController()
  detailController = controller
  detailLoading.value = true
  detailError.value = null
  detailNotFound.value = false
  try {
    const response = await fetchRadarDetail({
      eventId: requestedId,
      tab: requestedTab,
      signal: controller.signal,
    })
    if (seq !== detailSeq.value || controller.signal.aborted) return
    if (!response.detail) {
      loadedDetailKey = ""
      detail.value = null
      detailNotFound.value = true
      return
    }
    detail.value = response.detail
    const canonical = response.detail.event.event_id || requestedId
    loadedDetailKey = `${canonical}|${requestedTab}`
    if (canonical !== requestedId) {
      void router.replace({
        path: "/events",
        query: buildQuery({ id: canonical, tab: requestedTab }),
      })
    }
  } catch (error) {
    if (seq !== detailSeq.value || controller.signal.aborted) return
    loadedDetailKey = ""
    detail.value = null
    if (error instanceof ReadingApiError && error.status === 404) detailNotFound.value = true
    else detailError.value = errorText(error)
  } finally {
    if (seq === detailSeq.value) detailLoading.value = false
  }
}

function retryList(): void {
  void loadList()
}

function retryDetail(): void {
  void loadDetail()
}

function formatValuePercent(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "—"
  return formatPercent(value * 100)
}

function formatRatioPercent(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "—"
  return formatPercent(value * 100)
}

function stockRelationSummary(stock: RadarStockDetail): string {
  if (!stock.relations.length) return "暂无关系明细"
  return stock.relations.map((relation) => relation.relation_label || relation.relation_type).join(" / ")
}

function outcomeTone(outcome: RadarOutcome): string {
  if (outcome.excess_return === null || outcome.excess_return === undefined) return ""
  return outcome.excess_return > 0 ? "text-up" : outcome.excess_return < 0 ? "text-down" : ""
}

function statusText(value: string): string {
  const labels: Record<string, string> = {
    complete_close_only: "收盘字段完整",
    complete_pending_materialization: "收盘字段完整，结果待物化",
    not_due: "尚未到期",
    missing_asset_close: "缺少个股/证券收盘价",
    missing_benchmark_close: "缺少沪深300收盘价",
    legacy_unknown: "旧记录状态未知",
    trading: "正常交易",
    suspended: "停牌",
    not_at_limit: "未收于涨跌停",
    closed_limit_up: "收于涨停价",
    closed_limit_down: "收于跌停价",
    unknown: "状态未知",
  }
  return labels[value] ?? (value || "状态未知")
}

watch(() => route.query, normalizeRoute, { immediate: true, deep: true })
watch(() => route.fullPath, computeBack, { immediate: true })
watch(
  [scope, hasStocks, cursor],
  () => {
    void loadList()
  },
  { immediate: true },
)
watch(
  [selectedId, activeTab],
  () => {
    void loadDetail()
  },
  { immediate: true },
)
watch(
  [currentListKey, loadedListKey, visibleEvents, selectedId, listLoading],
  () => {
    if (!listEvents.value || selectedId.value || listLoading.value) return
    if (loadedListKey.value !== currentListKey.value) return
    if (scope.value === "all" && isDesktop() && visibleEvents.value.length > 0) {
      void router.replace({
        path: "/events",
        query: buildQuery({ id: visibleEvents.value[0]!.event_id, tab: activeTab.value }),
      })
    }
  },
  { immediate: true },
)
watch(
  [currentListKey, loadedListKey, visibleEvents, selectedId, listLoading],
  () => {
    if (scope.value !== "all" || !hasStocks.value || !selectedId.value) return
    if (listLoading.value || loadedListKey.value !== currentListKey.value) return
    const current = visibleEvents.value.find((item) => item.event_id === selectedId.value)
    if (current && !current.has_stocks) {
      void router.replace({
        path: "/events",
        query: buildQuery({ id: undefined, tab: undefined }),
      })
    }
  },
  { immediate: true },
)

onUnmounted(() => {
  listController?.abort()
  detailController?.abort()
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

    <div class="mb-3 flex flex-wrap items-center gap-2 border-t-2 border-navy pt-3 text-[13px]">
      <RouterLink
        :to="switchScope('mapped')"
        class="touch-target inline-flex min-h-11 items-center rounded border px-3 py-1.5 font-semibold"
        :class="scope === 'mapped' ? 'border-navy bg-soft text-ink' : 'border-rule bg-paper text-muted'"
        data-testid="scope-mapped"
        replace
      >重点映射</RouterLink>
      <RouterLink
        :to="switchScope('all')"
        class="touch-target inline-flex min-h-11 items-center rounded border px-3 py-1.5 font-semibold"
        :class="scope === 'all' ? 'border-navy bg-soft text-ink' : 'border-rule bg-paper text-muted'"
        data-testid="scope-all"
        replace
      >全部事件</RouterLink>
      <span v-if="scope === 'mapped'" class="text-muted">优先级 ≥6 · 有相关个股 · 排除纯概念及海外无关消息 · 最多 30 条</span>
      <span v-else class="text-muted">稳定事件核心 · 支持分页与详情</span>
    </div>

    <details v-if="review && (review.items.length || review.partial)"
      :class="{ 'hidden lg:block': selectedId }"
      class="mb-3 border-t border-rule text-sm" data-testid="disclosure-review">
      <summary class="cursor-pointer py-3 font-semibold text-ink">
        深交所公告补读 · {{ review.items.length }} 份
        <span v-if="review.partial" class="text-accent">（核对未完成）</span>
      </summary>
      <p class="pb-2 text-xs leading-5 text-muted">
        {{ formatCollectedTime(new Date(review.checked * 1000).toISOString(), null) }} 核对。
        按公告日期列出近一周和提前披露的原文，独立于事件排名。{{ review.truncated ? "仅显示最近 200 份。" : "" }}
      </p>
      <ul class="max-h-[50vh] overflow-y-auto">
        <li v-for="item in review.items" :key="item.id" class="border-t border-rule">
          <a class="block break-words py-3 leading-6 text-ink hover:underline" rel="noopener noreferrer"
            target="_blank" :href="'https://www.szse.cn/disclosure/listed/bulletinDetail/index.html?' + encodeURIComponent(item.id)">
            <span class="mr-2 text-xs text-muted">{{ item.day }}</span>{{ item.title }}
          </a>
        </li>
      </ul>
    </details>

    <div class="radar" :data-mode="radarMode">
      <section class="choices border-t-2 border-navy" aria-label="事件列表" data-testid="event-list">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-rule py-2">
          <h2 class="text-xl font-semibold tracking-[0.025em]">{{ scope === "mapped" ? "重点映射" : "事件列表" }}</h2>
          <button
            v-if="scope === 'all'"
            type="button"
            class="link touch-target text-sm font-semibold"
            data-testid="stocks-toggle"
            :aria-pressed="hasStocks"
            @click="toggleStocks"
          >{{ hasStocks ? "显示全部" : "仅看有相关股票" }}</button>
        </div>
        <p v-if="listLoading && !listEvents" class="py-6 text-sm text-muted" role="status">正在读取事件列表…</p>
        <p v-else-if="listError" class="py-6 text-sm text-muted" role="status" data-testid="events-failed">
          {{ listError }}
          <button type="button" class="link font-semibold" @click="retryList">重试</button>
        </p>
        <p v-else-if="visibleEvents.length === 0" class="py-6 text-sm text-muted" data-testid="events-empty">
          {{ scope === "mapped" ? "当前没有符合条件的重点映射事件。" : hasStocks ? "当前没有带相关股票的事件。" : "本版暂无事件。" }}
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
                {{ event.occurred_at_label }}　·　{{ event.event_type }}　·　优先级 {{ formatScore(event.priority) }}<template v-if="event.stocks.length">　·　{{ event.stocks.map((s) => s.name).join("、") }}</template>
              </span>
            </RouterLink>
          </li>
        </ul>
        <div v-if="scope === 'all' && (cursor || nextCursor)" class="flex items-center justify-between gap-2 border-t border-rule py-3 text-sm">
          <button type="button" class="link touch-target font-semibold disabled:opacity-40" :disabled="!cursor" @click="goPrevPage">← 上一页</button>
          <button v-if="hasMore" type="button" class="link touch-target font-semibold" data-testid="events-next" @click="goNextPage">下一页 →</button>
        </div>
        <p v-if="scope === 'mapped'" class="py-3 text-[13px] text-muted" data-testid="mapped-note">
          旧事件书签固定进入本视图；若需完整列表、来源证据、市场反应与历史相似，请打开具体事件或切换到全部事件。
        </p>
      </section>

      <article class="detail-pane border-t-2 border-navy pb-4 pt-4" data-testid="event-detail">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-[13px] font-semibold tracking-[0.06em] text-accent">站内事件</span>
          <a
            id="event-back"
            :href="router.resolve(backInfo.href).href"
            class="link touch-target text-sm font-semibold"
            @click="goBack"
          >← {{ backInfo.text }}</a>
        </div>

        <p v-if="!selectedId" class="mt-4 text-sm text-muted" data-testid="detail-empty">请选择一条事件查看详情。</p>
        <div v-else-if="detailLoading" class="py-8 text-sm text-muted" role="status" data-testid="detail-loading">正在读取事件详情…</div>
        <div v-else-if="detailError" class="py-8 text-sm text-muted" role="status" data-testid="detail-failed">
          {{ detailError }}
          <button type="button" class="link font-semibold" @click="retryDetail">立即重试</button>
        </div>
        <div v-else-if="detailNotFound" class="py-8" data-testid="detail-not-found">
          <h2 class="font-serif text-2xl font-bold">未找到该事件</h2>
          <p class="mt-2 text-muted">链接中的事件不存在，或尚未公开/已不在当前事件核心中。</p>
          <RouterLink :to="listLink()" class="link touch-target mt-3 inline-flex min-h-11 items-center text-sm font-semibold">返回事件列表 →</RouterLink>
        </div>
        <template v-else-if="detail">
          <div class="mt-3">
            <div class="text-[13px] font-semibold text-accent">{{ detail.event.event_type }}　·　{{ detail.event.direction }}</div>
            <h2 class="mt-2 font-serif text-[24px] font-bold leading-[1.45] lg:text-[32px]">{{ detail.event.title }}</h2>
          </div>
          <div class="mt-3 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[13px] text-muted tabular">
            <span>{{ detail.sources[0]?.publisher ?? "来源待补充" }}</span>
            <span>阅读优先级 {{ formatScore(detail.event.priority) }}</span>
            <span>{{ detail.event.occurred_at_label }}{{ detail.event.radar_at ? "" : " 发生" }}</span>
            <span>证据来源 {{ detail.event.source_count }} 个</span>
            <OriginalAction
              v-if="firstSource?.url"
              :title="detail.event.title"
              :source="firstSource.publisher"
              :url="firstSource.url"
              :collected-at="firstSource.observed_at ?? ''"
              test-id="detail-original"
            >证据原文 ↗</OriginalAction>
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
              <p class="mt-2 text-muted">{{ detail.summary || "暂无公开摘要，请查看来源证据。" }}</p>

              <h3 class="mt-5 text-lg font-semibold">来源证据</h3>
              <p v-if="detail.sources.length === 0" class="mt-2 text-sm text-muted">暂无公开来源证据。</p>
              <ol v-else class="m-0 mt-3 list-none border-l-2 border-rule p-0 pl-4">
                <li v-for="(source, index) in detail.sources" :key="`${source.url}-${index}`" class="py-2.5">
                  <div class="text-[13px] text-muted tabular">
                    {{ source.publisher }} · {{ source.observed_at_label }} · {{ source.stance_label }}<template v-if="source.has_stance_conflict"> · 存在立场冲突</template>
                  </div>
                  <p class="mt-1 text-[15px] font-medium leading-snug">{{ source.claim_text || "来源标题待补充" }}</p>
                  <p v-if="source.excerpt" class="mt-1 text-sm text-muted">{{ source.excerpt }}</p>
                  <div class="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-muted">
                    <span>{{ source.announcement_at_label }}</span>
                    <a v-if="source.url" :href="source.url" target="_blank" rel="noopener noreferrer" class="link touch-target text-[13px] font-semibold">查看来源 ↗</a>
                  </div>
                </li>
              </ol>
              <p v-if="detail.sources_truncated" class="mt-1 text-[13px] text-muted">证据来源较多，当前仅显示最近和最相关的一部分。</p>

              <h3 class="mt-5 text-lg font-semibold">相关个股与映射</h3>
              <p v-if="detail.stocks.length === 0" class="mt-2 text-sm text-muted">暂无关联个股映射。</p>
              <div v-else class="mt-3 space-y-3">
                <section v-for="stock in detail.stocks" :key="`${stock.exchange}-${stock.ticker}-${stock.name}`" class="stock-card border-t border-rule pt-3">
                  <div class="flex flex-wrap items-baseline justify-between gap-2">
                    <h4 class="text-[16px] font-semibold">{{ stock.name }}<span v-if="stock.ticker" class="ml-2 text-[13px] font-normal text-muted tabular">{{ stock.exchange }} {{ stock.ticker }}</span></h4>
                    <span class="text-[13px] text-muted">{{ stockRelationSummary(stock) }}</span>
                  </div>
                  <p v-if="stock.industry" class="mt-1 text-[13px] text-muted">行业：{{ stock.industry }}</p>
                  <p v-if="stock.has_direction_conflict" class="mt-1 text-[13px] text-accent">该个股存在方向冲突映射，请结合来源证据判断。</p>
                  <ul class="m-0 mt-2 list-none space-y-2 p-0">
                    <li v-for="(relation, relIndex) in stock.relations" :key="relIndex" class="rounded border border-rule px-3 py-2 text-[13px]">
                      <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                        <span class="font-semibold">{{ relation.relation_label }}</span>
                        <span class="text-muted">{{ relation.direction || "方向未注明" }}</span>
                        <span v-if="relation.expected_gap !== null" class="text-muted tabular">预期差 {{ relation.expected_gap.toFixed(1) }}</span>
                        <span v-if="relation.confidence !== null" class="text-muted tabular">置信 {{ formatRatioPercent(relation.confidence) }}</span>
                        <span v-if="relation.name_evidence" class="text-muted">原文点名</span>
                      </div>
                      <ul v-if="relation.evidence.length" class="mt-1.5 list-none space-y-1 p-0 text-muted">
                        <li v-for="(evidence, evIndex) in relation.evidence" :key="evIndex">
                          {{ evidence.publisher }} · {{ evidence.observed_at_label }}：
                          <a v-if="evidence.url" :href="evidence.url" target="_blank" rel="noopener noreferrer" class="link">{{ evidence.claim_text || "来源证据" }} ↗</a>
                          <span v-else>{{ evidence.claim_text }}</span>
                        </li>
                      </ul>
                    </li>
                  </ul>
                </section>
              </div>
            </div>

            <div v-else-if="activeTab === 'reaction'" data-testid="tab-reaction">
              <h3 class="mt-5 text-lg font-semibold">市场反应</h3>
              <p v-if="detail.outcomes.length === 0" class="mt-2 text-muted" data-testid="reaction-empty">
                {{ detail.outcome_contract_note || "当前没有已物化的市场反应结果；观察窗口未结束或该事件未进入结果契约。" }}
                <span v-if="detail.outcome_contract_state" class="block text-[13px]">状态：{{ detail.outcome_contract_state }}</span>
              </p>
              <div v-else class="mt-3 space-y-2.5">
                <article v-for="(outcome, index) in detail.outcomes" :key="`${outcome.horizon}-${outcome.security.ticker}-${index}`" class="rounded border border-rule p-3 text-[13px]">
                  <div class="flex flex-wrap items-baseline justify-between gap-2">
                    <h4 class="text-[15px] font-semibold">{{ outcome.security.name }}<span class="ml-2 text-muted">{{ outcome.horizon }}</span></h4>
                    <span class="text-muted">{{ outcome.relation_type }} · {{ outcome.mapping_direction }}</span>
                  </div>
                  <div class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 tabular lg:grid-cols-4">
                    <span>毛收益 <b :class="outcomeTone(outcome)">{{ formatValuePercent(outcome.gross_return) }}</b></span>
                    <span>超额 <b :class="outcomeTone(outcome)">{{ formatValuePercent(outcome.excess_return) }}</b></span>
                    <span>基准 {{ formatValuePercent(outcome.benchmark_return) }}</span>
                    <span>方向命中 {{ outcome.direction_hit === null ? "—" : outcome.direction_hit ? "命中" : "未命中" }}</span>
                    <span>MFE {{ formatValuePercent(outcome.mfe) }}</span>
                    <span>MAE {{ formatValuePercent(outcome.mae) }}</span>
                    <span>样本 {{ outcome.sample_size }} · {{ outcome.independent_trading_days }} 日</span>
                    <span>数据质量 {{ formatRatioPercent(outcome.data_quality) }}</span>
                  </div>
                  <p class="mt-1.5 text-[13px] text-muted">
                    {{ statusText(outcome.data_status) }} · 可交易性 {{ statusText(outcome.tradability_status) }} · 涨跌停 {{ statusText(outcome.limit_status) }}
                    <template v-if="outcome.direction_hit_rate !== null"> · 历史命中率 {{ formatRatioPercent(outcome.direction_hit_rate) }}</template>
                    <template v-if="outcome.confidence_interval_low !== null && outcome.confidence_interval_high !== null"> · 95%区间 {{ formatRatioPercent(outcome.confidence_interval_low) }}–{{ formatRatioPercent(outcome.confidence_interval_high) }}</template>
                    <template v-if="!outcome.sample_sufficient"> · 样本待积累</template>
                  </p>
                </article>
                <p v-if="detail.outcomes_truncated" class="text-[13px] text-muted">结果较多，当前仅显示部分记录。</p>
              </div>
              <p class="mt-3 text-[13px] text-muted">市场表现是事后历史关联，不构成因果或收益承诺。</p>
            </div>

            <div v-else data-testid="tab-similar">
              <h3 class="mt-5 text-lg font-semibold">历史相似</h3>
              <template v-if="detail.similar.items.length > 0">
                <div v-for="item in detail.similar.items" :key="item.event_id" class="border-b border-rule py-3">
                  <RouterLink :to="{ path: '/events', query: buildQuery({ id: item.event_id, tab: 'overview' }) }" class="link text-[15px] font-semibold">{{ item.title }}</RouterLink>
                  <p class="mt-1 text-[13px] text-muted">{{ item.occurred_at_label }} · {{ item.event_type }} · {{ item.direction }} · 相似度 {{ formatRatioPercent(item.similarity) }}</p>
                  <p v-if="item.common_securities.length" class="mt-0.5 text-[13px] text-muted">共同证券：{{ item.common_securities.join("、") }}</p>
                </div>
              </template>
              <template v-else>
                <h4 class="mt-4 text-base font-semibold">暂无可比事件</h4>
                <p class="mt-1 text-muted">当前没有满足匹配条件的历史样本。</p>
              </template>
              <p class="mt-3 text-[13px] text-muted">{{ detail.similar.disclaimer }}<template v-if="detail.similar.truncated"> 相似事件较多，当前仅显示一部分。</template></p>
            </div>
          </div>
        </template>
      </article>
    </div>
  </div>
</template>

<style scoped>
.radar {
  display: grid;
  grid-template-columns: minmax(0, 35fr) minmax(0, 65fr);
  gap: 28px;
  align-items: start;
}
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
.stock-card:first-of-type { border-top: none; padding-top: 0; }
@media (max-width: 1023px) {
  .radar { grid-template-columns: minmax(0, 1fr); gap: 16px; }
  .radar[data-mode="list"] .detail-pane { display: none; }
  .radar[data-mode="detail"] .choices { display: none; }
}
</style>
