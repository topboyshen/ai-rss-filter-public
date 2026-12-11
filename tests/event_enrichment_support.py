"""Frozen event evidence and the shared equity master used by mapping tests."""

import hashlib

from db.event_core import resolve_or_create_event, upsert_event_evidence, upsert_security


def seed_chip_equity(conn):
    return upsert_security(
        conn,
        exchange="SSE",
        ticker="688256",
        name="寒武纪",
        security_id="SSE:688256",
        asset_type="equity",
        aliases=["寒武纪", "688256"],
        now=100,
    )


def _seed_event(
    conn,
    key,
    title,
    source,
    occurred_at,
    *,
    priority=8.6,
    excerpt="",
    snapshot_text=None,
    direction="看多",
    legacy=False,
):
    event_id = resolve_or_create_event(
        conn,
        {"article_url_sha256": key},
        title=title,
        event_type="AI算力",
        direction=direction,
        priority=priority,
        occurred_at=occurred_at,
        available_at=occurred_at + 60,
        strategy_version="strategy-v1",
        model_version="model-v1",
        now=occurred_at + 60,
    )
    from core.source_contract import ARTICLE_CLAIM_PREFIX

    # Explicit publisher-body fixtures are historical contract inputs. Ordinary
    # new titles use the real title-only identity, not a marker on AI excerpts.
    legacy = legacy or bool(excerpt) or (snapshot_text is not None and snapshot_text != title)
    snapshot = ((title + "\n" + excerpt if legacy else title) if snapshot_text is None else snapshot_text).strip()
    digest = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
    upsert_event_evidence(
        conn,
        event_id,
        source_uri=source,
        claim_key=f"article:{key}" if legacy else ARTICLE_CLAIM_PREFIX + digest,
        claim_text=title,
        excerpt=excerpt,
        snapshot_text=snapshot,
        snapshot_hash=digest,
        stance="supports",
        reliability=0.88,
        announcement_at=occurred_at,
        observed_at=occurred_at + 60,
        now=occurred_at + 60,
    )
    return event_id
