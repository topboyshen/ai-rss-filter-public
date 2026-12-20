import type {
  BriefingData,
  EventChangesData,
  HomeResponse,
  NewsData,
  NewsItem,
} from "../types"

export const EVENT_IDS = {
  chengchuan: "11111111-1111-4111-8111-111111111111",
  clarification: "22222222-2222-4222-8222-222222222222",
  beiwang: "33333333-3333-4333-8333-333333333333",
  jiyuan: "44444444-4444-4444-8444-444444444444",
  xingang: "55555555-5555-4555-8555-555555555555",
  zhengji: "66666666-6666-4666-8666-666666666666",
  songye: "77777777-7777-4777-8777-777777777777",
} as const

export const SYNTHETIC_AS_OF = "2026-12-18T15:29:53+08:00"
export const SYNTHETIC_UPDATED_AS_OF = "2026-12-18T15:36:08+08:00"

const trialItem: NewsItem = {
  event_id: EVENT_IDS.chengchuan,
  title: "澄川材料披露储能新线试产进度，量产时间仍待确认",
  url: "https://news.example.invalid/trial",
  source: "示例市产业通讯",
  first_seen_at: "2026-12-18T15:12:00+08:00",
  importance_score: 8.7,
  direction: "中性",
  section: "fresh_strong",
  reason: "新增产线试产属于较强信号；量产时间尚未确认，因此只表示阅读优先级。",
  uncertainty: "现有证据来自公司说明会合成稿，独立来源核验尚未完成。",
}

const beimangItem: NewsItem = {
  event_id: EVENT_IDS.beiwang,
  title: "北湾港新增两条内河航线，首批班次下周开行",
  url: "https://news.example.invalid/northbay",
  source: "河湾观察",
  first_seen_at: "2026-12-18T15:04:00+08:00",
  importance_score: 8.1,
  direction: "中性",
  section: "fresh_observe",
  reason: "航线与班次信息明确，但实际运量仍需观察。",
  uncertainty: "时刻表已发布，尚无实际装载数据。",
}

const jiyuanItem: NewsItem = {
  event_id: EVENT_IDS.jiyuan,
  title: "霁原装备完成首批样机测试，客户验收尚未结束",
  url: "https://news.example.invalid/jiyuan",
  source: "示例市产业通讯",
  first_seen_at: "2026-12-18T13:42:00+08:00",
  importance_score: 7.9,
  direction: "中性",
  section: "fresh_observe",
}

const clarificationItem: NewsItem = {
  event_id: EVENT_IDS.clarification,
  title: "示例市否认储能示范项目已暂停招标",
  url: "https://news.example.invalid/clarification",
  source: "示例市公告栏",
  first_seen_at: "2026-12-18T14:36:00+08:00",
  importance_score: 7.6,
  direction: "中性",
  section: "fresh_observe",
}

const xingangItem: NewsItem = {
  event_id: EVENT_IDS.xingang,
  title: "新港片区公布仓储设施改造计划，分两期实施",
  url: "https://news.example.invalid/xingang",
  source: "河湾观察",
  first_seen_at: "2026-12-18T11:18:00+08:00",
  importance_score: 7.3,
  direction: "中性",
  section: "fresh_observe",
}

const zhengjiItem: NewsItem = {
  event_id: EVENT_IDS.zhengji,
  title: "示例市公开征集下一年度工业节水项目",
  url: "https://news.example.invalid/water-saving",
  source: "示例市公告栏",
  first_seen_at: "2026-12-18T10:26:00+08:00",
  importance_score: 7.1,
  direction: "中性",
  section: "fresh_observe",
}

const songyeItem: NewsItem = {
  event_id: EVENT_IDS.songye,
  title: "松野电气完成配电改造项目首批设备交付",
  url: "https://news.example.invalid/songye",
  source: "远汀简讯",
  first_seen_at: "2026-12-18T15:35:00+08:00",
  importance_score: 8.6,
  direction: "中性",
  section: "fresh_strong",
}

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function newsData(includeSongye: boolean): NewsData {
  const items = includeSongye
    ? [songyeItem, trialItem, beimangItem, jiyuanItem, clarificationItem, xingangItem, zhengjiItem]
    : [trialItem, beimangItem, jiyuanItem, clarificationItem, xingangItem, zhengjiItem]
  return { fresh_count: items.length, fallback_count: 0, items: clone(items) }
}

