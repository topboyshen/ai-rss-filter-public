export function syntheticOriginal(input: { title: string; source: string; collectedAt: string }) {
  return {
    title: input.title,
    publisher: input.source,
    collected_at: input.collectedAt,
    body: "",
  }
}
