<script setup lang="ts">
import { computed, onUnmounted, ref } from "vue"
import { RouterLink } from "vue-router"
import { fetchQuality, ReadingApiError, type QualityResponse } from "@/api/reading"

const quality = ref<QualityResponse | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
let controller: AbortController | null = null
let seq = 0

const score = computed<Record<string, unknown>>(() => quality.value?.score_backtest ?? {})
const mapping = computed<Record<string, unknown>>(() => quality.value?.mapping_validation ?? {})
const overview = computed(() => quality.value?.overview ?? null)

const PATH_LABELS: Record<string, string> = {
  llm: "模型直接结果",
  stage2: "二阶段模型结果",
  fixed_safe_neutral: "保守中性",
  insufficient_input: "信息不足（0分）",
  local_reject: "本地拒绝规则",
  market_flash: "行情快讯规则",
  fast_pass: "本地快速规则",
  fallback_local: "本地兜底",
  parse_error: "处理异常",
  quality_quarantine: "隔离待处理",
  similarity: "相似结果复用",
  radar: "雷达修订",
  non_substantive: "非实质内容",
  unknown_path: "未知路径",
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function scalar(value: unknown): string {
  if (value === null || value === undefined) return "—"
  if (typeof value === "boolean") return value ? "是" : "否"
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : String(Math.round(value * 1000) / 1000)
  if (typeof value === "string") return value
  if (Array.isArray(value)) {
    return value
      .map((item) => {
        if (item && typeof item === "object" && !Array.isArray(item)) {
          const record = item as Record<string, unknown>
          if (typeof record.label === "string") return record.label
          return "—"
        }
        return scalar(item)
      })
      .join(" / ")
  }
  if (typeof value === "object") {
    const record = value as Record<string, unknown>
    if (typeof record.label === "string") return record.label
  }
  return "—"
}

function collectEntries(
  record: Record<string, unknown>,
  prefix: string,
  out: Array<{ key: string; label: string; value: string }>,
  limit: number,
): void {
  for (const [key, item] of Object.entries(record)) {
    if (out.length >= limit) return
    const fullKey = prefix ? `${prefix}.${key}` : key
    const label = FIELD_LABELS[key] ?? key
    if (item && typeof item === "object" && !Array.isArray(item)) {
      collectEntries(item as Record<string, unknown>, prefix ? `${prefix} · ${label}` : label, out, limit)
      continue
    }
    out.push({ key: fullKey, label: prefix ? `${prefix} · ${label}` : label, value: scalar(item) })
  }
}

// Public quality rows are bounded by the backend whitelist (~145 fields for a
// full bucket). Keep the whole controlled metric set instead of truncating by
// key order, while still bounding DOM work for unexpected payloads.
const RESEARCH_ENTRY_LIMIT = 512

function recordEntries(value: unknown, limit = RESEARCH_ENTRY_LIMIT): Array<{ key: string; label: string; value: string }> {
  const out: Array<{ key: string; label: string; value: string }> = []
  collectEntries(asRecord(value), "", out, limit)
  return out
}

const FIELD_LABELS: Record<string, string> = {
  actual_start_date: "实际开始日期",
  actual_end_date: "实际结束日期",
  actual_window_days: "实际窗口天数",
  requested_days: "请求天数",
  deduped_samples: "去重后样本",
  raw_samples: "原始样本",
  invalid_samples: "剔除样本",
  unique_signal_days: "信号自然日",
  history_status: "历史状态",
  selection_policy: "样本选择口径",
  min_score: "最低分门槛",
  min_statistical_samples: "最少统计样本",
  min_independent_result_days: "最少独立结果日",
  proxy_coverage: "行情代理覆盖率",
  mapping_coverage: "映射覆盖率",
  theme_mapped_samples: "主题已映射样本",
  theme_unknown_samples: "主题未知样本",
  mode: "模式",
  data_source: "数据来源",
  note: "口径说明",
  sample_sufficient: "样本是否充分",
  stage: "阶段",
  stage_label: "阶段说明",
  recommendation: "建议",
  scope_label: "统计窗口",
  independent_events: "独立事件",
  independent_result_days: "独立结果日",
  control_cohort_ready: "对照仓已就绪",
  control_cohort_recorded: "对照记录已保存",
  can_tune_thresholds: "允许调参候选",
  auto_apply: "自动应用",
  selected_signals: "最终入选信号",
  formal_pairs: "明确映射对",
  directional_pairs: "有方向假设",
  evidence_coverage: "证据完备率",
  formal_mapping_coverage: "明确映射覆盖",
  unique_events: "独立事件数",
  unique_securities: "覆盖证券数",
  concept_pairs_excluded: "概念候选排除",
  status: "状态",
  status_label: "状态说明",
  reason: "原因",
  enabled: "已启用",
  data_complete: "数据完整",
  evidence_read_failed: "证据读取失败",
  outcome_read_failed: "结果读取失败",
  frozen_signals: "冻结信号",
  unfrozen_selected_signals: "未冻结入选",
  mapped_signals: "已映射信号",
  legacy_v4_outcomes_excluded: "排除旧契约结果",
  outcome_method_version: "方法版本",
  start_date: "开始日期",
  end_date: "结束日期",
  started_at: "前瞻起始",
  accuracy: "准确率",
  average_excess_return: "平均超额",
  mean_signed_excess: "平均有符号超额",
  excess_hit_rate: "超额命中率",
  due_pairs: "到期对",
  complete_pairs: "已结算对",
  directional_complete_pairs: "方向已完成对",
  publishable: "达到发布门槛",
  horizon: "周期",
  label: "标签",
  pairs: "映射对",
  evidence_backed_pairs: "有证据支持对",
  directional_pairs_in_horizon: "方向对",
  requirement: "要求",
  requirement_met: "是否满足",
  scope: "范围",
  family: "模型家族",
  version_count: "指纹版本数",
  archived_selected_signals: "旧指纹入选",
  current_scored_signals: "当前评分样本",
  current_selected_signals: "当前入选样本",
  current_selected_signal_days: "当前入选信号日",
  family_scored_signals: "同家族评分样本",
  family_selected_signals: "同家族入选样本",
  family_selected_signal_days: "同家族入选信号日",
  selected: "已选",
  unselected: "未选",
  recorded: "已记录",
  valid_score: "有效评分",
  valid_score_signals: "有效评分样本",
  proxy_mapped_signals: "有行情代理样本",
  theme_follow_rate: "72小时主题复现",
  theme_follow_samples: "已观察满72小时样本",
  theme_follow_pending_samples: "待观察样本",
  theme_follow_unique_days: "成熟信号自然日",
  theme_follow_sample_sufficient: "主题复现资格",
  win_rate: "胜率",
  win_rate_ci95: "胜率近似95%CI",
  unique_days: "独立结果日",
  effective_days: "有效日数",
}

const PENDING_METRIC = "待积累"
const METRIC_MIN_SAMPLES = 30
const METRIC_MIN_DAYS = 30
const RETURN_AVERAGE_RE = /^((?:clustered_)?(?:t[0-2]_)?)avg_(signal|excess)_return_pct$/

type MetricQualification = { flag: string; samples: string; days: string }

function metricQualification(key: string): MetricQualification | null {
  if (key === "win_rate" || key === "win_rate_ci95") {
    return { flag: "sample_sufficient", samples: "samples", days: "unique_days" }
  }
  if (key.endsWith("_win_rate_ci95")) {
    const base = key.slice(0, -"_win_rate_ci95".length)
    return {
      flag: `${base}_sample_sufficient`,
      samples: `${base}_samples`,
      days: `${base}_unique_days`,
    }
  }
  if (key.endsWith("_win_rate")) {
    const base = key.slice(0, -"_win_rate".length)
    return {
      flag: `${base}_sample_sufficient`,
      samples: `${base}_samples`,
      days: `${base}_unique_days`,
    }
  }
  const match = RETURN_AVERAGE_RE.exec(key)
  if (match) {
    const prefix = `${match[1]}${match[2]}`
    return {
      flag: `${prefix}_return_sample_sufficient`,
      samples: `${prefix}_return_samples`,
      days: `${prefix}_return_unique_days`,
    }
  }
  if (key === "theme_follow_rate") {
    return {
      flag: "theme_follow_sample_sufficient",
      samples: "theme_follow_samples",
      days: "theme_follow_unique_days",
    }
  }
  return null
}

function metricEligible(row: Record<string, unknown>, spec: MetricQualification): boolean {
  if (row[spec.flag] !== true) return false
  const hasSamples = Object.prototype.hasOwnProperty.call(row, spec.samples)
  const hasDays = Object.prototype.hasOwnProperty.call(row, spec.days)
  if (!hasSamples && !hasDays) return true
  if (!hasSamples || !hasDays) return false
  const samples = row[spec.samples]
  const days = row[spec.days]
  return (
    typeof samples === "number"
    && Number.isInteger(samples)
    && samples >= METRIC_MIN_SAMPLES
    && typeof days === "number"
    && Number.isInteger(days)
    && days >= METRIC_MIN_DAYS
  )
}

function maskedValue(row: Record<string, unknown>, key: string): unknown {
  const qualification = metricQualification(key)
  if (!qualification) return row[key]
  return metricEligible(row, qualification) ? row[key] : PENDING_METRIC
}

function displayRow(row: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const key of Object.keys(row)) {
    out[key] = maskedValue(row, key)
  }
  return out
}