function briefingData(): BriefingData {
  return clone({
    period_hours: 24,
    themes: [
      {
        theme_display_name: "储能项目进展",
        importance: 8.3,
        direction: "中性",
        source_confirmation: "两条报道分别涉及试产和招标，转载关系未核验。",
        articles: [
          {
            title: trialItem.title,
            url: trialItem.url,
            source: trialItem.source,
            first_seen_at: trialItem.first_seen_at,
          },
        ],
      },
      {
        theme_display_name: "内河运输扩容",
        importance: 8.1,
        direction: "中性",
        source_confirmation: "两条新航线已公布首批班次，实际运量仍需跟踪。",
        articles: [
          {
            title: beimangItem.title,
            url: beimangItem.url,
            source: beimangItem.source,
            first_seen_at: beimangItem.first_seen_at,
          },
        ],
      },
      {
        theme_display_name: "设备验收进度",
        importance: 7.9,
        direction: "中性",
        source_confirmation: "样机完成内部测试，客户侧验收仍在进行。订单确认仍待核实。",
        articles: [
          {
            title: jiyuanItem.title,
            url: jiyuanItem.url,
            source: jiyuanItem.source,
            first_seen_at: jiyuanItem.first_seen_at,
          },
        ],
      },
      {
        theme_display_name: "仓储设施改造",
        importance: 7.3,
        direction: "中性",
        source_confirmation: "第一期拟更新仓储设施，第二期工期尚未确定。",
        articles: [
          {
            title: xingangItem.title,
            url: xingangItem.url,
            source: xingangItem.source,
            first_seen_at: xingangItem.first_seen_at,
          },
        ],
      },
    ],
  })
}

function eventChangesData(cutoff: string): EventChangesData {
  return {
    report_date: "2026-12-18",
    week: "2026-12-14",
    cutoff,
    data_state: "ok",
    data_state_label: "",
    stale: false,
    highlights: [
      {
        event_id: EVENT_IDS.chengchuan,
        title: trialItem.title,
        block: "new",
        block_label: "新增",
        correction_kind: "",
        change: "首次出现（此前 7 天内无同标题记录）",
        background_note: "",
        priority: 8.7,
        latest_at: "2026-12-18T15:12:00+08:00",
        companies: ["澄川材料"],
        sources: [{
          url: trialItem.url,
          publisher: "news.example.invalid",
          observed_at: "2026-12-18T15:12:00+08:00",
        }],
      },
      {
        event_id: EVENT_IDS.jiyuan,
        title: jiyuanItem.title,
        block: "pending",
        block_label: "待验证",
        correction_kind: "",
        change: "待验证：内部测试已完成，客户验收尚未结束",
        background_note: "",
        priority: 7.9,
        latest_at: "2026-12-18T13:42:00+08:00",
        companies: ["霁原装备"],
        sources: [{
          url: jiyuanItem.url,
          publisher: "news.example.invalid",
          observed_at: "2026-12-18T13:40:00+08:00",
        }],
      },
      {
        event_id: EVENT_IDS.beiwang,
        title: beimangItem.title,
        block: "new",
        block_label: "新增",
        correction_kind: "",
        change: "新增进展：公布两条内河航线首批班次",
        background_note: "",
        priority: 8.1,
        latest_at: "2026-12-18T15:04:00+08:00",
        companies: ["北湾港"],
        sources: [{
          url: beimangItem.url,
          publisher: "news.example.invalid",
          observed_at: "2026-12-18T15:04:00+08:00",
        }],
      },
    ],
    corrections: [
      {
        event_id: EVENT_IDS.clarification,
        title: clarificationItem.title,
        block: "correction",
        block_label: "澄清／更正线索",
        correction_kind: "denial",
        change: "今日出现否认/更正：示例市否认储能示范项目已暂停招标",
        background_note: "",
        priority: 7.6,
        latest_at: "2026-12-18T14:36:00+08:00",
        companies: [],
        sources: [{
          url: clarificationItem.url,
          publisher: "news.example.invalid",
          observed_at: "2026-12-18T14:36:00+08:00",
        }],
      },
    ],
  }
}

