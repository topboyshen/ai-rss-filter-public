import { describe, expect, it } from "vitest"
import { parseProgress, progressText } from "@/api/collectionProgress"

const now = 1_798_550_000
const parse = (raw: string | null) => parseProgress(raw, now * 1000)

describe("collection progress", () => {
  it("keeps historical faults separate from current active and staged counts", () => {
    const open = progressText(parse(`v1,${now - 3},1,2,${now},10,4`))
    expect(open).toContain("失败源 1 个，未入队 2 条")
    expect(open).toContain("待评 10 条，暂存 4 条")
    const closed = progressText(parse(`v1,${now - 3},1,2,${now},0,0`))
    expect(closed).toContain("待评队列已清空")
    expect(closed).toContain("失败源 1 个，未入队 2 条")
    expect(closed).not.toContain("全部成功")
  })

  it("never reports a stale, malformed or unavailable queue as drained", () => {
    for (const raw of [null, "v2,1,2,3", "v1,1,1,0", "v1,1,-2,0", "v1,1,1,0,2,0,0",
      `v1,${now},0,0,${now - 100},0,0`, `v1,${now},0,0,${now + 300},0,0`]) {
      expect(progressText(parse(raw))).toContain("当前评分进度未知")
    }
  })
})
