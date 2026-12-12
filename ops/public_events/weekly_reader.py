"""Request-local weekly optimizations for the pinned public reader only."""
from importlib.util import module_from_spec


def _private_copy(module):
    # Execute the pinned module with its own globals, leaving sys.modules and
    # the daily endpoint's functions untouched even during concurrent reads.
    spec = module.__spec__
    private = module_from_spec(spec)
    spec.loader.exec_module(private)
    return private


def _classifier(daily, classify):
    def classify_week(group, lookback, *, headline_keys=None):
        # No history, reposts or corrections to reconcile in this common case.
        # Delegate ambiguous and multi-row groups to the original classifier.
        if (headline_keys is not None and len(group["today"]) == 1
                and not group["prior"] and not any(k in lookback for k in headline_keys)):
            row = group["today"][0]
            if not daily._correction_kind(row):
                pending = bool(daily._PENDING_RE.search(row["claim_text"]))
                return {
                    "history": [], "fresh": [row], "corrections": [], "denials": [],
                    "prior_support": [], "background_corrections": [],
                    "pending_language": pending, "block": "pending" if pending else "new",
                }
        return classify(group, lookback, headline_keys=headline_keys)

    return classify_week


def _ordered_events(load):
    # Downstream lookups use event_id, never the order of this metadata dict.
    def by_id(conn, event_ids):
        return load(conn, sorted(event_ids))
    return by_id


def weekly_reader(stock):
    """Keep the stock time window, SQL, pagination, rendering and deadlines."""
    weekly = _private_copy(stock)
    daily = weekly.daily = _private_copy(stock.daily)
    # Reuse the image's history fast path. The original module still calls the
    # stock markup parser for entities and tags, so this cannot recurse.
    daily.plain_text_from_markup = stock._weekly_plain_text
    # The default week and its lookback exceed the daily helper's 8192 entries.
    # The existing report context clears both bounded LRUs in its finally block.
    daily._TEXT_CACHE_SIZE = 24_576
    weekly._classify_week = _classifier(daily, weekly._classify_week)
    daily._load_event_rows = _ordered_events(daily._load_event_rows)
    return weekly
