<script setup lang="ts">
import { computed } from "vue"
import FeedNotices from "@/components/FeedNotices.vue"
import InitialState from "@/components/InitialState.vue"
import BriefingPanel from "@/components/BriefingPanel.vue"
import EventChangesPanel from "@/components/EventChangesPanel.vue"
import MarketBackground from "@/components/MarketBackground.vue"
import NewsRow from "@/components/NewsRow.vue"
import OriginalAction from "@/components/OriginalAction.vue"
import ReasonDetails from "@/components/ReasonDetails.vue"
import { useHomeFeed } from "@/composables/homeFeed"
import { formatCollectedTime, formatEditionStamp, formatScore } from "@/lib/format"
import { rememberFocus } from "@/composables/routeMemory"
import { groupNewsBySection, hasStaleModule, sectionLabel, statusLabel } from "@/lib/status"
import { MOCK_MODE } from "@/lib/config"
import { externalEventDetailUrl } from "@/lib/events"

const feed = useHomeFeed()
const state = feed.state

const response = computed(() => state.snapshot?.response ?? null)
const asOf = computed(() => response.value?.as_of ?? null)
const stale = computed(() => (response.value ? hasStaleModule(response.value) : false))
const stamp = computed(() => {
  if (!asOf.value || !response.value) return ""
  const label = statusLabel(response.value)
  return `${formatEditionStamp(asOf.value)}${label ? ` · ${label}` : ""}`
})

const newsModule = computed(() => response.value?.modules.news ?? null)
const newsUsable = computed(() => Boolean(newsModule.value && newsModule.value.data !== null))
const newsItems = computed(() => (newsModule.value?.data ? newsModule.value.data.items : []))
const lead = computed(() => newsItems.value[0] ?? null)
const rest = computed(() => newsItems.value.slice(1))
const restGroups = computed(() => groupNewsBySection(rest.value, 1))
const leadEventLink = computed(() =>
  MOCK_MODE && lead.value?.event_id ? { path: "/events", query: { id: lead.value.event_id, tab: "overview" } } : null,
)
const leadExternalEventUrl = computed(() => externalEventDetailUrl(lead.value?.event_id))
</script>

<template>
  <InitialState v-if="!state.snapshot" />
  <div v-else-if="response">
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        新闻与研究<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">NEWS &amp; RESEARCH</small>
      </h1>
      <div class="w-full text-[13px] text-muted tabular lg:w-auto" data-testid="edition-stamp">{{ stamp }}</div>
    </div>
    <FeedNotices />
    <div class="home-grid">
      <template v-if="lead">
        <article class="home-lead border-t-[3px] border-navy pb-6 pt-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-[13px] font-semibold tracking-[0.06em] text-accent" data-testid="lead-section">{{ sectionLabel(lead.section) }}</span>
            <span class="text-[13px] text-muted tabular">{{ formatCollectedTime(lead.first_seen_at, asOf, { forceDate: stale }) }} 收录</span>
          </div>
          <h2 class="my-3 font-serif text-[26px] font-bold leading-[1.4] tracking-[0.01em] lg:my-4 lg:text-[38px]">
            <RouterLink
              v-if="leadEventLink"
              id="lead-link"
              :to="leadEventLink"
              class="hover:underline hover:underline-offset-4"
              @click="rememberFocus('lead-link')"
            >{{ lead.title }}</RouterLink>
            <a
              v-else-if="leadExternalEventUrl"
              id="lead-link"
              :href="leadExternalEventUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="hover:underline hover:underline-offset-4"
            >{{ lead.title }}<span aria-hidden="true"> ↗</span><span class="sr-only">（原公开事件页面，在新窗口打开）</span></a>
            <a
              v-else
              id="lead-link"
              :href="lead.url"
              target="_blank"
              rel="noopener noreferrer"
              class="hover:underline hover:underline-offset-4"
            >{{ lead.title }}<span aria-hidden="true"> ↗</span><span class="sr-only">（原文链接，在新窗口打开）</span></a>
          </h2>
          <div class="flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[13px] text-muted tabular">
            <span>{{ lead.source }}</span>
            <span>{{ lead.direction }}</span>
            <span>阅读优先级 {{ formatScore(lead.importance_score) }}</span>
            <OriginalAction
              :title="lead.title"
              :source="lead.source"
              :url="lead.url"
              :collected-at="lead.first_seen_at"
              test-id="lead-original"
            />
            <RouterLink
              v-if="leadEventLink"
              id="lead-event-link"
              :to="leadEventLink"
              class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
              data-testid="lead-event"
              @click="rememberFocus('lead-event-link')"
            >站内事件 →</RouterLink>
            <a
              v-else-if="leadExternalEventUrl"
              id="lead-event-link"
              :href="leadExternalEventUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
              data-testid="lead-event"
            >事件详情 ↗<span class="sr-only">（原公开事件页面，在新窗口打开）</span></a>
          </div>
          <ReasonDetails :reason="lead.reason" :uncertainty="lead.uncertainty" test-id="lead-reason" />
        </article>
      </template>
      <div v-else-if="newsModule && !newsUsable" class="home-lead border-t-[3px] border-navy py-6">
        <p class="text-sm text-muted" data-testid="news-unavailable">新闻暂不可用，简报与事件变化仍可阅读。</p>
      </div>
      <p v-else-if="newsModule" class="home-lead border-t-[3px] border-navy py-6 text-sm text-muted" data-testid="news-empty">
        本版暂无符合条件的新闻。
      </p>

      <aside class="home-side mb-6 lg:mb-0" aria-label="简报与事件变化">
        <BriefingPanel :module="response.modules.briefing" :reference-iso="asOf" />
        <EventChangesPanel :module="response.modules.event_changes" />
        <MarketBackground :items="response.modules.briefing.data?.market_background" />
      </aside>

      <section v-if="newsItems.length > 0" class="home-more" aria-labelledby="more-heading">
        <div class="flex flex-wrap items-baseline justify-between gap-2 border-b border-rule border-t-2 border-t-navy pb-2.5 pt-3">
          <h2 id="more-heading" class="sr-only">更多新闻</h2>
          <RouterLink to="/news" class="link ml-auto text-sm font-semibold" data-testid="more-link">
            本版快讯 {{ newsItems.length }} 条 →
          </RouterLink>
        </div>
        <section
          v-for="group in restGroups"
          :key="`group-${group.section}-${group.items[0]?.index ?? 0}`"
          class="home-section"
          :data-testid="`section-group-${group.section}`"
          :aria-label="sectionLabel(group.section)"
        >
          <div class="flex items-baseline justify-between gap-2 border-b border-rule py-2">
            <h3 class="text-[15px] font-semibold tracking-[0.02em]">{{ sectionLabel(group.section) }}</h3>
            <span class="text-[13px] text-muted tabular">{{ group.items.length }} 条</span>
          </div>
          <NewsRow
            v-for="{ item, index } in group.items"
            :key="item.event_id ?? `rest-${index}`"
            :item="item"
            :reference-iso="asOf"
            :index="index"
            :force-date="stale"
          />
        </section>
      </section>
    </div>
  </div>
</template>
