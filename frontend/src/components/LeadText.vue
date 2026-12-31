<script lang="ts">
// Prefer breaks between Chinese words. Preserve the original text for copying,
// and leave long URLs, identifiers and unrecognised text free to wrap.
const words = typeof Intl.Segmenter === "function" ? new Intl.Segmenter("zh", { granularity: "word" }) : null
</script>

<script setup lang="ts">
import { computed } from "vue"

const props = defineProps<{ text: string }>()
const parts = computed(() => words ? Array.from(words.segment(props.text), ({ segment }) => segment) : [props.text])
</script>

<template>
  <template v-for="(part, index) in parts" :key="index">
    <span v-if="/^\p{Script=Han}{2,8}$/u.test(part)" class="lead-word">{{ part }}</span>
    <template v-else>{{ part }}</template>
  </template>
</template>
