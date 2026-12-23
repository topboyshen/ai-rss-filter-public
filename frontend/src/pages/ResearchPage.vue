<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue"
import { RouterLink, useRoute, useRouter } from "vue-router"
import {
  fetchDailyReport,
  fetchWeeklyReport,
  ReadingApiError,
  type DailyReport,
  type ReportBlock,
  type ReportEntry,
  type WeeklyReport,
} from "@/api/reading"
import { eventDetailRoute } from "@/lib/events"
import { formatShortDateTime } from "@/lib/format"

const route = useRoute()
const router = useRouter()

const report = ref<DailyReport | WeeklyReport | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
let controller: AbortController | null = null
let seq = 0

const mode = computed<"daily" | "weekly">(() => {
  const raw = route.query.mode
  if (raw === "weekly") return "weekly"
  if (typeof route.query.week === "string" && route.query.week.length > 0 && raw !== "daily") return "weekly"
  return "daily"
})
const dateParam = computed(() => (typeof route.query.date === "string" ? route.query.date : ""))
const weekParam = computed(() => (typeof route.query.week === "string" ? route.query.week : ""))
const blockParam = computed(() => (typeof route.query.block === "string" ? route.query.block : ""))
const pageParam = computed(() => {
  const raw = route.query.page
  if (typeof raw === "string" && /^[1-9][0-9]*$/.test(raw)) return Number(raw)
  return 1
})

const isWeekly = computed(() => report.value?.report_type === "weekly")
const weeklyReport = computed<WeeklyReport | null>(() => (report.value?.report_type === "weekly" ? report.value : null))
const dailyReport = computed<DailyReport | null>(() => (report.value?.report_type === "daily" ? report.value : null))
const selectedBlock = computed<ReportBlock | null>(() => {
  if (!blockParam.value || !report.value) return null
  return report.value.blocks.find((block) => block.key === blockParam.value) ?? null
})
const visibleBlocks = computed<ReportBlock[]>(() => {
  if (!report.value) return []
  return selectedBlock.value ? [selectedBlock.value] : report.value.blocks
})
const periodValue = computed(() => (isWeekly.value ? weeklyReport.value?.week ?? weekParam.value : dailyReport.value?.date ?? dateParam.value))
const minPeriod = computed(() => (isWeekly.value ? weeklyReport.value?.min_week ?? "" : dailyReport.value?.min_date ?? ""))
const maxPeriod = computed(() => (isWeekly.value ? weeklyReport.value?.max_week ?? "" : dailyReport.value?.max_date ?? ""))
const prevPeriod = computed(() => (isWeekly.value ? weeklyReport.value?.prev_week ?? "" : dailyReport.value?.prev_date ?? ""))
const nextPeriod = computed(() => (isWeekly.value ? weeklyReport.value?.next_week ?? "" : dailyReport.value?.next_date ?? ""))

function cleanQuery(patch: Record<string, string | undefined>): Record<string, string> {
  const query: Record<string, string> = {}
  const next: Record<string, string | undefined> = {
    mode: mode.value === "weekly" ? "weekly" : undefined,
    date: dateParam.value || undefined,
    week: weekParam.value || undefined,
    block: blockParam.value || undefined,
    page: blockParam.value && pageParam.value > 1 ? String(pageParam.value) : undefined,
    ...patch,
  }
  for (const [key, value] of Object.entries(next)) {
    if (typeof value === "string" && value.length > 0) query[key] = value
  }
  return query
}

function normalizeQuery(): void {
  if (route.name !== "research") return
  const allowed = new Set(["mode", "date", "week", "block", "page"])
  const hasUnknown = Object.keys(route.query).some((key) => !allowed.has(key))
  if (!hasUnknown) return
  const query = cleanQuery({})
  void router.replace({ path: "/research", query })
}

function switchMode(next: "daily" | "weekly"): void {
  void router.replace({
    path: "/research",
    query: next === "weekly" ? { mode: "weekly" } : {},
  })
}

function changePeriod(event: Event): void {
  const value = (event.target as HTMLInputElement).value
  if (!value) return
  void router.replace({
    path: "/research",
    query: cleanQuery(isWeekly.value ? { week: value, date: undefined, block: undefined, page: undefined } : { date: value, week: undefined, block: undefined, page: undefined }),
  })
}

function goPeriod(target: string): void {
  if (!target) return
  void router.replace({
    path: "/research",
    query: cleanQuery(isWeekly.value ? { week: target, block: undefined, page: undefined } : { date: target, block: undefined, page: undefined }),
  })
}

function openBlock(key: string, page = 1): void {
  void router.replace({
    path: "/research",
    query: cleanQuery({ block: key, page: page > 1 ? String(page) : undefined }),
  })
}