/** Baseline snapshot (6 news items, as_of 15:29:53). */
export function readyHomeResponse(): HomeResponse {
  return {
    schema_version: 1,
    as_of: SYNTHETIC_AS_OF,
    modules: {
      news: {
        state: "ready",
        generated_at: "2026-12-18T15:29:45+08:00",
        ingestion_state: "complete",
        data: newsData(false),
      },
      briefing: {
        state: "ready",
        generated_at: "2026-12-18T15:29:40+08:00",
        ingestion_state: null,
        data: briefingData(),
      },
      event_changes: {
        state: "ready",
        generated_at: SYNTHETIC_AS_OF,
        ingestion_state: "complete",
        data: eventChangesData("2026-12-18T15:29:50+08:00"),
      },
    },
  }
}

/** Newer snapshot used to demonstrate "有新版本" (7 news items, 15:36). */
export function updatedHomeResponse(): HomeResponse {
  return {
    schema_version: 1,
    as_of: SYNTHETIC_UPDATED_AS_OF,
    modules: {
      news: {
        state: "ready",
        generated_at: "2026-12-18T15:36:05+08:00",
        ingestion_state: "complete",
        data: newsData(true),
      },
      briefing: {
        state: "ready",
        generated_at: "2026-12-18T15:36:02+08:00",
        ingestion_state: null,
        data: briefingData(),
      },
      event_changes: {
        state: "ready",
        generated_at: SYNTHETIC_UPDATED_AS_OF,
        ingestion_state: "complete",
        data: eventChangesData("2026-12-18T15:36:05+08:00"),
      },
    },
  }
}

export function staleHomeResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.news.state = "stale"
  base.modules.briefing.state = "stale"
  base.modules.event_changes.state = "stale"
  return base
}

export function missingBriefingResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.briefing = {
    state: "unavailable",
    generated_at: null,
    ingestion_state: null,
    data: null,
  }
  return base
}

export function partialIngestionResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.news.ingestion_state = "incomplete"
  base.modules.event_changes.ingestion_state = "incomplete"
  return base
}

export function noopIngestionResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.news.ingestion_state = "noop"
  base.modules.event_changes.ingestion_state = "noop"
  return base
}

export function emptyHomeResponse(): HomeResponse {
  return {
    schema_version: 1,
    as_of: SYNTHETIC_AS_OF,
    modules: {
      news: {
        state: "ready",
        generated_at: "2026-12-18T15:29:45+08:00",
        ingestion_state: "complete",
        data: { fresh_count: 0, fallback_count: 0, items: [] },
      },
      briefing: {
        state: "ready",
        generated_at: "2026-12-18T15:29:40+08:00",
        ingestion_state: null,
        data: { period_hours: 24, themes: [] },
      },
      event_changes: {
        state: "ready",
        generated_at: SYNTHETIC_AS_OF,
        ingestion_state: "complete",
        data: {
          report_date: "2026-12-18",
          week: "2026-12-14",
          cutoff: "2026-12-18T15:29:50+08:00",
          data_state: "ok",
          highlights: [],
          corrections: [],
        },
      },
    },
  }
}

export function allUnavailableResponse(): HomeResponse {
  const unavailable = { state: "unavailable" as const, generated_at: null, ingestion_state: null, data: null }
  return {
    schema_version: 1,
    as_of: null,
    modules: {
      news: unavailable,
      briefing: unavailable,
      event_changes: unavailable,
    },
  }
}

export interface SyntheticOriginal {
  title: string
  publisher: string
  collected_at: string
  body: string
}

