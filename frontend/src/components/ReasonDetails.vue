<script setup lang="ts">
defineProps<{
  reason?: string | null
  uncertainty?: string | null
  testId?: string
}>()
</script>

<template>
  <details v-if="reason || uncertainty" class="mt-1.5 text-[13px] text-muted" :data-testid="testId">
    <summary class="touch-target inline-flex cursor-pointer items-center font-medium">评分理由与不确定性</summary>
    <div class="mt-1 space-y-1 pl-3">
      <p v-if="reason">评分理由：{{ reason }}</p>
      <p v-if="uncertainty">不确定性：{{ uncertainty }}</p>
    </div>
  </details>
</template>
