<script setup lang="ts">
import { computed } from "vue"
import type { RadarReaction } from "@/api/radar"
import { formatPercent } from "@/lib/format"

const props = defineProps<{ reaction: RadarReaction }>()

const quote = computed(() => props.reaction.quote)

const direction = computed<"up" | "down" | "flat" | null>(() => {
  if (quote.value.direction) return quote.value.direction
  if (quote.value.change_pct === null) return null
  if (quote.value.change_pct > 0) return "up"
  if (quote.value.change_pct < 0) return "down"
  return "flat"
})

const quoteSymbol = computed(() => (direction.value === "up" ? "▲" : direction.value === "down" ? "▼" : direction.value === "flat" ? "▬" : ""))
const quoteWord = computed(() => (direction.value === "up" ? "涨" : direction.value === "down" ? "跌" : direction.value === "flat" ? "持平" : ""))
const quoteToneClass = computed(() => (direction.value === "up" ? "text-up" : direction.value === "down" ? "text-down" : ""))
</script>

<template>
  <div data-testid="reaction-panel">
    <h3 class="mt-5 text-lg font-semibold">{{ reaction.message }}</h3>
    <template v-if="reaction.status === 'window_open'">
      <p class="mt-2 text-muted">当前没有完整的市场反应样本。待观察窗口结束后，再查看后续表现。</p>
    </template>
    <template v-else-if="reaction.status === 'no_sample'">
      <p class="mt-2 text-muted">当前没有可用的市场反应样本。</p>
    </template>
    <ul v-if="reaction.samples.length" class="m-0 mt-3 list-none p-0">
      <li v-for="sample in reaction.samples" :key="sample.label" class="border-l-2 border-rule py-1 pl-4">
        <div class="text-[13px] text-muted tabular">{{ sample.label }} · {{ sample.window }} · 样本 {{ sample.sample_size }} 条</div>
        <p class="mt-1 text-[15px]">{{ sample.summary }}</p>
      </li>
    </ul>
    <div class="mt-4 border-t border-rule pt-3" data-testid="quote-block">
      <div class="text-[13px] font-semibold text-muted">{{ quote.label }}</div>
      <div v-if="quote.available && quote.change_pct !== null" class="mt-1 flex flex-wrap items-baseline gap-2 tabular">
        <span class="text-2xl font-semibold" :class="quoteToneClass">{{ quoteSymbol }} {{ quoteWord }} {{ formatPercent(quote.change_pct) }}</span>
        <span class="text-sm text-muted">（样本回顾，不预测后续表现）</span>
      </div>
      <p v-else class="mt-1 text-[15px] text-muted">暂无行情</p>
    </div>
    <p class="mt-3 text-[13px] text-muted">任何样本都不代表未来表现，也不构成收益承诺。</p>
  </div>
</template>
