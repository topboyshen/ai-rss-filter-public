<script setup lang="ts">
import { computed } from "vue"
import type { ExplanationQuality } from "@/api/reading"

const props = defineProps<{ report: ExplanationQuality }>()
const blind = computed(() => props.report.blind)
const audit = computed(() => props.report.audit)
const human = computed(() => props.report.status === "human_reviewed" ? props.report.human : undefined)

function percent(numerator: number, total: number): string {
  if (total <= 0 || numerator < 0 || numerator > total) return "—"
  return ((numerator / total) * 100).toFixed(2) + "%"
}
</script>

<template>
  <section class="rounded border border-rule p-3 text-[13px] leading-relaxed" data-testid="quality-review">
    <div class="flex flex-wrap items-baseline justify-between gap-1">
      <h3 class="text-base font-semibold">解释质量核对</h3>
      <span v-if="report.reviewed_on" class="text-muted">复核于 {{ report.reviewed_on }}</span>
    </div>
    <p v-if="human && human.reviewed > 0" class="mt-2">
      原文支持 <strong class="text-base">{{ human.supported }} / {{ human.reviewed }}</strong>
      条解释（{{ percent(human.supported, human.reviewed) }}）
    </p>
    <p v-else class="mt-2 font-semibold">{{ report.label }}</p>
    <p class="mt-1 text-muted">{{ report.note }}</p>
    <section v-if="audit" class="mt-3 border-t border-rule pt-3">
      <h4 class="font-semibold">校验器对照测试 · {{ audit.cases }} 件</h4>
      <p v-if="audit.start && audit.end" class="mt-1 text-muted">收录于 {{ audit.start }} 至 {{ audit.end }}</p>
      <p class="mt-1">照抄原题时通过 {{ audit.titles_accepted }} 件，故意写错断言后仍通过 <strong>{{ audit.false_claims_accepted }} 件</strong>。</p>
      <p v-if="audit.originals_missing" class="mt-1 text-muted">{{ audit.originals_missing }} 件缺少原始答复，无法判断当时是模型添写了事实，还是校验器误拒。</p>
    </section>
    <section v-if="blind" class="mt-3 border-t border-rule pt-3">
      <h4 class="font-semibold">历史快讯回放</h4>
      <p v-if="blind.start && blind.end" class="mt-1 text-muted">收录于 {{ blind.start }} 至 {{ blind.end }}</p>
      <p class="mt-1">参与开发的同一模型单轮盲评。分层样本未加权，不能推算全站漏项率。</p>
      <p class="mt-1">{{ blind.events }} 件事件中，{{ blind.important }} 件被标为重要。</p>
      <dl v-if="blind.important > 0" class="mt-2 grid grid-cols-2 gap-2 tabular-nums">
        <div v-for="item in [{ name: '原版', missed: blind.missed_before }, { name: '回放候选', missed: blind.missed_after }]" :key="item.name">
          <dt class="text-muted">{{ item.name }}漏项 {{ item.missed }} 件</dt>
          <dd class="text-lg font-semibold">{{ percent(item.missed, blind.important) }}</dd>
        </div>
      </dl>
      <p v-else>没有重要事件可计算漏项率。</p>
      <p class="mt-1 text-muted">收录后半小时检查 8 次，始终未进入默认前 15 条就计为漏项。该样本仅反映可见性，无法评定解释是否准确。</p>
    </section>
  </section>
</template>
