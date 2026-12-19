import type { RadarEventDetail, RadarEventSummary } from "../radar"
import { EVENT_IDS } from "./homeFixtures"

const U = {
  chengchuan: EVENT_IDS.chengchuan,
  clarification: EVENT_IDS.clarification,
  beiwang: EVENT_IDS.beiwang,
  jiyuan: EVENT_IDS.jiyuan,
  xingang: EVENT_IDS.xingang,
  zhengji: EVENT_IDS.zhengji,
  songye: EVENT_IDS.songye,
} as const

export const RADAR_EVENT_ORDER: readonly string[] = [
  U.chengchuan,
  U.beiwang,
  U.jiyuan,
  U.clarification,
  U.xingang,
  U.zhengji,
  U.songye,
]

const DISCLAIMER = "相似性仅供回顾，不预测本次结果。"

const OPEN_WINDOW = {
  status: "window_open" as const,
  message: "观察窗口尚未结束",
  samples: [],
  quote: { label: "样本行情", available: false, value: null, change_pct: null, direction: null },
}

const DETAILS: Record<string, RadarEventDetail> = {
  [U.chengchuan]: {
    event_id: U.chengchuan,
    title: "澄川材料披露储能新线试产进度，量产时间仍待确认",
    topic: "储能项目进展",
    state: "新增",
    publisher: "示例市产业通讯",
    score: 8.7,
    collected_at: "2026-12-18T15:12:00+08:00",
    stock: "澄川材料",
    fact: "试制品进入验证阶段。首批产品通过验收的日期尚未披露。",
    original: {
      url: "https://news.example.invalid/trial",
      title: "澄川材料披露储能新线试产进度，量产时间仍待确认",
      publisher: "示例市产业通讯",
      collected_at: "2026-12-18T15:12:00+08:00",
      body: "澄川材料在示例说明会上表示，储能新线已完成设备联调，首批试制品正在验证。后续仍需通过客户验收。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T15:12:00+08:00",
        publisher: "示例市产业通讯",
        title: "澄川材料披露储能新线试产进度，量产时间仍待确认",
        note: "当前证据",
      },
      {
        kind: "prior",
        collected_at: "2026-12-18T09:20:00+08:00",
        publisher: "示例市产业通讯",
        title: "早前进展：储能新线完成设备联调",
        note: "设备完成联调，首批产品准备试制。",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: {
      items: [
        {
          title: "历史对照 · 样本 01",
          note: "此前相似项目也经历了从试制到验收的过程。两条生产线的产品规格不同，不能据此推算本次量产日期。",
        },
      ],
      disclaimer: DISCLAIMER,
    },
  },
  [U.beiwang]: {
    event_id: U.beiwang,
    title: "北湾港新增两条内河航线，首批班次下周开行",
    topic: "内河运输扩容",
    state: "推进",
    publisher: "河湾观察",
    score: 8.1,
    collected_at: "2026-12-18T15:04:00+08:00",
    stock: "北湾港",
    fact: "时刻表已经发布，尚无实际运量。",
    original: {
      url: "https://news.example.invalid/northbay",
      title: "北湾港新增两条内河航线，首批班次下周开行",
      publisher: "河湾观察",
      collected_at: "2026-12-18T15:04:00+08:00",
      body: "北湾港公布了两条连接内河码头的新增航线。首批班次计划于下周开行，装载量将在首航后统计。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T15:04:00+08:00",
        publisher: "河湾观察",
        title: "北湾港新增两条内河航线，首批班次下周开行",
        note: "当前证据",
      },
      {
        kind: "prior",
        collected_at: "2026-12-18T10:10:00+08:00",
        publisher: "河湾观察",
        title: "早前进展：航线试运行计划进入排期",
        note: "航线试运行计划进入排期。",
      },
    ],
    reaction: {
      status: "available",
      message: "观察窗口已结束。样本量较小，仅供回顾。",
      samples: [
        {
          label: "观察窗口 T+1",
          window: "2026-12-18",
          sample_size: 12,
          summary: "样本期内收盘平均变动 +1.24%，样本量较小，不代表未来表现。",
        },
      ],
      quote: {
        label: "样本行情",
        available: true,
        value: "+1.24%",
        change_pct: 1.24,
        direction: "up",
      },
    },
    similar: {
      items: [],
      disclaimer: DISCLAIMER,
    },
  },
  [U.jiyuan]: {
    event_id: U.jiyuan,
    title: "霁原装备完成首批样机测试，客户验收尚未结束",
    topic: "设备验收进度",
    state: "待验证",
    publisher: "示例市产业通讯",
    score: 7.9,
    collected_at: "2026-12-18T13:42:00+08:00",
    stock: "霁原装备",
    fact: "内部测试完成。订单确认和客户验收仍待核实。",
    original: {
      url: "https://news.example.invalid/jiyuan",
      title: "霁原装备完成首批样机测试，客户验收尚未结束",
      publisher: "示例市产业通讯",
      collected_at: "2026-12-18T13:42:00+08:00",
      body: "霁原装备披露，首批样机已通过企业内部测试。客户侧仍需完成多轮验收，具体时间未定。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T13:42:00+08:00",
        publisher: "示例市产业通讯",
        title: "霁原装备完成首批样机测试，客户验收尚未结束",
        note: "当前证据",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: { items: [], disclaimer: DISCLAIMER },
  },
  [U.clarification]: {
    event_id: U.clarification,
    title: "示例市否认储能示范项目已暂停招标",
    topic: "项目招标澄清",
    state: "澄清",
    publisher: "示例市公告栏",
    score: 7.6,
    collected_at: "2026-12-18T14:36:00+08:00",
    stock: null,
    fact: "招标未暂停，结果尚未发布。不要把招标继续理解为已有中标方。",
    original: {
      url: "https://news.example.invalid/clarification",
      title: "示例市否认储能示范项目已暂停招标",
      publisher: "示例市公告栏",
      collected_at: "2026-12-18T14:36:00+08:00",
      body: "示例市发布说明称，储能示范项目招标工作仍按原公告开展。评审结果将在完成后另行公布。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T14:36:00+08:00",
        publisher: "示例市公告栏",
        title: "示例市否认储能示范项目已暂停招标",
        note: "澄清说明",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: { items: [], disclaimer: DISCLAIMER },
  },
  [U.xingang]: {
    event_id: U.xingang,
    title: "新港片区公布仓储设施改造计划，分两期实施",
    topic: "仓储设施改造",
    state: "新增",
    publisher: "河湾观察",
    score: 7.3,
    collected_at: "2026-12-18T11:18:00+08:00",
    stock: null,
    fact: "计划已公布，资金落实与施工进度仍待补充。",
    original: {
      url: "https://news.example.invalid/xingang",
      title: "新港片区公布仓储设施改造计划，分两期实施",
      publisher: "河湾观察",
      collected_at: "2026-12-18T11:18:00+08:00",
      body: "新港片区展示了仓储设施改造方案。第一期重点更新冷链仓储设施，第二期安排暂未公布。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T11:18:00+08:00",
        publisher: "河湾观察",
        title: "新港片区公布仓储设施改造计划，分两期实施",
        note: "当前证据",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: { items: [], disclaimer: DISCLAIMER },
  },
  [U.zhengji]: {
    event_id: U.zhengji,
    title: "示例市公开征集下一年度工业节水项目",
    topic: "节水项目征集",
    state: "新增",
    publisher: "示例市公告栏",
    score: 7.1,
    collected_at: "2026-12-18T10:26:00+08:00",
    stock: null,
    fact: "征集已经开始，入围名单尚待评审。",
    original: {
      url: "https://news.example.invalid/water-saving",
      title: "示例市公开征集下一年度工业节水项目",
      publisher: "示例市公告栏",
      collected_at: "2026-12-18T10:26:00+08:00",
      body: "示例市启动工业节水项目公开征集，拟覆盖流程改造及水循环设备更新。申报结束后统一评审。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T10:26:00+08:00",
        publisher: "示例市公告栏",
        title: "示例市公开征集下一年度工业节水项目",
        note: "当前证据",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: { items: [], disclaimer: DISCLAIMER },
  },
  [U.songye]: {
    event_id: U.songye,
    title: "松野电气完成配电改造项目首批设备交付",
    topic: "配电设备交付",
    state: "推进",
    publisher: "远汀简讯",
    score: 8.6,
    collected_at: "2026-12-18T15:35:00+08:00",
    stock: "松野电气",
    fact: "首批已交付，尚待安装与验收。",
    original: {
      url: "https://news.example.invalid/songye",
      title: "松野电气完成配电改造项目首批设备交付",
      publisher: "远汀简讯",
      collected_at: "2026-12-18T15:35:00+08:00",
      body: "松野电气发布项目进度说明，首批配电设备已经交付。后续安装与验收安排将单独公布。",
    },
    evidence: [
      {
        kind: "current",
        collected_at: "2026-12-18T15:35:00+08:00",
        publisher: "远汀简讯",
        title: "松野电气完成配电改造项目首批设备交付",
        note: "当前证据",
      },
    ],
    reaction: OPEN_WINDOW,
    similar: { items: [], disclaimer: DISCLAIMER },
  },
}

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

export function radarEventSummaries(): RadarEventSummary[] {
  return RADAR_EVENT_ORDER.map((id) => {
    const d = DETAILS[id]!
    return {
      event_id: d.event_id,
      title: d.title,
      topic: d.topic,
      state: d.state,
      publisher: d.publisher,
      score: d.score,
      collected_at: d.collected_at,
      stock: d.stock,
    }
  })
}

export function radarEventDetail(eventId: string): RadarEventDetail | null {
  const detail = DETAILS[eventId]
  return detail ? clone(detail) : null
}
