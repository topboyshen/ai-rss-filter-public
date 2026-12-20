<script setup lang="ts">
import { computed } from "vue"
import type { MarketBackgroundItem } from "@/api/types"
import { describeMarketItem } from "@/lib/status"

const props = defineProps<{ items: MarketBackgroundItem[] | undefined }>()

const views = computed(() =>
  (props.items ?? []).map((item) => ({
    ...describeMarketItem(item),
    note: item.note ?? null,
  })),
)
</script>

<template>
  <details class="home-market border-t-2 border-navy pb-2 pt-1" data-testid="market-background">
    <summary class="touch-target flex min-h-11 cursor-pointer items-center justify-between gap-2 py-2 text-lg font-semibold">
      <span>市场背景</span>
      <span class="text-[13px] font-normal text-muted">次级信息 · 点击展开</span>
    </summary>
    <p v-if="views.length === 0" class="py-2 text-sm text-muted" data-testid="market-empty">暂无行情</p>
    <ul v-else class="m-0 list-none p-0">
      <li
        v-for="view in views"
        :key="view.label"
        class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 border-t border-rule py-2 text-sm"
      >
        <span>{{ view.label }}</span>
        <span
          class="tabular"
          :class="{ 'text-up': view.tone === 'up', 'text-down': view.tone === 'down' }"
        >
          <template v-if="view.valueText">{{ view.valueText }}　</template>
          <template v-if="view.changeText">{{ view.changeText }}</template>
        </span>
        <span v-if="view.tone === 'missing' && view.valueText" class="w-full text-[13px] text-muted">暂无涨跌数据</span>
        <span v-if="view.note" class="w-full text-[13px] text-muted">{{ view.note }}</span>
      </li>
    </ul>
  </details>
</template>
