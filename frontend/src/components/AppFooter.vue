<script setup lang="ts">
import { publicConfig, isMockDataSource } from "@/lib/config"

const mock = isMockDataSource()
const links = publicConfig.footerLinks
</script>

<template>
  <footer class="mt-10 flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1 border-t border-rule py-4 text-[13px] leading-relaxed text-muted lg:mt-11" data-testid="footer">
    <div class="flex flex-wrap items-baseline gap-x-4 gap-y-1">
      <span>AI Filter　·　新闻与研究</span>
      <a
        v-for="link in links"
        :key="link.href"
        :href="link.href"
        target="_blank"
        rel="noopener noreferrer"
        class="link touch-target inline-flex items-center"
      >{{ link.label }}</a>
    </div>
    <span v-if="mock">全部内容均为虚构示例。评分只表示阅读优先级。</span>
    <span v-else>评分只表示阅读优先级。</span>
  </footer>
</template>
