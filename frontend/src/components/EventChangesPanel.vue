<script setup lang="ts">
import { computed } from "vue"
import type { EventChangeItem, EventChangesData, HomeModule } from "@/api/types"
import OriginalAction from "./OriginalAction.vue"
import { changeBlockLabel } from "@/lib/status"
import { formatMonthDay, formatReportDate, formatShortDateTime } from "@/lib/format"
import { rememberFocus } from "@/composables/routeMemory"
import { useHomeFeed } from "@/composables/homeFeed"
import { MOCK_MODE } from "@/lib/config"
import { externalEventDetailUrl } from "@/lib/events"

const props = defineProps<{ module: HomeModule<EventChangesData> }>()

const feed = useHomeFeed()
const data = computed(() => props.module.data)
const items = computed(() => (data.value ? [...data.value.highlights, ...data.value.corrections] : []))
const stateLabel = computed(() => {
  if (!data.value || data.value.data_state === "ok") return ""
  return data.value.data_state_label || "证据不足：当前数据状态未知，不代表没有发生事件。"
})
const staleWithoutStateIssue = computed(
  () =>
    Boolean(data.value) &&
    data.value?.data_state === "ok" &&
    (data.value?.stale === true || props.module.state === "stale"),
)
const judgeable = computed(
  () =>
    Boolean(data.value) &&
    data.value?.data_state === "ok" &&
    !staleWithoutStateIssue.value &&
    props.module.state === "ready",
)
const emptyLabel = computed(() =>
  judgeable.value
    ? "暂无达到首页展示门槛的事件变化，更多内容见日报"
    : "证据不足，暂无法判断当前事件变化；不代表没有发生。",
)

function primarySource(item: EventChangeItem) {
  return item.sources[0] ?? null
}

function sourceTimeLabel(item: EventChangeItem): string {
  const observed = item.sources[0]?.observed_at
  return observed ? formatShortDateTime(observed) : "入库时间未知"
}

function retry(): void {
  void feed.retryNow()
}
</script>

<template>
  <section class="home-changes border-t-2 border-navy pb-2 pt-2" aria-labelledby="changes-heading" data-testid="event-changes">
    <div class="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule pb-2">
      <h2 id="changes-heading" class="text-xl font-semibold tracking-[0.025em]">事件变化</h2>
      <span v-if="data" class="text-[13px] text-muted tabular">{{ formatReportDate(data.report_date) }}</span>
    </div>
    <template v-if="!data">
      <p class="py-3 text-sm text-muted" data-testid="changes-unavailable">事件变化暂不可用。新闻与简报仍可阅读。</p>
      <button type="button" class="link touch-target pb-2 text-sm font-semibold" @click="retry">立即重试</button>
    </template>
    <template v-else>
      <p v-if="module.state === 'unavailable'" class="py-2 text-sm text-muted" data-testid="changes-retained">
        事件变化当前不可用，以下为本地留存内容（上次可核实 {{ formatShortDateTime(module.generated_at) }}）。
      </p>
      <p class="pt-2 text-[13px] text-muted tabular">
        周 {{ formatMonthDay(data.week) }} · 截至 {{ formatShortDateTime(data.cutoff) }}
      </p>
      <p v-if="stateLabel" class="py-2 text-sm text-muted" data-testid="changes-state">{{ stateLabel }}</p>
      <p v-else-if="staleWithoutStateIssue" class="py-2 text-sm text-muted" data-testid="changes-stale">
        事件数据可能已过期，当前状态未知。
      </p>
      <p v-if="items.length === 0" class="py-3 text-sm text-muted" data-testid="changes-empty">{{ emptyLabel }}</p>
      <ul v-else class="m-0 list-none p-0">
        <li
          v-for="(item, index) in items"
          :key="`${item.block}-${item.event_id ?? index}`"
          class="border-t border-rule py-3"
        >
          <div class="grid grid-cols-[auto_1fr] gap-3">
            <span class="whitespace-nowrap text-[13px] font-semibold leading-[1.9] text-accent">{{ changeBlockLabel(item) }}</span>
            <div class="min-w-0">
              <RouterLink
                v-if="MOCK_MODE && item.event_id"
                :id="`change-link-${item.event_id}`"
                :to="{ path: '/events', query: { id: item.event_id, tab: 'overview' } }"
                class="link touch-target text-[15px] font-medium"
                @click="rememberFocus(`change-link-${item.event_id}`)"
              >{{ item.title }}</RouterLink>
              <a
                v-else-if="externalEventDetailUrl(item.event_id)"
                :id="`change-link-${item.event_id}`"
                :href="externalEventDetailUrl(item.event_id) ?? undefined"
                target="_blank"
                rel="noopener noreferrer"
                class="link touch-target text-[15px] font-medium"
              >{{ item.title }} ↗</a>
              <span v-else class="text-[15px] font-medium">{{ item.title }}</span>
              <p v-if="item.background_note" class="mt-1 text-[13px] text-muted" data-testid="change-background">{{ item.background_note }}</p>
              <p class="mt-1 text-sm text-muted">{{ item.change }}</p>
              <div class="mt-1.5 flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[13px] text-muted">
                <span v-if="item.companies.length">原文提及公司：{{ item.companies.join("、") }}</span>
                <template v-if="primarySource(item)">
                  <span class="tabular" data-testid="change-source-meta">{{ item.sources[0]?.publisher }} · 证据入库 {{ sourceTimeLabel(item) }}</span>
                  <OriginalAction
                    :title="item.title"
                    :source="item.sources[0]?.publisher ?? ''"
                    :url="item.sources[0]?.url ?? ''"
                    :collected-at="item.sources[0]?.observed_at ?? ''"
                  >证据原文 ↗</OriginalAction>
                </template>
                <span class="tabular" data-testid="change-latest-time">组内最新入库 {{ formatShortDateTime(item.latest_at) }}</span>
              </div>
            </div>
          </div>
        </li>
      </ul>
    </template>
  </section>
</template>
