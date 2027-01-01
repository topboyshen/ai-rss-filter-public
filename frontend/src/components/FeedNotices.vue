<script setup lang="ts">
import { computed } from "vue"
import { progressText } from "@/api/collectionProgress"
import { useHomeFeed } from "@/composables/homeFeed"
import { buildStatusNotices, retainedNotice, retryHint } from "@/lib/status"

const feed = useHomeFeed()
const state = feed.state

const notices = computed(() => (state.snapshot ? buildStatusNotices(state.snapshot.response) : []))
const retained = computed(() => {
  if (!state.snapshot || !state.error) return null
  return { text: retainedNotice(state.snapshot, state.error), hint: retryHint(state.error) }
})

function retry(): void {
  void feed.retryNow()
}
</script>

<template>
  <div class="mb-4 space-y-2">
    <div
      v-for="notice in notices"
      :key="notice.id"
      role="status"
      class="flex flex-wrap items-center justify-between gap-2 border-l-[3px] border-accent bg-alert px-4 py-3 text-sm text-ink"
      :data-testid="`notice-${notice.id}`"
    >
      <span>
        {{ notice.text }}
        <span v-if="notice.id === 'ingestion-incomplete'" class="block" data-testid="score-progress">
          {{ progressText(state.progress) }}
        </span>
      </span>
    </div>
    <div
      v-if="retained"
      role="status"
      class="flex flex-wrap items-center justify-between gap-2 border-l-[3px] border-accent bg-alert px-4 py-3 text-sm text-ink"
      data-testid="retained-notice"
    >
      <span>{{ retained.text }} {{ retained.hint }}</span>
      <button type="button" class="link touch-target text-sm font-semibold" data-testid="retry-now" @click="retry">立即重试</button>
    </div>
  </div>
</template>
