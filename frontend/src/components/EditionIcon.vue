<script setup lang="ts">
defineProps<{ name: "news" | "briefing" | "changes" }>()
</script>

<template>
  <svg aria-hidden="true" viewBox="0 0 24 24" class="edition-icon">
    <path v-if="name === 'news'" d="M13.5 2 4 14h7l-.5 8L20 10h-7z" />
    <path v-else-if="name === 'briefing'" d="M6 20a3 3 0 0 1-3-3V7h4M6 20h12a3 3 0 0 0 3-3V4H7v14q0 2-1 2ZM11 9h6m-6 4h6" />
    <path v-else d="M2 12h5l3-9 4 18 3-9h5" />
  </svg>
</template>