const ORIGINALS: Record<string, SyntheticOriginal> = {
  "https://news.example.invalid/trial": {
    title: trialItem.title,
    publisher: trialItem.source,
    collected_at: "2026-12-18T15:12:00+08:00",
    body: "澄川材料在示例说明会上表示，储能新线已完成设备联调，首批试制品正在验证。后续仍需通过客户验收。",
  },
  "https://news.example.invalid/clarification": {
    title: clarificationItem.title,
    publisher: clarificationItem.source,
    collected_at: "2026-12-18T14:36:00+08:00",
    body: "示例市发布说明称，储能示范项目招标工作仍按原公告开展。评审结果将在完成后另行公布。",
  },
  "https://news.example.invalid/northbay": {
    title: beimangItem.title,
    publisher: beimangItem.source,
    collected_at: "2026-12-18T15:04:00+08:00",
    body: "北湾港公布了两条连接内河码头的新增航线。首批班次计划于下周开行，装载量将在首航后统计。",
  },
  "https://news.example.invalid/jiyuan": {
    title: jiyuanItem.title,
    publisher: jiyuanItem.source,
    collected_at: "2026-12-18T13:42:00+08:00",
    body: "霁原装备披露，首批样机已通过企业内部测试。客户侧仍需完成多轮验收，具体时间未定。",
  },
  "https://news.example.invalid/xingang": {
    title: xingangItem.title,
    publisher: xingangItem.source,
    collected_at: "2026-12-18T11:18:00+08:00",
    body: "新港片区展示了仓储设施改造方案。第一期重点更新冷链仓储设施，第二期安排暂未公布。",
  },
  "https://news.example.invalid/water-saving": {
    title: zhengjiItem.title,
    publisher: zhengjiItem.source,
    collected_at: "2026-12-18T10:26:00+08:00",
    body: "示例市启动工业节水项目公开征集，拟覆盖流程改造及水循环设备更新。申报结束后统一评审。",
  },
  "https://news.example.invalid/songye": {
    title: songyeItem.title,
    publisher: songyeItem.source,
    collected_at: "2026-12-18T15:35:00+08:00",
    body: "松野电气发布项目进度说明，首批配电设备已经交付。后续安装与验收安排将单独公布。",
  },
}

export function syntheticOriginal(input: {
  url: string
  title: string
  source: string
  collectedAt: string
}): SyntheticOriginal {
  const known = ORIGINALS[input.url]
  if (known) return clone(known)
  return {
    title: input.title,
    publisher: input.source,
    collected_at: input.collectedAt,
    body: "这是合成数据中的原文占位。该条目没有附带更多正文。",
  }
}

const fallbackStrongItem: NewsItem = {
  event_id: null,
  title: "回看样例：储能示范项目公布阶段性验收结果",
  url: "https://news.example.invalid/fallback-strong",
  source: "示例市产业通讯",
  first_seen_at: "2026-12-17T20:15:00+08:00",
  importance_score: 8.6,
  direction: "中性",
  section: "fallback_strong",
}

const fallbackObserveItem: NewsItem = {
  event_id: null,
  title: "回看样例：内河码头更新下一阶段排班安排",
  url: "https://news.example.invalid/fallback-observe",
  source: "河湾观察",
  first_seen_at: "2026-12-17T18:05:00+08:00",
  importance_score: 8.1,
  direction: "中性",
  section: "fallback_observe",
}

/** Same edition with all four server news sections and multiple strong items. */
export function fourSectionHomeResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.news.data = {
    fresh_count: 4,
    fallback_count: 2,
    items: [
      clone(trialItem),
      clone(songyeItem),
      clone(beimangItem),
      clone(jiyuanItem),
      clone(fallbackStrongItem),
      clone(fallbackObserveItem),
    ],
  }
  return base
}

/** Edition containing only the 12–48h fallback sections. */
export function fallbackOnlyHomeResponse(): HomeResponse {
  const base = readyHomeResponse()
  base.modules.news.data = {
    fresh_count: 0,
    fallback_count: 2,
    items: [clone(fallbackStrongItem), clone(fallbackObserveItem)],
  }
  return base
}