function changeBlockPage(key: string, page: number): void {
  if (page < 1) return
  void router.replace({
    path: "/research",
    query: cleanQuery({ block: key, page: page > 1 ? String(page) : undefined }),
  })
}

function closeBlock(): void {
  void router.replace({ path: "/research", query: cleanQuery({ block: undefined, page: undefined }) })
}

function errorText(value: unknown): string {
  if (value instanceof ReadingApiError) {
    if (value.status === 400) return "日期、周、分块或页码参数无效，请调整筛选条件。"
    if (value.status === 429) return "查询较多，请稍后再试。"
    if (value.status === 503) return "报告服务暂不可用，请稍后重试。"
  }
  return "报告读取失败，请稍后重试。"
}

async function loadReport(): Promise<void> {
  controller?.abort()
  const current = ++seq
  const own = new AbortController()
  controller = own
  loading.value = true
  error.value = null
  try {
    const result =
      mode.value === "weekly"
        ? await fetchWeeklyReport({
            week: weekParam.value || undefined,
            block: blockParam.value || undefined,
            page: blockParam.value ? pageParam.value : undefined,
            signal: own.signal,
          })
        : await fetchDailyReport({
            date: dateParam.value || undefined,
            block: blockParam.value || undefined,
            page: blockParam.value ? pageParam.value : undefined,
            signal: own.signal,
          })
    if (current !== seq || own.signal.aborted) return
    report.value = result
  } catch (value) {
    if (current !== seq || own.signal.aborted) return
    error.value = errorText(value)
    report.value = null
  } finally {
    if (current === seq) loading.value = false
  }
}

function retry(): void {
  void loadReport()
}

function sourceLink(url: string): string | null {
  if (!url) return null
  try {
    const parsed = new URL(url)
    if ((parsed.protocol === "http:" || parsed.protocol === "https:") && !parsed.username && !parsed.password) return url
  } catch {
    return null
  }
  return null
}

function entryRoute(entry: ReportEntry): { path: string; query: Record<string, string> } | null {
  return eventDetailRoute(entry.event_id, "overview")
}

watch(() => route.query, normalizeQuery, { immediate: true, deep: true })
watch([mode, dateParam, weekParam, blockParam, pageParam], () => {
  void loadReport()
}, { immediate: true })
onUnmounted(() => controller?.abort())
</script>

