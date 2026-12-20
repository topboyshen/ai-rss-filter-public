<script setup lang="ts">
import { computed } from "vue"
import { useHomeFeed } from "@/composables/homeFeed"
import { pendingNotice } from "@/lib/status"

const feed = useHomeFeed()
const state = feed.state

const text = computed(() => (state.snapshot && state.pending ? pendingNotice(state.snapshot, state.pending) : ""))

function apply(): void {
  feed.applyPending()
}
</script>

<template>
  <div
    v-if="text"
    role="status"
    aria-live="polite"
    data-testid="update-notice"
    class="fixed inset-x-4 bottom-4 z-40 mx-auto flex max-w-xl flex-wrap items-center justify-between gap-3 border border-accent bg-alert px-4 py-3 text-sm text-ink lg:inset-x-auto lg:left-1/2 lg:-translate-x-1/2"
  >
    <span>{{ text }}</span>
    <button type="button" class="link touch-target text-sm font-semibold" data-testid="apply-update" @click="apply">查看新版 ↑</button>
  </div>
</template>
