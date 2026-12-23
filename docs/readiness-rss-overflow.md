# Readiness: bounded RSS overflow as explicit sampling

Per-source entry caps limit how many entries one feed adds to a refresh.
Entries refused by a cap are not errors, but they are not automatically
sampling either. The readiness flag accepts them as sampling only when the
persisted refresh attempt carries an explicit reason breakdown showing that
**every** unadmitted tail entry was refused by that per-source cap.

## Configuration

```yaml
readiness:
  accept_rss_overflow: false
```

The flag defaults to false. Set it to true only after reviewing the cap values.

## Classification

Each refresh attempt persists `rss_overflow_unadmitted_reasons`: a count map
using the existing reconciliation reason codes:

- `overflow_source_limit`: the configured per-source cap refused the entry.
  This is the only reason that may become bounded sampling.
- Tail storage failures: `overflow_journal_full` (capacity exhausted),
  `overflow_storage_busy` (lock busy), `overflow_storage_unavailable` (write
  failure), `overflow_journal_invalid` / `overflow_journal_quarantined` /
  `overflow_invalid_payload` (damaged or invalid journal), and
  `overflow_duplicate_read_failed`.
- `overflow_unknown`: the reason was lost.

The reason map must be complete and must sum to `rss_overflow_unadmitted`.
Missing, malformed, unknown, mixed (cap plus storage) or inconsistent reasons
stay failures and never become sampling.

## Behavior

A refresh whose pending work is all durably queued (no unadmitted scoring or
overflow) advances the full-refresh clock and stays ready in both modes.

With `accept_rss_overflow: true`:

- Only a complete `overflow_source_limit` breakdown may keep a partial refresh
  complete (`collection_complete=true`) and advance `last_full_refresh`.
- `/readiness` then keeps `degraded=false`, exposes the counts in
  `live_queue` (`rss_overflow_unadmitted`, `rss_overflow_cap_sampled`,
  `rss_overflow_unadmitted_failures`) and adds
  `warnings=["rss_overflow_sampled"]`.
- `/metrics` still exposes:
  - `ai_filter_rss_overflow_pending`
  - `ai_filter_rss_overflow_unadmitted`
- Every tail storage failure, missing/unknown reason or mixed cause still
  degrades readiness and returns HTTP 503 on `/readiness?strict=1`, even when
  the flag is true.
- Unadmitted scoring (`score_deferred_unadmitted`), source failures, terminal
  unscored entries, missing-verdict isolation and failed refreshes still
  degrade readiness.

With the flag false, an unadmitted tail entry with any reason, including
`overflow_source_limit`, counts as an incomplete collection and returns 503.

## Limits

The flag changes readiness classification only. It does not change feed caps,
scoring, filtering or stored data. Queue admission is still attempted for tail
entries; successful admission is reported as pending queued work (the healthy
queue case), and failed admission is always reported with its storage reason.
Draining the queue does not prove that never-admitted entries returned: only a
later refresh that re-reads the source resolves an unadmitted snapshot. A high
overflow count stays visible for capacity review.
