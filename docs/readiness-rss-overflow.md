# Readiness: bounded RSS overflow as sampling

Per-source entry caps limit how many entries one feed can add to a refresh.
Entries refused by the cap are not errors. They stay visible in metrics and
readiness warnings. They must not make the whole collection look incomplete.

## Configuration

```yaml
readiness:
  accept_rss_overflow: false
```

The flag defaults to false. Set it to true only after reviewing the cap values.

## Behavior

With `accept_rss_overflow: true`:

- `rss_overflow_unadmitted` no longer makes a partial refresh degraded.
- `/readiness` keeps `degraded=false` and adds
  `warnings=["rss_overflow_sampled"]` when refused entries exist.
- `/metrics` exposes:
  - `ai_filter_rss_overflow_pending`
  - `ai_filter_rss_overflow_unadmitted`
- Unadmitted scoring (`score_deferred_unadmitted`) still degrades readiness.
- Source errors, terminal unscored entries and failed refreshes still degrade.

With the flag false, the previous behavior is unchanged: bounded overflow
counts as an incomplete collection.

## Limits

This flag changes readiness reporting only. It does not change feed caps,
scoring, filtering or stored data. A high overflow count stays visible for
capacity review.
