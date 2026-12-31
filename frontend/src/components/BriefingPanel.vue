<script setup lang="ts">
import { computed, ref, watch } from "vue"
import EditionIcon from "@/components/EditionIcon.vue"
import type { BriefingData, HomeModule } from "@/api/types"
import OriginalAction from "./OriginalAction.vue"
import { formatCollectedTime, formatMonthDay, formatScore } from "@/lib/format"
import { useHomeFeed } from "@/composables/homeFeed"

const props = defineProps<{
  module: HomeModule<BriefingData>
  referenceIso: string | null
}>()

const feed = useHomeFeed()
const expanded = ref(false)
const showSources = ref<Record<string, boolean>>({})

watch(
  () => props.module.generated_at,
  () => {
    expanded.value = false
    showSources.value = {}
  },
)

const title = computed(() => {
  if (props.module.state === "stale") {
    const source = props.module.generated_at ?? props.referenceIso
    if (source) return `${formatMonthDay(source)}简报`
  }
  return "今日简报"
})

const duration = computed(() => (props.module.data ? `近 ${props.module.data.period_hours} 小时` : "近 24 小时"))

const themes = computed(() => props.module.data?.themes ?? [])
const visibleThemes = computed(() => {
  const limit = expanded.value ? themes.value.length : 3
  return themes.value.slice(0, limit).map((theme, index) => ({
    theme,
    number: String(index + 1).padStart(2, "0"),
  }))
})
const hiddenCount = computed(() => Math.max(0, themes.value.length - 3))

function retry(): void {
  void feed.retryNow()
}
</script>

<template>
  <section class="home-brief home-panel" aria-labelledby="briefing-heading" data-testid="briefing-panel">
    <div class="panel-heading">
      <h2 id="briefing-heading" tabindex="-1">
        <EditionIcon name="briefing" />
        {{ title }}
      </h2>
      <span class="text-[13px] text-muted tabular">{{ duration }}</span>
    </div>
    <template v-if="!module.data">
      <p class="py-2 text-sm text-muted" data-testid="briefing-unavailable">本版简报暂不可用，等待下次更新。</p>
      <button type="button" class="link touch-target mb-2 text-sm font-semibold" @click="retry">立即重试</button>
    </template>
    <template v-else>
      <p v-if="module.state === 'unavailable'" class="py-2 text-sm text-muted" data-testid="briefing-retained">
        简报当前不可用，以下为本地留存内容。
      </p>
      <p v-if="themes.length === 0" class="py-2 text-sm text-muted" data-testid="briefing-empty">本版暂无符合条件的简报内容。</p>
      <ol v-else class="m-0 list-none p-0">
        <li
          v-for="{ theme, number } in visibleThemes"
          :key="number + theme.theme_display_name"
          class="brief-topic"
        >
          <div class="brief-label">
            <span class="brief-index tabular" aria-hidden="true">{{ number }}</span>
            <h3>{{ theme.theme_display_name }}</h3>
            <span class="brief-score tabular">阅读优先级 <b>{{ formatScore(theme.importance) }}</b></span>
            <span class="brief-direction">{{ theme.direction }}</span>
          </div>
          <ul>
            <li
              v-for="article in showSources[number] ? theme.articles : theme.articles.slice(0, 1)"
              :key="article.url"
            >
              <OriginalAction
                :title="article.title"
                :source="article.source"
                :url="article.url"
                :collected-at="article.first_seen_at"
                class="brief-article"
              >{{ article.title }}<span aria-hidden="true">&nbsp;↗</span></OriginalAction>
              <div class="brief-byline tabular">
                {{ article.source }} · {{ formatCollectedTime(article.first_seen_at, referenceIso) }} 收录
              </div>
            </li>
          </ul>
          <p class="brief-confirmation">{{ theme.source_confirmation }}</p>
          <button
            v-if="theme.articles.length > 1"
            type="button"
            class="link touch-target brief-sources"
            :aria-expanded="Boolean(showSources[number])"
            @click="showSources[number] = !showSources[number]"
          >{{ showSources[number] ? "收起相关报道" : `另有 ${theme.articles.length - 1} 篇相关报道` }}</button>
        </li>
      </ol>
      <button
        v-if="hiddenCount > 0"
        type="button"
        class="link touch-target my-2 text-sm font-semibold"
        :aria-expanded="expanded"
        data-testid="briefing-toggle"
        @click="expanded = !expanded"
      >{{ expanded ? "收起其余主题" : `展开其余主题（${hiddenCount}）` }}</button>
    </template>
  </section>
</template>
