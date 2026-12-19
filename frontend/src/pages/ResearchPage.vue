<script setup lang="ts">
import { publicConfig } from "@/lib/config"

const researchUrl = publicConfig.researchUrl
</script>

<template>
  <div class="pb-4 pt-5 lg:pt-7">
    <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
      研究<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">RESEARCH</small>
    </h1>
    <div class="mt-4 border-t-2 border-navy pt-4">
      <template v-if="researchUrl">
        <p class="text-muted">事件精选、日报、周报和模型质量入口仍在原公开站点。打开后将离开本站。</p>
        <a
          :href="researchUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="mt-3 inline-flex min-h-11 items-center rounded border border-rule bg-paper px-4 py-2 text-[15px] font-semibold text-ink hover:bg-soft"
          data-testid="research-link"
        >前往研究入口 ↗<span class="sr-only">（外部站点，在新窗口打开）</span></a>
      </template>
      <template v-else>
        <p class="text-muted" data-testid="research-unconfigured">研究入口尚未配置。</p>
        <p class="mt-2 text-sm text-muted">本版没有可用的研究入口，请返回首页继续阅读。</p>
        <RouterLink to="/" class="link mt-3 inline-flex min-h-11 items-center text-sm font-semibold">返回今日 →</RouterLink>
      </template>
    </div>
  </div>
</template>