function valueText(obj: Record<string, unknown>, key: string): string {
  return scalar(obj[key])
}

function labelValue(value: string, labels: Record<string, string>): string {
  return labels[value] ?? value
}

const historyLabel = computed(() => labelValue(scalar(score.value.history_status), {
  ready: "历史窗口覆盖",
  accumulating: "历史样本积累中",
  legacy: "仅旧缓存预览",
}))
const optimizationValue = computed(() => asRecord(score.value.optimization))
const mappingOptimizationValue = computed(() => asRecord(mapping.value.optimization))
const overviewPaths = computed<Array<{ key: string; label: string; count: number }>>(() => {
  const paths = asRecord(overview.value?.final_paths)
  return Object.entries(paths)
    .filter(([, value]) => typeof value === "number")
    .map(([key, value]) => ({ key, label: PATH_LABELS[key] ?? key, count: Number(value) }))
})
const overviewTotal = computed(() => overviewPaths.value.reduce((total, item) => total + item.count, 0))
const buckets = computed<Array<{ title: string; rows: Array<{ key: string; label: string; value: string }> }>>(() =>
  (Array.isArray(score.value.buckets) ? score.value.buckets : []).map((raw) => {
    const row = asRecord(raw)
    return { title: scalar(row.bucket), rows: recordEntries(displayRow(row)) }
  }),
)
const themes = computed<Array<{ title: string; rows: Array<{ key: string; label: string; value: string }> }>>(() => {
  const map = asRecord(score.value.theme_win_rates)
  return Object.entries(map).slice(0, 20).map(([theme, raw]) => ({
    title: theme,
    rows: recordEntries(displayRow(asRecord(raw))),
  }))
})
const relationRows = computed(() => (Array.isArray(mapping.value.relation_rows) ? mapping.value.relation_rows : []).map((raw) => {
  const row = asRecord(raw)
  return { title: scalar(row.label), entries: recordEntries(row) }
}))
const horizons = computed(() => (Array.isArray(mapping.value.horizons) ? mapping.value.horizons : []).map((raw) => {
  const row = asRecord(raw)
  return { title: scalar(row.horizon), entries: recordEntries(row) }
}))
const historicalContracts = computed(() => {
  const list = Array.isArray(mapping.value.historical_contracts) ? mapping.value.historical_contracts : []
  return list.slice(0, 8).map((raw) => {
    const row = asRecord(raw)
    return {
      title: `${scalar(row.strategy_version)} × ${scalar(row.mapping_version)}`,
      entries: recordEntries(row).filter((item) => !["strategy_version", "mapping_version", "horizons"].includes(item.key)),
    }
  })
})
const cohortHistory = computed(() => recordEntries(score.value.cohort_history))
const controlCohort = computed(() => recordEntries(score.value.control_cohort))
const scoreFunnel = computed(() => recordEntries(score.value.eligibility_funnel))
const mappingFunnel = computed(() => recordEntries(mapping.value.eligibility_funnel))
const scoreOptimization = computed(() => recordEntries(optimizationValue.value))
const mappingOptimization = computed(() => recordEntries(mappingOptimizationValue.value))

