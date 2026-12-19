<script setup lang="ts">
import { computed } from "vue"
import type { NewsItem } from "@/api/types"
import OriginalAction from "./OriginalAction.vue"
import ReasonDetails from "./ReasonDetails.vue"
import { collectedTimeParts, formatScore } from "@/lib/format"
import { sectionLabel } from "@/lib/status"
import { rememberFocus } from "@/composables/routeMemory"
import { MOCK_MODE } from "@/lib/config"
import { externalEventDetailUrl } from "@/lib/events"

const props = defineProps<{
  item: NewsItem
  referenceIso: string | null
  index: number
  forceDate?: boolean
}>()

const key = computed(() => props.item.event_id ?? `idx-${props.index}`)
const linkId = computed(() => `news-link-${key.value}`)
const eventLinkId = computed(() => `news-event-link-${key.value}`)
const eventLink = computed(() =>
  MOCK_MODE && props.item.event_id ? { path: "/events", query: { id: props.item.event_id, tab: "overview" } } : null,
)
const externalEventUrl = computed(() => externalEventDetailUrl(props.item.event_id))
const timeParts = computed(() =>
  collectedTimeParts(props.item.first_seen_at, props.referenceIso, { forceDate: props.forceDate }),
)
</script>

<template>
  <article
    class="grid grid-cols-1 gap-0.5 border-b border-rule py-3.5 lg:grid-cols-[auto_minmax(0,1fr)] lg:gap-2 lg:py-[19px]"
    :data-testid="`news-row-${index}`"
  >
    <div class="text-[13px] text-muted tabular lg:min-w-[62px] lg:text-[15px]">
      <span v-if="timeParts.dateLabel" class="mr-1.5 whitespace-nowrap text-[13px] lg:mr-0 lg:block">{{ timeParts.dateLabel }}</span>
      <time :datetime="item.first_seen_at" class="whitespace-nowrap">{{ timeParts.hm }}</time>
      <span class="ml-1 text-[13px] font-normal text-muted lg:ml-2">收录</span>
    </div>
    <div class="min-w-0">
      <h3 class="text-[17px] font-semibold leading-[1.6] lg:text-lg">
        <RouterLink
          v-if="eventLink"
          :id="linkId"
          :to="eventLink"
          class="hover:underline hover:underline-offset-4"
          @click="rememberFocus(linkId)"
        >{{ item.title }}</RouterLink>
        <a
          v-else-if="externalEventUrl"
          :id="linkId"
          :href="externalEventUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="hover:underline hover:underline-offset-4"
        >{{ item.title }}<span aria-hidden="true"> ↗</span><span class="sr-only">（原公开事件页面，在新窗口打开）</span></a>
        <a
          v-else
          :id="linkId"
          :href="item.url"
          target="_blank"
          rel="noopener noreferrer"
          class="hover:underline hover:underline-offset-4"
        >{{ item.title }}<span aria-hidden="true"> ↗</span><span class="sr-only">（原文链接，在新窗口打开）</span></a>
      </h3>
      <div class="mt-1.5 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[13px] text-muted tabular">
        <span>{{ item.source }}</span>
        <span data-testid="news-section">{{ sectionLabel(item.section) }}</span>
        <span>阅读优先级 {{ formatScore(item.importance_score) }}</span>
        <OriginalAction
          :title="item.title"
          :source="item.source"
          :url="item.url"
          :collected-at="item.first_seen_at"
          :test-id="`news-original-${index}`"
        />
        <RouterLink
          v-if="eventLink"
          :id="eventLinkId"
          :to="eventLink"
          class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
          :data-testid="`news-event-${index}`"
          @click="rememberFocus(eventLinkId)"
        >站内事件 →</RouterLink>
        <a
          v-else-if="externalEventUrl"
          :id="eventLinkId"
          :href="externalEventUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
          :data-testid="`news-event-${index}`"
        >事件详情 ↗</a>
      </div>
      <ReasonDetails
        :reason="item.reason"
        :uncertainty="item.uncertainty"
        :test-id="`news-reason-${index}`"
      />
    </div>
  </article>
</template>
