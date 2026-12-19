<script setup lang="ts">
import { isMockDataSource } from "@/lib/config"
import { openOriginal } from "@/composables/sourceDialog"

const props = defineProps<{
  title: string
  source: string
  url: string
  collectedAt: string
  testId?: string
}>()

const mock = isMockDataSource()

function onClick(): void {
  openOriginal({
    title: props.title,
    source: props.source,
    url: props.url,
    collectedAt: props.collectedAt,
  })
}
</script>

<template>
  <a
    v-if="!mock"
    :href="url"
    target="_blank"
    rel="noopener noreferrer"
    class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
    :data-testid="testId"
  >
    <slot>查看原文 ↗</slot>
  </a>
  <button
    v-else
    type="button"
    class="link touch-target inline-flex items-center gap-1 text-[13px] font-semibold"
    :data-testid="testId"
    @click="onClick"
  >
    <slot>查看原文 ↗</slot>
  </button>
</template>