const stateLabel = computed(() => {
  if (!quality.value) return ""
  return quality.value.state === "stale" ? "快照已过期，仅供参考" : "当前有效"
})

function errorText(value: unknown): string {
  if (value instanceof ReadingApiError) {
    if (value.status === 503) {
      if (value.code === "model_quality_invalidated") return "反馈已使当前质量快照失效，等待重新计算；今日与事件仍可正常使用。"
      return "模型质量快照暂不可用，等待下一次计算发布；今日与事件仍可正常使用。"
    }
    if (value.status === 429) return "查询较多，请稍后再试。"
  }
  return "模型质量读取失败，请稍后重试。"
}

async function loadQuality(): Promise<void> {
  controller?.abort()
  const current = ++seq
  const own = new AbortController()
  controller = own
  loading.value = true
  error.value = null
  try {
    const result = await fetchQuality(own.signal)
    if (current !== seq || own.signal.aborted) return
    quality.value = result
  } catch (value) {
    if (current !== seq || own.signal.aborted) return
    error.value = errorText(value)
    quality.value = null
  } finally {
    if (current === seq) loading.value = false
  }
}

void loadQuality()
onUnmounted(() => controller?.abort())

function retry(): void {
  void loadQuality()
}
</script>

<template>
  <div class="pb-8">
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 pb-3.5 pt-5 lg:pb-[22px] lg:pt-7">
      <h1 class="font-serif text-[30px] font-bold leading-[1.32] tracking-[0.03em] lg:text-[42px]">
        模型质量<small class="hidden pl-4 align-middle font-sans text-[11px] font-medium tracking-[0.16em] text-muted lg:inline">MODEL QUALITY</small>
      </h1>
      <div class="flex flex-wrap items-center gap-3 text-[13px] text-muted">
        <RouterLink to="/events?scope=mapped" class="link touch-target inline-flex min-h-11 items-center font-semibold" data-testid="quality-events-link">查看映射样本 →</RouterLink>
      </div>
    </div>

    <p v-if="loading && !quality" class="border-t-2 border-navy py-8 text-sm text-muted" role="status" data-testid="quality-loading">正在读取已发布的质量汇总…</p>
    <div v-else-if="error" class="border-t-2 border-navy py-8 text-sm text-muted" role="status" data-testid="quality-unavailable">
      <p>{{ error }}</p>
      <button type="button" class="link touch-target mt-2 font-semibold" @click="retry">立即重试</button>
      <RouterLink to="/" class="link ml-3 font-semibold">返回今日</RouterLink>
      <RouterLink to="/events" class="link ml-3 font-semibold">查看事件</RouterLink>
    </div>
    <template v-else-if="quality">
      <div v-if="quality.state === 'stale'" class="mb-3 border-l-[3px] border-accent bg-alert px-4 py-3 text-sm" data-testid="quality-stale">
        质量快照已过期（生成于 {{ quality.generated_at }}），当前仅展示上次已发布结果，请等待下一次计算发布。
      </div>
      <div class="border-t-2 border-navy py-3 text-[13px] text-muted">
        <span class="font-semibold text-ink" data-testid="quality-state">{{ stateLabel }}</span>
        <span> · 生成 {{ quality.generated_at }} · 发布 {{ quality.published_at }}</span>
        <span class="block mt-1">评分策略 {{ quality.strategy_version }} · 映射契约 {{ quality.mapping_version }}</span>
      </div>

      <section class="mb-5 border-t border-rule pt-4" aria-labelledby="quality-overview-heading">
        <h2 id="quality-overview-heading" class="text-xl font-semibold">处理概览与解释质量</h2>
        <div class="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div class="rounded border border-rule p-3 text-[13px] leading-relaxed">
            <h3 class="text-base font-semibold">近 24 小时处理汇总</h3>
            <p v-if="!overview?.available" class="mt-2 text-muted" data-testid="quality-overview-unavailable">处理状态未知：该快照尚未接入或无法读取处理汇总。</p>
            <template v-else>
              <p class="mt-2 text-muted">汇总采集时间：{{ overview.observed_at ?? "未知" }}（处理汇总开始采集时间，不是页面打开时间）。</p>
              <p class="mt-1">模型调用：调用尝试 {{ overview.transport_attempts }} 次 · 成功 {{ overview.transport_succeeded }} 次 · 失败 {{ overview.transport_failed }} 次。</p>
              <p class="mt-1">输出校验：校验尝试 {{ overview.validation_attempts }} 次；调用成功不表示输出正确。</p>
              <p class="mt-1">基础评分记录：</p>
              <ul class="mt-1 grid grid-cols-1 gap-x-4 gap-y-0.5 pl-4 text-muted sm:grid-cols-2">
                <li v-for="item in overviewPaths" :key="item.key">{{ item.label }} {{ item.count }} 条</li>
              </ul>
              <p class="mt-1 text-muted" data-testid="quality-overview-total">基础评分记录合计 {{ overviewTotal }} 条。</p>
              <p class="mt-2 text-muted">调用次数、校验尝试与基础评分记录为不同计量单位，不能组成逐条对应的通过率漏斗；保守中性不是模型错误率。</p>
            </template>
          </div>
          <div class="rounded border border-rule p-3 text-[13px] leading-relaxed">
            <h3 class="text-base font-semibold">解释质量状态</h3>
            <p class="mt-2"><span class="font-semibold">{{ quality.explanation_quality.label }}</span>（{{ quality.explanation_quality.status }}）</p>
            <p class="mt-1 text-muted">{{ quality.explanation_quality.note }}</p>
            <p class="mt-2 text-muted">本页只读取公开白名单汇总，不包含文章级诊断、原始正文、模型身份、错误明细或管理链接。</p>
          </div>
        </div>
      </section>

      <section class="mb-5 border-t border-rule pt-4" aria-labelledby="quality-posterior-heading">
        <h2 id="quality-posterior-heading" class="text-xl font-semibold">90 日评分与个股映射后验</h2>
        <div class="mt-3 grid grid-cols-2 gap-2.5 text-[13px] lg:grid-cols-4">
          <div class="rounded border border-rule p-3"><div class="text-muted">历史窗口</div><div class="mt-1 font-semibold">{{ valueText(score, "actual_start_date") }} 至 {{ valueText(score, "actual_end_date") }}</div><div class="text-muted">请求 {{ valueText(score, "requested_days") ?? valueText(score, "days") }} 天 · 实际 {{ valueText(score, "actual_window_days") }} 天 · {{ historyLabel }}</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">样本覆盖与成熟度</div><div class="mt-1 font-semibold">{{ valueText(score, "deduped_samples") }} 条样本</div><div class="text-muted">原始 {{ valueText(score, "raw_samples") }} · 自然日 {{ valueText(score, "unique_signal_days") }} · 统计门槛 {{ valueText(score, "min_statistical_samples") }} 条 / {{ valueText(score, "min_independent_result_days") }} 日</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">行情代理覆盖</div><div class="mt-1 font-semibold">{{ valueText(score, "proxy_coverage") }}%</div><div class="text-muted">主题映射覆盖 {{ valueText(score, "theme_mapping_coverage") }}% · 主题未知 {{ valueText(score, "theme_unknown_samples") }} 条</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">个股映射后验</div><div class="mt-1 font-semibold">{{ valueText(mapping, "status_label") }}</div><div class="text-muted">入选 {{ valueText(mapping, "selected_signals") }} · 正式映射 {{ valueText(mapping, "formal_pairs") }} 对 · 方向 {{ valueText(mapping, "directional_pairs") }} 对</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">证据与覆盖</div><div class="mt-1 font-semibold">证据完备率 {{ valueText(mapping, "evidence_coverage") }}%</div><div class="text-muted">明确映射覆盖 {{ valueText(mapping, "formal_mapping_coverage") }}% · 事件 {{ valueText(mapping, "unique_events") }} · 证券 {{ valueText(mapping, "unique_securities") }}</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">调参资格（评分阈值）</div><div class="mt-1 font-semibold">{{ valueText(optimizationValue, "stage_label") }}</div><div class="text-muted">{{ valueText(optimizationValue, "recommendation") }}</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">调参资格（映射策略）</div><div class="mt-1 font-semibold">{{ valueText(mappingOptimizationValue, "stage_label") }}</div><div class="text-muted">{{ valueText(mappingOptimizationValue, "recommendation") }}</div></div>
          <div class="rounded border border-rule p-3"><div class="text-muted">研究与映射口径</div><div class="mt-1 font-semibold">{{ valueText(score, "selection_policy") }}</div><div class="text-muted">最低分 {{ valueText(score, "min_score") }} · 行情代理覆盖率 {{ valueText(score, "proxy_coverage") }}% · 证据完备率 {{ valueText(mapping, "evidence_coverage") }}% · 仅事后关联，不代表未来表现</div></div>
        </div>
        <p class="mt-2 text-[13px] text-muted">样本达标不代表模型质量合格；调参资格只表示统计条件，仍需结果日分块留出验证，系统不会自动应用参数。</p>
        <RouterLink to="/events?scope=mapped" class="link touch-target mt-2 inline-flex min-h-11 items-center text-sm font-semibold">查看映射样本与事件证据 →</RouterLink>
      </section>

      <details class="rounded border border-rule p-3 text-[13px] leading-relaxed" data-testid="quality-research">
        <summary class="cursor-pointer text-base font-semibold">研究区 · 完整市场指标、历史比较与资格明细（默认折叠）</summary>
        <div class="mt-4 space-y-5">
          <section>
            <h3 class="text-base font-semibold">评分分层 · 完整市场指标</h3>
            <p v-if="buckets.length === 0" class="mt-1 text-muted">暂无评分分层指标。</p>
            <div v-for="bucket in buckets" :key="bucket.title" class="mt-3 rounded border border-rule p-3">
              <h4 class="font-semibold">{{ bucket.title }}</h4>
              <dl class="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2 lg:grid-cols-3">
                <template v-for="item in bucket.rows" :key="item.key">
                  <div class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd class="min-w-0 break-words">{{ item.value }}</dd></div>
                </template>
              </dl>
            </div>
          </section>

          <section>
            <h3 class="text-base font-semibold">主题历史后验</h3>
            <p v-if="themes.length === 0" class="mt-1 text-muted">暂无主题后验样本。</p>
            <div v-for="theme in themes" :key="theme.title" class="mt-2 border-t border-rule pt-2">
              <h4 class="font-semibold">{{ theme.title }}</h4>
              <p class="mt-1 text-muted"><template v-for="(item, index) in theme.rows" :key="item.key"><span v-if="index"> · </span>{{ item.label }}：{{ item.value }}</template></p>
            </div>
          </section>

          <section>
            <h3 class="text-base font-semibold">映射后验明细</h3>
            <div v-if="mappingOptimization.length" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">映射策略调参资格</h4>
              <dl class="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2 lg:grid-cols-3">
                <div v-for="item in mappingOptimization" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd class="min-w-0 break-words">{{ item.value }}</dd></div>
              </dl>
            </div>
            <div v-for="row in relationRows" :key="row.title" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">{{ row.title }}</h4>
              <dl class="mt-2 flex flex-wrap gap-x-4 gap-y-1">
                <div v-for="item in row.entries" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd>{{ item.value }}</dd></div>
              </dl>
            </div>
            <div v-for="row in horizons" :key="row.title" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">{{ row.title }}</h4>
              <dl class="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2 lg:grid-cols-3">
                <div v-for="item in row.entries" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd class="min-w-0 break-words">{{ item.value }}</dd></div>
              </dl>
            </div>
            <div v-if="mappingFunnel.length" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">映射资格漏斗</h4>
              <dl class="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2 lg:grid-cols-3">
                <div v-for="item in mappingFunnel" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd class="min-w-0 break-words">{{ item.value }}</dd></div>
              </dl>
            </div>
          </section>

          <section>
            <h3 class="text-base font-semibold">历史比较与调参口径</h3>
            <div v-for="group in [{ title: '评分策略与对照', rows: scoreOptimization }, { title: '评分资格漏斗', rows: scoreFunnel }, { title: '样本账本分层', rows: cohortHistory }, { title: '全分数对照', rows: controlCohort }]" :key="group.title" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">{{ group.title }}</h4>
              <p v-if="group.rows.length === 0" class="mt-1 text-muted">未提供。</p>
              <dl v-else class="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2 lg:grid-cols-3">
                <div v-for="item in group.rows" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd class="min-w-0 break-words">{{ item.value }}</dd></div>
              </dl>
            </div>
            <div v-for="contract in historicalContracts" :key="contract.title" class="mt-2 rounded border border-rule p-3">
              <h4 class="font-semibold">{{ contract.title }}</h4>
              <dl class="mt-2 flex flex-wrap gap-x-4 gap-y-1">
                <div v-for="item in contract.entries" :key="item.key" class="flex gap-2"><dt class="text-muted">{{ item.label }}</dt><dd>{{ item.value }}</dd></div>
              </dl>
            </div>
            <p v-if="valueText(score, 'note') !== '—'" class="mt-3 text-muted">{{ valueText(score, "note") }}</p>
            <p class="mt-2 text-muted">发布门槛：映射已结算方向样本 ≥ {{ valueText(mapping, "min_mapping_samples") }}、独立事件 ≥ {{ valueText(mapping, "min_independent_events") }}、独立结果交易日 ≥ {{ valueText(mapping, "min_independent_result_days") }}、证券 ≥ {{ valueText(mapping, "min_securities") }}。</p>
            <p class="mt-1 text-muted">任何历史统计仅描述过去关联，不预测未来表现，不构成投资建议。</p>
          </section>
        </div>
      </details>
    </template>
  </div>
</template>
