<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue"
import { useSourceDialog } from "@/composables/sourceDialog"
import { formatCollectedTime, formatMonthDay } from "@/lib/format"

const { state, closeOriginal } = useSourceDialog()
const dialog = ref<HTMLDialogElement | null>(null)

watch(
  () => state.open,
  async (open) => {
    await nextTick()
    const element = dialog.value
    if (!element) return
    if (open) {
      if (!element.open) {
        if (typeof element.showModal === "function") element.showModal()
        else element.setAttribute("open", "")
      }
    } else if (element.open && typeof element.close === "function") {
      element.close()
    }
  },
)

const collectedLabel = computed(() => {
  const collected = state.payload?.collected_at
  if (!collected) return "收录时间未知"
  try {
    return `${formatMonthDay(collected)} ${formatCollectedTime(collected, null)} 收录`
  } catch {
    return "收录时间未知"
  }
})

function onClose(): void {
  if (state.open) closeOriginal()
}
</script>

<template>
  <dialog
    ref="dialog"
    class="w-[min(92vw,540px)] rounded-md border border-rule bg-paper p-6 text-ink backdrop:bg-[#061621]/55"
    aria-labelledby="source-dialog-title"
    data-testid="source-dialog"
    @close="onClose"
    @cancel="onClose"
  >
    <template v-if="state.payload">
      <div class="text-[13px] font-semibold tracking-[0.06em] text-accent">合成原文 · 阅读样例</div>
      <h2 id="source-dialog-title" class="my-3 font-serif text-[22px] font-bold leading-snug">
        {{ state.payload.title }}
      </h2>
      <div class="text-[13px] text-muted tabular">
        {{ state.payload.publisher }}　·　{{ collectedLabel }}
      </div>
      <p class="my-3 text-muted">{{ state.payload.body }}</p>
      <form method="dialog" class="mt-5 text-right">
        <button
          class="touch-target inline-flex min-h-11 items-center rounded border border-rule bg-paper px-3 py-2 text-[15px]"
          autofocus
          data-testid="source-dialog-close"
        >返回阅读</button>
      </form>
    </template>
  </dialog>
</template>