<template>
  <div class="pb-6">
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        研究<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">RESEARCH</small>
      </h1>
      <div class="flex flex-wrap items-center gap-2 text-[13px]">
        <button
          type="button"
          class="touch-target min-h-11 rounded border px-3 py-1.5 font-semibold"
          :class="mode === 'daily' ? 'border-navy bg-soft text-ink' : 'border-rule bg-paper text-muted'"
          data-testid="research-daily"
          @click="switchMode('daily')"
        >日报</button>
        <button
          type="button"
          class="touch-target min-h-11 rounded border px-3 py-1.5 font-semibold"
          :class="mode === 'weekly' ? 'border-navy bg-soft text-ink' : 'border-rule bg-paper text-muted'"
          data-testid="research-weekly"
          @click="switchMode('weekly')"
        >周报</button>
      </div>
    </div>

    <form class="flex flex-wrap items-end gap-3 border-t-2 border-navy py-4" @submit.prevent>
      <label class="grid gap-1 text-[13px] text-muted">
        {{ isWeekly || mode === "weekly" ? "周（周一）" : "日期" }}
        <input
          type="date"
          class="min-h-11 rounded border border-rule bg-paper px-3 py-2 text-base text-ink tabular"
          :value="periodValue"
          :min="minPeriod || undefined"
          :max="maxPeriod || undefined"
          :data-testid="mode === 'weekly' ? 'research-week' : 'research-date'"
          @change="changePeriod"
        >
      </label>
      <div class="flex flex-wrap gap-2">
        <button type="button" class="touch-target min-h-11 rounded border border-rule bg-paper px-3 py-1.5 text-sm disabled:opacity-40" :disabled="!prevPeriod" data-testid="research-prev" @click="goPeriod(prevPeriod)">← 上一{{ isWeekly || mode === 'weekly' ? '周' : '日' }}</button>
        <button type="button" class="touch-target min-h-11 rounded border border-rule bg-paper px-3 py-1.5 text-sm disabled:opacity-40" :disabled="!nextPeriod" data-testid="research-next" @click="goPeriod(nextPeriod)">下一{{ isWeekly || mode === 'weekly' ? '周' : '日' }} →</button>
      </div>
      <button v-if="blockParam" type="button" class="link touch-target min-h-11 text-sm font-semibold" @click="closeBlock">返回全部分块</button>
    </form>

    <p v-if="loading && !report" class="border-t border-rule py-8 text-sm text-muted" role="status" data-testid="research-loading">正在读取研究报告…</p>
    <div v-else-if="error" class="border-t border-rule py-8 text-sm text-muted" role="status" data-testid="research-error">
      {{ error }}
      <button type="button" class="link font-semibold" @click="retry">立即重试</button>
      <RouterLink to="/research" class="link ml-3 font-semibold">重置筛选</RouterLink>
    </div>
    <template v-else-if="report">
      <div v-if="report.data_state !== 'ok' || report.freshness.stale || report.partial" class="my-3 border-l-[3px] border-accent bg-alert px-4 py-3 text-sm" data-testid="research-state">
        <p class="font-semibold">{{ report.data_state_label || "该报告数据状态需注意" }}</p>
        <p class="mt-1 text-[13px] text-muted">
          {{ report.freshness.latest_label }}<template v-if="report.freshness.age_label"> · {{ report.freshness.age_label }}</template>
          <template v-if="report.partial"> · 当前周期尚未结束</template>
        </p>
      </div>
      <div class="border-t border-rule py-3 text-[13px] text-muted">
        <p data-testid="research-cutoff">{{ report.cutoff_label }} · {{ report.generated_at_label }}</p>
        <p v-if="report.historical_note" class="mt-1">{{ report.historical_note }}</p>
        <p class="mt-1">
          证据 {{ report.evidence_count }} 条 · 事件组 {{ report.event_group_count }} 个 · 合并重复组 {{ report.duplicate_groups_folded }} · 重复事件 {{ report.repeat_event_count }}
          <template v-if="report.display_min_priority !== null"> · 展示优先级 ≥ {{ report.display_min_priority }}</template>
        </p>
        <details class="mt-2">
          <summary class="cursor-pointer">样本口径与说明</summary>
          <p class="mt-1">{{ report.coverage_label }}</p>
          <ul class="mt-1 list-disc pl-5">
            <li v-for="(note, index) in report.notes" :key="index">{{ note }}</li>
          </ul>
        </details>
      </div>

      <template v-if="weeklyReport">
        <section v-if="weeklyReport.coverage_days.length" class="mb-3 rounded border border-rule p-3 text-[13px]" data-testid="weekly-coverage">
          <h2 class="text-base font-semibold">逐日覆盖</h2>
          <div class="mt-2 flex flex-wrap gap-2">
            <span
              v-for="day in weeklyReport.coverage_days"
              :key="day.date"
              class="rounded border px-2 py-1 tabular"
              :class="day.has_evidence ? 'border-rule bg-paper text-ink' : 'border-accent text-accent'"
            >{{ day.date }} · {{ day.has_evidence ? `${day.evidence_count ?? "有"} 条` : day.partial ? "进行中" : "无公开入库" }}</span>
          </div>
        </section>
        <section v-if="weeklyReport.highlights.length" class="mb-4" data-testid="weekly-highlights">
          <h2 class="border-t-2 border-navy pt-3 text-lg font-semibold">{{ weeklyReport.highlights_label || "本周关注条目" }}</h2>
          <ul class="m-0 mt-2 list-none space-y-2 p-0">
            <li v-for="highlight in weeklyReport.highlights" :key="`highlight-${highlight.event_id}`" class="border-b border-rule pb-2">
              <RouterLink v-if="entryRoute(highlight)" :to="entryRoute(highlight)!" class="link text-[15px] font-semibold">{{ highlight.title }}</RouterLink>
              <span v-else class="text-[15px] font-semibold">{{ highlight.title }}</span>
              <p class="mt-1 text-[13px] text-muted">{{ highlight.block }} · 优先级 {{ highlight.priority_label }}</p>
            </li>
          </ul>
        </section>
      </template>

      <p v-if="report.pagination_notice" class="mb-3 text-[13px] text-muted">{{ report.pagination_notice }}</p>

      <section v-for="block in visibleBlocks" :key="block.key" class="mb-5 border-t-2 border-navy pt-3" :data-testid="`block-${block.key}`">
        <div class="flex flex-wrap items-baseline justify-between gap-2">
          <h2 class="text-xl font-semibold">{{ block.label }}</h2>
          <span class="text-[13px] text-muted tabular">入选 {{ block.total }} 条<template v-if="block.hidden_low_priority"> · 低优先级隐藏 {{ block.hidden_low_priority }}</template></span>
        </div>
        <p v-if="block.entries.length === 0" class="py-4 text-sm text-muted" data-testid="research-block-empty">{{ block.empty_label || "本板块暂无条目。" }}</p>
        <div v-else class="mt-2 divide-y divide-rule">
          <article v-for="entry in block.entries" :key="`${block.key}-${entry.event_id}`" class="py-3">
            <div class="flex flex-wrap items-baseline justify-between gap-2">
              <RouterLink
                v-if="entryRoute(entry)"
                :to="entryRoute(entry)!"
                class="link text-[16px] font-semibold leading-snug lg:text-[17px]"
              >{{ entry.title }}</RouterLink>
              <span v-else class="text-[16px] font-semibold leading-snug">{{ entry.title }}</span>
              <span class="text-[13px] text-muted tabular">{{ entry.event_type }} · 优先级 {{ entry.priority_label }}</span>
            </div>
            <p class="mt-2 text-[15px] leading-relaxed">{{ entry.change }}</p>
            <p v-if="entry.previous" class="mt-1 text-[13px] text-muted">此前：{{ entry.previous.time_label }} · {{ entry.previous.claim_text }}</p>
            <p v-if="entry.earliest" class="mt-1 text-[13px] text-muted">最早：{{ entry.earliest.time_label }} · {{ entry.earliest.claim_text }}</p>
            <p v-if="entry.companies.length" class="mt-1 text-[13px] text-muted">原文提及公司：{{ entry.companies.join("、") }}<template v-if="entry.rule_association_count"> · 另有规则关联 {{ entry.rule_association_count }} 项</template></p>
            <p v-if="entry.next_check" class="mt-1 text-[13px] text-muted">后续核对：{{ entry.next_check }}</p>
            <ul v-if="entry.uncertainties.length" class="mt-1 list-disc pl-5 text-[13px] text-muted">
              <li v-for="(uncertainty, index) in entry.uncertainties" :key="index">{{ uncertainty }}</li>
            </ul>
            <ul v-if="entry.sources.length" class="mt-2 list-none space-y-1.5 border-l-2 border-rule pl-3">
              <li v-for="(source, index) in entry.sources" :key="`${source.url}-${index}`" class="text-[13px]">
                <div class="text-muted">{{ source.publisher }} · {{ source.published_label }} · {{ source.observed_label }}</div>
                <a v-if="sourceLink(source.url)" :href="sourceLink(source.url)!" target="_blank" rel="noopener noreferrer" class="link text-[14px] font-medium">{{ source.claim_text }} ↗</a>
                <span v-else class="text-[14px] font-medium">{{ source.claim_text }}</span>
                <p v-if="source.same_link_previous" class="mt-0.5 text-muted">同链接此前标题：{{ source.same_link_previous }}</p>
              </li>
            </ul>
            <p v-if="entry.sources_more" class="mt-1 text-[13px] text-muted">另有 {{ entry.sources_more }} 个来源未展开。</p>
            <p class="mt-1 text-[13px] text-muted tabular">
              报告数 {{ entry.report_count }} · 合并事件组 {{ entry.merged_group_count }}<template v-if="entry.latest_at"> · 最晚入库 {{ formatShortDateTime(entry.latest_at) }}</template>
            </p>
          </article>
        </div>
        <div v-if="blockParam === block.key && block.pagination.page_count > 1" class="mt-2 flex items-center justify-between gap-2 text-sm">
          <button type="button" class="link touch-target font-semibold disabled:opacity-40" :disabled="block.pagination.page <= 1" @click="changeBlockPage(block.key, block.pagination.page - 1)">← 上一页</button>
          <span class="text-muted tabular">第 {{ block.pagination.page }} / {{ block.pagination.page_count }} 页</span>
          <button type="button" class="link touch-target font-semibold disabled:opacity-40" :disabled="block.pagination.page >= block.pagination.page_count" @click="changeBlockPage(block.key, block.pagination.page + 1)">下一页 →</button>
        </div>
        <button
          v-else-if="!blockParam && (block.total > block.entries.length || block.hidden_overflow > 0 || block.pagination.page_count > 1)"
          type="button"
          class="link touch-target mt-2 min-h-11 text-sm font-semibold"
          :data-testid="`block-more-${block.key}`"
          @click="openBlock(block.key, 1)"
        >查看更多（{{ block.total }} 条）→</button>
      </section>
    </template>
    <p v-else class="border-t border-rule py-8 text-sm text-muted">报告暂不可用。</p>
    <p class="mt-4 border-t border-rule pt-3 text-[13px] text-muted">
      今日简报仍位于<RouterLink to="/" class="link font-semibold">首页</RouterLink>；独立 Today 与原事件精选保留各自原有入口，不在本报告页混用。
    </p>
  </div>
</template>
