<script setup lang="ts">
import { computed, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import FeedNotices from "@/components/FeedNotices.vue"
import InitialState from "@/components/InitialState.vue"
import NewsRow from "@/components/NewsRow.vue"
import { useHomeFeed } from "@/composables/homeFeed"
import type { NewsItem } from "@/api/types"
import {
  SCORE_OPTIONS,
  describeFilterRange,
  filterNews,
  filterToQuery,
  needsNewsQueryRewrite,
  normalizeNewsFilter,
  parseNewsQuery,
  sanitizeNewsQuery,
  sourcesOf,
  type NewsFilter,
  type NewsSort,
} from "@/lib/newsFilter"
import { formatEditionStamp } from "@/lib/format"
import { hasStaleModule, newsRowKeys, statusLabel } from "@/lib/status"

const route = useRoute()
const router = useRouter()
const feed = useHomeFeed()
const state = feed.state

const response = computed(() => state.snapshot?.response ?? null)
const asOf = computed(() => response.value?.as_of ?? null)
const stale = computed(() => (response.value ? hasStaleModule(response.value) : false))
const stamp = computed(() => {
  if (!asOf.value || !response.value) return ""
  const label = statusLabel(response.value, state.progress)
  return `${formatEditionStamp(asOf.value)}${label ? ` · ${label}` : ""}`
})

const newsModule = computed(() => response.value?.modules.news ?? null)
const newsUsable = computed(() => Boolean(newsModule.value && newsModule.value.data !== null))
const items = computed<NewsItem[]>(() => (newsModule.value?.data ? newsModule.value.data.items : []))
const sources = computed(() => sourcesOf(items.value))
const filter = computed<NewsFilter>(() => {
  const parsed = parseNewsQuery(route.query as Record<string, unknown>)
  // Before the first snapshot arrives there are no known sources yet; keep the
  // parsed URL values so a shared filtered link is not stripped while loading.
  if (!state.snapshot) return parsed
  return normalizeNewsFilter(parsed, items.value)
})
const matched = computed(() => filterNews(items.value, filter.value))
const rowKeys = computed(() => newsRowKeys(matched.value))
const rangeText = computed(() => describeFilterRange(filter.value))
const hasFilter = computed(() => Boolean(filter.value.source || filter.value.score || filter.value.sort))

function canonicalQueryString(query: Record<string, unknown>): string {
  const params = new URLSearchParams()
  for (const key of Object.keys(query).sort()) {
    const value = query[key]
    if (typeof value === "string" && value.length > 0) params.set(key, value)
  }
  return params.toString()
}

watch(
  [() => route.path, () => route.query, items, () => state.snapshot],
  () => {
    if (route.name !== "news") return
    const raw = route.query as Record<string, unknown>
    if (needsNewsQueryRewrite(raw)) {
      void router.replace({ name: "news", query: filterToQuery(sanitizeNewsQuery(raw)) })
      return
    }
    if (route.path !== "/news") {
      void router.replace({
        name: "news",
        query: filterToQuery(state.snapshot ? filter.value : parseNewsQuery(raw)),
      })
      return
    }
    if (!state.snapshot) return
    const canonical = filterToQuery(filter.value)
    if (canonicalQueryString(raw) !== canonicalQueryString(canonical)) {
      void router.replace({ name: "news", query: canonical })
    }
  },
  { immediate: true },
)

function updateFilter(patch: { source?: string; score?: string; sort?: NewsSort }): void {
  const next = normalizeNewsFilter({ ...filter.value, ...patch }, items.value)
  void router.replace({ path: "/news", query: filterToQuery(next) })
}

function onSelect(key: "source" | "score" | "sort", event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (key === "sort") updateFilter({ sort: value === "time" ? "time" : "" })
  else updateFilter({ [key]: value })
}

function clearFilters(): void {
  void router.replace({ path: "/news", query: {} })
}
</script>

<template>
  <InitialState v-if="!state.snapshot" />
  <div v-else-if="response">
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        本版快讯<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">NEWSWIRE</small>
      </h1>
      <div class="w-full text-[13px] text-muted tabular lg:w-auto" data-testid="edition-stamp">{{ stamp }}</div>
    </div>
    <FeedNotices />

    <template v-if="newsModule && newsUsable">
      <div class="flex flex-wrap items-end gap-x-4 gap-y-2.5 border-t-2 border-navy py-4">
        <label class="grid min-w-0 flex-1 basis-[100px] gap-1 text-[13px] text-muted lg:flex-none lg:basis-auto">
          来源
          <select
            id="filter-source"
            :value="filter.source"
            data-filter="source"
            class="filter-select min-h-11 w-full rounded border border-rule bg-paper px-3 py-2 text-base text-ink lg:text-[15px]"
            @change="onSelect('source', $event)"
          >
            <option value="">全部来源</option>
            <option v-for="source in sources" :key="source" :value="source">{{ source }}</option>
          </select>
        </label>
        <label class="grid min-w-0 flex-1 basis-[100px] gap-1 text-[13px] text-muted lg:flex-none lg:basis-auto">
          最低分
          <select
            id="filter-score"
            :value="filter.score"
            data-filter="score"
            class="filter-select min-h-11 w-full rounded border border-rule bg-paper px-3 py-2 text-base text-ink lg:text-[15px]"
            @change="onSelect('score', $event)"
          >
            <option value="">不限</option>
            <option v-for="score in SCORE_OPTIONS" :key="score" :value="score">{{ score }} 分</option>
          </select>
        </label>
        <label class="grid min-w-0 flex-1 basis-[100px] gap-1 text-[13px] text-muted lg:flex-none lg:basis-auto">
          排序
          <select
            id="filter-sort"
            :value="filter.sort"
            data-filter="sort"
            class="filter-select min-h-11 w-full rounded border border-rule bg-paper px-3 py-2 text-base text-ink lg:text-[15px]"
            @change="onSelect('sort', $event)"
          >
            <option value="">默认顺序</option>
            <option value="time">按收录时间</option>
          </select>
        </label>
        <RouterLink
          to="/news"
          class="touch-target inline-flex min-h-11 items-center justify-center rounded border border-rule bg-paper px-3 py-2 text-[15px] hover:bg-soft"
          data-testid="clear-filters"
        >清空筛选</RouterLink>
        <div class="w-full text-[13px] text-muted tabular lg:ml-auto lg:w-auto lg:text-right" aria-live="polite">
          <div data-testid="filter-counts">本版入选 {{ items.length }} 条　·　匹配 {{ matched.length }} 条</div>
          <div class="mt-0.5" data-testid="filter-range">范围：{{ rangeText }}</div>
        </div>
      </div>

      <div class="min-h-[250px] border-t border-rule">
        <div v-if="matched.length === 0" class="py-10 text-center" data-testid="news-empty">
          <h3 class="text-lg font-semibold">{{ items.length === 0 ? "本版暂无符合条件的快讯" : "本版没有符合这些条件的快讯" }}</h3>
          <p class="mt-2 text-muted">{{ items.length === 0 ? "等待下次更新后再查看。" : "可降低最低分或切换来源。" }}</p>
          <button
            v-if="hasFilter"
            type="button"
            class="link touch-target mt-3 text-sm font-semibold"
            data-testid="empty-clear"
            @click="clearFilters"
          >清空筛选</button>
        </div>
        <template v-else>
          <NewsRow
            v-for="(item, index) in matched"
            :key="rowKeys[index].story"
            :row-key="rowKeys[index]"
            :item="item"
            :reference-iso="asOf"
            :index="index"
            :force-date="stale"
          />
        </template>
      </div>
    </template>
    <p v-else-if="newsModule" class="border-t-2 border-navy py-6 text-sm text-muted" data-testid="news-unavailable">
      新闻暂不可用，请稍后重试。
    </p>
  </div>
</template>
