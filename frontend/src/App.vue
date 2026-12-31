<script setup lang="ts">
import { onMounted, onUnmounted, watch } from "vue"
import { useRoute } from "vue-router"
import AppHeader from "@/components/AppHeader.vue"
import AppFooter from "@/components/AppFooter.vue"
import DemoBar from "@/components/DemoBar.vue"
import SourceDialog from "@/components/SourceDialog.vue"
import UpdateBanner from "@/components/UpdateBanner.vue"
import { getSharedHomeFeed } from "@/composables/homeFeed"
import { isMockDataSource } from "@/lib/config"

const route = useRoute()
const mock = isMockDataSource()
const feed = getSharedHomeFeed()

function onVisibilityChange(): void {
  feed.setVisibility(document.visibilityState === "visible")
}

onMounted(() => {
  feed.setVisibility(document.visibilityState === "visible")
  feed.start()
  document.addEventListener("visibilitychange", onVisibilityChange)
})

onUnmounted(() => {
  document.removeEventListener("visibilitychange", onVisibilityChange)
  feed.stop()
})

watch(
  () => route.meta.title,
  (title) => {
    document.title = title ? `AI Filter · ${String(title)}` : "AI Filter · 新闻与研究"
  },
  { immediate: true },
)
</script>

<template>
  <a class="skip-link" href="#main">跳到正文</a>
  <DemoBar v-if="mock" />
  <div class="wrap flex min-h-screen flex-col" :class="{ 'reading-home': route.path === '/' }">
    <AppHeader />
    <main id="main" class="flex-1 pb-10" tabindex="-1">
      <RouterView />
    </main>
    <AppFooter v-if="feed.state.snapshot || feed.state.error" />
  </div>
  <SourceDialog v-if="mock" />
  <UpdateBanner />
</template>
