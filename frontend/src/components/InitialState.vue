<script setup lang="ts">
import { computed } from "vue"
import { useHomeFeed } from "@/composables/homeFeed"
import { describeFeedError, retryHint } from "@/lib/status"

const feed = useHomeFeed()
const state = feed.state

const errorText = computed(() => (state.error ? describeFeedError(state.error) : ""))
const hint = computed(() => retryHint(state.error))

function retry(): void {
  void feed.retryNow()
}
</script>

<template>
  <div class="py-10 text-center" role="status" aria-live="polite" data-testid="initial-state">
    <p v-if="state.loading && !state.error" class="text-muted">正在读取本版内容…</p>
    <div v-else-if="state.error" class="mx-auto max-w-lg">
      <h2 class="text-xl font-semibold">本版内容暂时不可用</h2>
      <p class="mt-2 text-muted">{{ errorText }} {{ hint }}</p>
      <button
        type="button"
        class="touch-target mt-4 inline-flex min-h-11 items-center rounded border border-rule bg-paper px-4 py-2 text-[15px]"
        data-testid="initial-retry"
        @click="retry"
      >立即重试</button>
    </div>
    <p v-else class="text-muted">正在准备内容…</p>
  </div>
</template>
