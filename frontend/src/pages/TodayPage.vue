<script setup lang="ts">
import { computed } from "vue"
import LeadText from "@/components/LeadText.vue"
import EditionIcon from "@/components/EditionIcon.vue"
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
import { groupNewsBySection, hasStaleModule, newsRowKeys, sectionLabel, statusLabel } from "@/lib/status"
import { eventDetailRoute } from "@/lib/events"

const feed = useHomeFeed()
const state = feed.state

const response = computed(() => state.snapshot?.response ?? null)
const asOf = computed(() => response.value?.as_of ?? null)
const stale = computed(() => (response.value ? hasStaleModule(response.value) : false))
const status = computed(() => (response.value ? statusLabel(response.value, state.progress) : ""))

const newsModule = computed(() => response.value?.modules.news ?? null)
const newsUsable = computed(() => Boolean(newsModule.value && newsModule.value.data !== null))
const newsItems = computed(() => (newsModule.value?.data ? newsModule.value.data.items : []))
const rowKeys = computed(() => newsRowKeys(newsItems.value))
const lead = computed(() => newsItems.value[0] ?? null)
const rest = computed(() => newsItems.value.slice(1))
const restGroups = computed(() => groupNewsBySection(rest.value, 1))
const leadEventLink = computed(() => eventDetailRoute(lead.value?.event_id, "overview"))

// Some wires send a full headline in brackets followed by the opening paragraph.
// Leave short topic tags and unstructured headlines intact.
const leadText = computed(() => {
  const title = lead.value?.title ?? ""
  const parts = /^【([^【】]{10,})】\s*(\S[\s\S]*)$/u.exec(title)
  return parts ? { headline: parts[1], intro: parts[2] } : { headline: title }
})

function jumpTo(id: string): void {
  const target = document.getElementById(id)
  target?.focus({ preventScroll: true })
  target?.scrollIntoView({ block: "start" })
}
</script>

<template>
  <InitialState v-if="!state.snapshot" />
  <div v-else-if="response" class="edition">
    <div class="edition-heading">
      <h1>新闻与研究</h1>
      <div class="edition-stamp tabular" data-testid="edition-stamp">
        <svg aria-hidden="true" viewBox="0 0 24 24" class="edition-icon">
          <rect x="3" y="5" width="18" height="16" rx="3" />
          <path d="M7 3v4m10-4v4M3 10h18M7 15h2m3 0h2" />
        </svg>
        <span v-if="asOf">{{ formatEditionStamp(asOf) }}</span>
        <span v-if="status" class="edition-status">{{ status }}</span>
      </div>
    </div>
    <FeedNotices class="edition-alerts" />

    <div class="home-grid">
      <article v-if="lead" :key="rowKeys[0].story" :data-reading-key="rowKeys[0].story" class="home-lead lead-story">
        <svg class="lead-waves" aria-hidden="true" viewBox="0 0 800 340" preserveAspectRatio="none" fill="none">
          <path
            v-for="i in 38"
            :key="i"
            :d="`M0 ${280 + 2 * i} C350 ${100 + i * 8} 455 ${530 - 9 * i} 640 ${190 + 2 * i} S830 ${40 + 7 * i} 920 100`"
          />
        </svg>
        <div class="lead-kicker">
          <span data-testid="lead-section">{{ sectionLabel(lead.section) }}</span>
          <time class="tabular" :datetime="lead.first_seen_at">{{ formatCollectedTime(lead.first_seen_at, asOf, { forceDate: stale }) }} 收录</time>
        </div>
        <h2>
          <RouterLink
            v-if="leadEventLink"
            id="lead-link"
            data-reading-action="title"
            :to="leadEventLink"
            @click="rememberFocus('lead-link')"
          ><LeadText :text="leadText.headline" /></RouterLink>
          <a
            v-else
            id="lead-link"
            data-reading-action="title"
            :href="lead.url"
            target="_blank"
            rel="noopener noreferrer"
          ><LeadText :text="leadText.headline" /><span aria-hidden="true"> ↗</span><span class="sr-only">（原文链接，在新窗口打开）</span></a>
        </h2>
        <p v-if="leadText.intro" class="lead-intro"><LeadText :text="leadText.intro" /></p>
        <div class="lead-meta tabular">
          <span>{{ lead.source }}</span>
          <span>{{ lead.direction }}</span>
          <span>阅读优先级 <b>{{ formatScore(lead.importance_score) }}</b></span>
        </div>
        <div class="lead-actions">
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
            data-reading-action="event"
            :to="leadEventLink"
            class="link touch-target"
            data-testid="lead-event"
            @click="rememberFocus('lead-event-link')"
          >站内事件 →</RouterLink>
          <ReasonDetails :reason="lead.reason" :uncertainty="lead.uncertainty" test-id="lead-reason" />
        </div>
      </article>
      <div v-else-if="newsModule && !newsUsable" class="home-lead home-panel" data-testid="news-unavailable">
        新闻暂不可用，简报与事件变化仍可阅读。
      </div>
      <p v-else-if="newsModule" class="home-lead home-panel" data-testid="news-empty">本版暂无符合条件的新闻。</p>

      <nav class="edition-jumps" aria-label="本页速览">
        <button v-if="newsItems.length" type="button" @click="jumpTo('more-heading')">
          <EditionIcon name="news" />快讯
        </button>
        <button type="button" @click="jumpTo('briefing-heading')">
          <EditionIcon name="briefing" />简报
        </button>
        <button type="button" @click="jumpTo('changes-heading')">
          <EditionIcon name="changes" />事件变化
        </button>
      </nav>

      <section v-if="newsItems.length" class="home-more home-panel" aria-labelledby="more-heading">
        <div class="panel-heading">
          <h2 id="more-heading" tabindex="-1">
            <EditionIcon name="news" />
            更多新闻
          </h2>
          <RouterLink to="/news" class="link touch-target" data-testid="more-link">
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
          <div class="section-heading">
            <h3>{{ sectionLabel(group.section) }}</h3>
            <span class="tabular">{{ group.items.length }} 条</span>
          </div>
          <NewsRow
            v-for="{ item, index } in group.items"
            :key="rowKeys[index].story"
            :row-key="rowKeys[index]"
            :item="item"
            :reference-iso="asOf"
            :index="index"
            :force-date="stale"
            grouped
          />
        </section>
      </section>

      <aside class="home-side" aria-label="简报与事件变化">
        <BriefingPanel :module="response.modules.briefing" :reference-iso="asOf" />
        <EventChangesPanel :module="response.modules.event_changes" />
        <MarketBackground :items="response.modules.briefing.data?.market_background" />
      </aside>
    </div>
  </div>
</template>
