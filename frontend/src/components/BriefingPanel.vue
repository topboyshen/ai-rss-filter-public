<script setup lang="ts">
import { computed, ref, watch } from "vue"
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

watch(
  () => props.module.generated_at,
  () => {
    expanded.value = false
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
  <section class="home-brief border-t-[3px] border-navy bg-bg px-4 pb-2.5 pt-4 lg:px-[22px]" aria-labelledby="briefing-heading" data-testid="briefing-panel">
    <div class="mb-3 flex flex-wrap items-baseline justify-between gap-2">
      <h2 id="briefing-heading" class="text-xl font-semibold tracking-[0.025em]">{{ title }}</h2>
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
          class="border-t border-rule py-3"
        >
          <div class="flex items-baseline gap-2.5">
            <span class="font-serif text-base font-semibold italic text-accent" aria-hidden="true">{{ number }}</span>
            <div class="min-w-0 flex-1">
              <h3 class="text-base font-semibold leading-snug">{{ theme.theme_display_name }}</h3>
              <p class="mt-1 text-sm text-muted">{{ theme.source_confirmation }}</p>
              <div class="mt-1.5 flex flex-wrap items-baseline gap-x-3 gap-y-1 text-[13px] text-muted tabular">
                <span>阅读优先级 {{ formatScore(theme.importance) }}</span>
                <span>{{ theme.direction }}</span>
              </div>
              <ul class="m-0 mt-1.5 list-none space-y-1.5 p-0">
                <li v-for="article in theme.articles" :key="article.url">
                  <OriginalAction
                    :title="article.title"
                    :source="article.source"
                    :url="article.url"
                    :collected-at="article.first_seen_at"
                    class="text-left font-semibold text-ink"
                  >{{ article.title }} ↗</OriginalAction>
                  <div class="text-[13px] text-muted tabular">
                    {{ article.source }} · {{ formatCollectedTime(article.first_seen_at, referenceIso) }} 收录
                  </div>
                </li>
              </ul>
            </div>
          </div>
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
