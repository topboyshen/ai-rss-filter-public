<script setup lang="ts">
import { onMounted, ref } from "vue"
import { getSharedHomeFeed } from "@/composables/homeFeed"
import {
  SCENARIO_OPTIONS,
  getScenario,
  homeFetchCount,
  isScenarioId,
  setScenario,
  type ScenarioId,
} from "@/api/synthetic/session"

const feed = getSharedHomeFeed()
const scenario = ref<ScenarioId>(getScenario())

const KEEP_SNAPSHOT_SCENARIOS: ReadonlySet<ScenarioId> = new Set(["update", "ratelimited", "corrupt", "offline"])

function applyScenario(next: ScenarioId): void {
  scenario.value = next
  setScenario(next)
  if (next === "update") {
    // Keep the snapshot the reader is viewing. The next response is the new
    // snapshot, which the shared feed holds as pending until confirmation.
    void feed.retryNow()
  } else if (KEEP_SNAPSHOT_SCENARIOS.has(next)) {
    // Failure scenarios keep the displayed snapshot to show the retained-content
    // warning, matching a refresh failure after a successful load.
    void feed.retryNow()
  } else {
    feed.reset()
    void feed.refresh({ force: true })
  }
}

function onChange(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (isScenarioId(value)) applyScenario(value)
}

function refresh(): void {
  void feed.retryNow()
}

onMounted(() => {
  // Direct load with ?scenario=update: the first response is the baseline
  // snapshot. Trigger one more check so the new-version flow can be reviewed.
  if (getScenario() === "update" && homeFetchCount() <= 1) {
    window.setTimeout(() => {
      if (getScenario() === "update") void feed.retryNow()
    }, 700)
  }
})
</script>

<template>
  <div class="bg-bar text-xs text-[var(--bar-ink)] lg:text-[13px]" data-testid="demo-bar">
    <div class="wrap flex min-h-11 flex-wrap items-center justify-between gap-x-3 gap-y-1 py-1">
      <span>
        <strong class="font-semibold text-[#edc990]">交互样稿</strong>　合成数据<span class="hidden sm:inline"> · 离线演示</span>
      </span>
      <div class="flex items-center gap-3">
        <label class="flex items-center gap-2">
          <span class="hidden sm:inline">模拟状态</span>
          <select
            :value="scenario"
            aria-label="模拟数据状态"
            data-testid="scenario-select"
            class="min-h-11 max-w-[150px] border-b border-[#69808f] bg-transparent text-[13px] text-[var(--bar-ink)] sm:min-h-9"
            @change="onChange"
          >
            <option v-for="option in SCENARIO_OPTIONS" :key="option.id" :value="option.id" class="bg-paper text-ink">{{ option.label }}</option>
          </select>
        </label>
        <button type="button" class="touch-target underline underline-offset-4" data-testid="mock-refresh" @click="refresh">刷新</button>
      </div>
    </div>
  </div>
</template>
