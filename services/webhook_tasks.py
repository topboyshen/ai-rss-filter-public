"""Normalize Miniflux deliveries and score webhook batches through the common processor."""

import hashlib
import inspect
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core.article_identity import (
    MAX_READER_URL_CHARS, bound_identity_url, legacy_per_item_link,
    per_item_link, reader_article_url, shared_section_urls,
)
from core.config import config
from core.processor import (
    SCORE_DEFERRED_REASON, SCORE_MISSING_VERDICT_REASON,
    SCORE_TERMINAL_UNSCORED_REASON, _coerce_entry_epoch, process_entry,
)
from core.prompts import resolve_prompt
from core.scorer import Scorer
from core.user_feedback import resolve_scoring_contract
from db.database import DB
from services.news_processing_trace import processing_origin
from services.natural_scoring import (
    CommittedVerdictUnavailable, ContinuationCompletedWithoutVerdict,
)
from utils.environment import bounded_env_int
from utils.helpers import clean_html, plain_text_from_markup

logger = logging.getLogger(__name__)


def _cfg():
    return config.cfg


_webhook_max_entries = bounded_env_int("MAX_ENTRIES_PER_WEBHOOK", 50, 1, 100)
_webhook_task_deadline_seconds = bounded_env_int(
    "WEBHOOK_TASK_DEADLINE_SECONDS", 300, 30, 1800
)

_MAX_TITLE_CHARS = 512
_MAX_URL_CHARS = 2048
_MAX_CONTENT_BYTES = 20 * 1024

_SQLITE_LOCKED = "sqlite_database_locked"
_SCORE_BUDGET_RETRY = "score_budget_retry"
_SCORE_TRANSPORT_RETRY = "score_transport_retry"
_BATCH_DEADLINE_PROGRESS = "batch_deadline_progress"
_WEBHOOK_PARTIAL = "webhook_terminal_unscored"
_DELIVERY_CONTRACT_CHANGED = "delivery_contract_changed"


def _is_sqlite_locked(exc: BaseException | None) -> bool:
    """Recognize primary and extended contention codes, including wrapped errors."""
    for _ in range(8):
        if exc is None:
            break
        if isinstance(exc, sqlite3.OperationalError):
            code = getattr(exc, "sqlite_errorcode", None)
            if isinstance(code, int):
                if (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    return True
            elif str(exc).lower().split(":", 1)[0] in (
                "database is locked", "database table is locked", "database schema is locked",
            ):
                return True
        exc = exc.__cause__ or exc.__context__
    return False


@dataclass(frozen=True)
class WebhookBatchProgress:
    """Resume a claimed batch and durably checkpoint each completed entry."""

    deadline: float = field(
        default_factory=lambda: time.monotonic() + _webhook_task_deadline_seconds
    )
    checkpoint: Callable[..., None] | None = None
    next_entry_index: int = 0
    passed: int = 0
    filtered: int = 0
    terminal: int = 0
    receipt_contract: str | None = None
    received_at: int | None = None
    delivery_digest: str = ""


def _clip_text(value: Any, max_chars: int) -> str:
    return str(value or "").strip()[:max_chars]


def _clip_utf8(value: Any, max_bytes: int) -> str:
    raw = str(value or "").strip().encode("utf-8")
    if len(raw) <= max_bytes:
        return raw.decode("utf-8")
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def delivery_strategy() -> str:
    return str(resolve_scoring_contract(_cfg()).get("scoring_strategy_version") or "unknown")


def _queue_committed_dashboard_inputs() -> None:
    from services.dashboard_snapshot_updates import enqueue_pending_realtime_snapshot

    enqueue_pending_realtime_snapshot()


def _record_webhook_feed_health(
    feed_url: str, feed_name: str, passed_count: int, filtered_count: int,
    terminal_count: int = 0, delivery_digest: str = "",
) -> None:
    """Update feed_health in the same idempotent settlement as the delivery."""
    try:
        DB.update_feed_health(
            url=feed_url,
            name=feed_name,
            response_time_ms=0,
            success=not terminal_count,
            articles_total=passed_count + filtered_count + terminal_count,
            articles_passed=passed_count,
            avg_score=None,
            error=f"终止未评分 {terminal_count} 条" if terminal_count else None,
            delivery_digest=delivery_digest,
        )
    except Exception as e:
        logger.error("[Webhook] Failed to update feed_health: %s", e)
        raise


def _checkpoint_terminal_entry(
    callback, entry_index, link, cfg, passed, filtered, *,
    outcome=SCORE_TERMINAL_UNSCORED_REASON,
) -> None:
    if callback is None:
        raise RuntimeError("negative entry requires a durable batch checkpoint")
    strategy = str(cfg.get("scoring_strategy_version") or "").strip()
    callback(entry_index + 1, passed, filtered, terminal_outcome={
        "entry_index": entry_index,
        "article_key": hashlib.sha256(f"{link.strip()}\0{strategy}".encode()).hexdigest(),
        "strategy_version": strategy,
        "outcome": outcome,
        "recorded_at": time.time(),
    })


def _finish_webhook_batch(
    feed_url, feed_name, passed, filtered, terminal, *, delivery_digest: str = "",
) -> bool | str:
    # Ingestion is not a full source sweep and cannot clear a failed refresh.
    if passed + filtered > 0:
        try:
            DB.set_app_meta("last_ingestion", str(int(time.time())))
        except Exception as exc:
            logger.error("[Webhook] Failed to update ingestion timestamp: %s", exc)
    if terminal:
        _record_webhook_feed_health(
            feed_url, feed_name, passed, filtered, terminal,
            delivery_digest=delivery_digest,
        )
    else:
        _record_webhook_feed_health(
            feed_url, feed_name, passed, filtered,
            delivery_digest=delivery_digest,
        )
    logger.info("[Webhook] Batch done: %d passed, %d filtered, %d terminal from %s",
                passed, filtered, terminal, feed_url)
    return _WEBHOOK_PARTIAL if terminal else True


def _process_webhook_entry(wrapper, process_kwargs, progress, entry_index, link, cfg, passed, filtered):
    try:
        outcome = process_entry(wrapper, **process_kwargs)
    except (ContinuationCompletedWithoutVerdict, CommittedVerdictUnavailable):
        _checkpoint_terminal_entry(
            progress.checkpoint, entry_index, link, cfg, passed, filtered,
            outcome=SCORE_MISSING_VERDICT_REASON,
        )
        return (None, SCORE_MISSING_VERDICT_REASON), True
    if outcome[1] == SCORE_MISSING_VERDICT_REASON:
        _checkpoint_terminal_entry(
            progress.checkpoint, entry_index, link, cfg, passed, filtered,
            outcome=SCORE_MISSING_VERDICT_REASON,
        )
        return outcome, True
    return outcome, False


@dataclass(frozen=True)
class _ScoreBudgetRetry:
    retry_at: float


def score_webhook_batch(
    task: dict, *, progress: WebhookBatchProgress | None = None
) -> bool | str | _ScoreBudgetRetry:
    """Process a delivery from its last durable cursor, within its claim deadline."""
    try:
        cfg = resolve_scoring_contract(_cfg(), register_snapshot=True)
        progress = progress or WebhookBatchProgress()
        expected = progress.receipt_contract
        if expected and expected != str(cfg.get("scoring_strategy_version") or "unknown"):
            return _DELIVERY_CONTRACT_CHANGED
        scorer = Scorer()
        few_shot_context = str(cfg.get("_few_shot_context") or "")
        feed_url = DB.canonical_feed_url(cfg, task["feed_url"])
        prompt_text = resolve_prompt(feed_url, cfg)[1]
        notify_threshold = _find_notify_threshold(cfg, feed_url)
        feed_cfg = DB.get_feed_config(cfg, feed_url)
        feed_name = str(feed_cfg.get("name") or "").strip() or feed_url.rsplit("/", 1)[-1]
        passed_count = progress.passed
        filtered_count = progress.filtered
        terminal_count = progress.terminal
        entries = task["entries"]
        deadline = progress.deadline
        progress_callback = progress.checkpoint or (lambda _index, _passed, _filtered: None)

        try:
            accepts_coordination_deadline = (
                "coordination_deadline" in inspect.signature(process_entry).parameters
            )
        except (TypeError, ValueError):
            accepts_coordination_deadline = False

        for entry_index, entry_data in enumerate(
            entries[progress.next_entry_index:], start=progress.next_entry_index
        ):
            if time.monotonic() >= deadline:
                logger.warning(
                    "[Webhook] task deadline reached before entry %d", entry_index
                )
                # Only a successful checkpoint in this claim earns a yield.
                # A repeatedly stalled entry still exhausts ordinary attempts.
                if progress.checkpoint is not None and entry_index > progress.next_entry_index:
                    return _BATCH_DEADLINE_PROGRESS
                return False
            title = plain_text_from_markup(entry_data.get("title", ""))
            link = entry_data.get("url", "") or entry_data.get("link", "")
            content = entry_data.get("content", "") or entry_data.get("summary", "")

            if content and ("<" in content and ">" in content):
                content = clean_html(content)
            # A link can still identify terminated work even when this
            # delivery's title is empty. Let the processor check that identity
            # before its normal invalid-source rejection; never skip its audit.
            if not link:
                progress_callback(entry_index + 1, passed_count, filtered_count)
                continue

            wrapper = _WebhookEntry(
                title, link, content, published_at=entry_data.get("published_at"),
                received_at=progress.received_at, reader_url=str(entry_data.get("reader_url") or ""),
            )
            with processing_origin("webhook"):
                process_kwargs = {
                    "recent_entries": [],
                    "prompt_text": prompt_text,
                    "cfg": cfg,
                    "scorer": scorer,
                    "feed_url": feed_url,
                    "notify_threshold": notify_threshold,
                    "few_shot_context": few_shot_context,
                }
                if accepts_coordination_deadline:
                    process_kwargs["coordination_deadline"] = deadline
                outcome, missing_verdict = _process_webhook_entry(
                    wrapper, process_kwargs, progress, entry_index, link, cfg,
                    passed_count, filtered_count)
            scored_entry, reason = outcome
            if missing_verdict:
                terminal_count += 1
                continue

            if reason == SCORE_DEFERRED_REASON:
                retry_at = getattr(wrapper, "score_budget_retry_at", None)
                if retry_at:
                    return _ScoreBudgetRetry(retry_at)
                return _SCORE_TRANSPORT_RETRY  # nothing persisted; cursor stays
            if reason == SCORE_TERMINAL_UNSCORED_REASON:
                _checkpoint_terminal_entry(
                    progress.checkpoint, entry_index, link, cfg, passed_count, filtered_count,
                )
                terminal_count += 1
                continue
            status = "passed" if scored_entry is not None else "filtered"
            if status == "passed":
                passed_count += 1
            else:
                filtered_count += 1

            logger.info(
                "[Webhook] %s → %s (%s) | '%s'",
                status,
                reason,
                feed_url.rsplit("/", 1)[-1] if "/" in feed_url else feed_url,
                title[:60],
            )

            # Atomic input revisions survive a later batch failure.
            progress_callback(entry_index + 1, passed_count, filtered_count)
        return _finish_webhook_batch(feed_url, feed_name, passed_count, filtered_count, terminal_count, delivery_digest=progress.delivery_digest)
    except Exception as e:
        if _is_sqlite_locked(e):
            # Keep wrapped exceptions (including pending acknowledgements)
            # intact for the dispatcher's capped backoff.
            if progress is not None and progress.checkpoint is not None and not isinstance(e, sqlite3.OperationalError):
                raise
            logger.warning("[Webhook] SQLite busy during scoring; deferring")
            return _SQLITE_LOCKED
        logger.exception("[Webhook] background scorer crashed: %s", e)
        return False
    finally:
        _queue_committed_dashboard_inputs()


# Shared section pages (e.g. the CLS telegraph, which RSSHub hands to
# Miniflux as the URL of every item) get a stable per-item link here.  The
# rule itself lives in ``core.article_identity`` together with the identity
# digest and the NFC text form; extend the list via
# ``webhook_shared_section_urls`` in the config.


_ENTRY_DATE_KEYS = (
    "published_at", "published", "pubDate", "date_published",
    "created_at", "updated_at", "updated",
)


def _entry_published_at(entry: dict) -> int | None:
    for key in _ENTRY_DATE_KEYS:
        published_at = _coerce_entry_epoch(entry.get(key))
        if published_at is not None:
            return published_at
    return None


def _normalized_entry(entry: dict, *, link: str, source_title: str) -> dict:
    content = entry.get("content", "") or entry.get("summary", "")
    if content and "<" in str(content) and ">" in str(content):
        content = clean_html(str(content))
    normalized = {
        "title": _clip_text(source_title, _MAX_TITLE_CHARS),
        "url": link,
        "content": _clip_utf8(content, _MAX_CONTENT_BYTES),
    }
    published_at = _entry_published_at(entry)
    if published_at is not None:
        normalized["published_at"] = published_at
    return normalized


def _normalize_webhook_entries(
    entries: list, cfg: Any, *, ignore_section_tracking: bool = True,
) -> list:
    """Clip/clean Miniflux entries and separate reader targets from keys."""
    shared = shared_section_urls(cfg)
    normalized_entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        source_title = plain_text_from_markup(entry.get("title", ""))
        raw_url = str(entry.get("url", "") or entry.get("link", "")).strip()
        composed = per_item_link(
            entry, raw_url, source_title, shared, bounded=False,
            ignore_tracking=ignore_section_tracking,
        )
        if len(composed) <= _MAX_URL_CHARS:
            normalized_entries.append(
                _normalized_entry(entry, link=composed, source_title=source_title)
            )
            continue
        identity_url = bound_identity_url(composed, _MAX_URL_CHARS)
        reader_url = reader_article_url(composed)
        if reader_url and reader_url == identity_url:
            normalized_entries.append(
                _normalized_entry(entry, link=reader_url, source_title=source_title)
            )
            continue
        if not reader_url:
            raise WebhookPayloadError(
                "article URL exceeds supported reader length", 413,
                max_reader_url_chars=MAX_READER_URL_CHARS,
            )
        item = _normalized_entry(entry, link=reader_url, source_title=source_title)
        item["identity_url"] = identity_url
        item["reader_url"] = reader_url
        normalized_entries.append(item)
    return normalized_entries


def _legacy_normalize_webhook_entries(entries: list, cfg: Any) -> list:
    """Exact pre-D normalization, used only to verify historical durable tasks."""
    shared = shared_section_urls(cfg)
    normalized_entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        source_title = plain_text_from_markup(entry.get("title", ""))
        raw_url = _clip_text(
            entry.get("url", "") or entry.get("link", ""), _MAX_URL_CHARS
        )
        link = _clip_text(
            legacy_per_item_link(entry, raw_url, source_title, shared),
            _MAX_URL_CHARS,
        )
        normalized_entries.append(
            _normalized_entry(entry, link=link, source_title=source_title)
        )
    return normalized_entries


def _legacy_published_at_projection(task: dict) -> dict | None:
    entries = task.get("entries")
    if not isinstance(entries, list):
        return None
    changed = False
    projected = []
    for entry in entries:
        if (
            isinstance(entry, dict)
            and set(entry) == {"title", "url", "content", "published_at"}
        ):
            projected.append({key: entry[key] for key in ("title", "url", "content")})
            changed = True
        else:
            projected.append(entry)
    return {**task, "entries": projected} if changed else None


def _legacy_normalized_delivery_task(payload: dict, cfg: Any) -> dict:
    feed_info = payload.get("feed", {})
    if not isinstance(feed_info, dict):
        feed_info = {}
    entries = _legacy_normalize_webhook_entries(payload["entries"], cfg)
    raw_feed_url = _clip_text(feed_info.get("feed_url", "unknown"), _MAX_URL_CHARS)
    return {"feed_url": DB.canonical_feed_url(cfg, raw_feed_url), "entries": entries}


def delivery_task_variants(
    payload: dict, *, current_task: dict | None = None, cfg: Any = None,
) -> list[dict]:
    """Exact current and documented historical task forms for one raw body."""
    cfg = _cfg() if cfg is None else cfg
    variants: list[dict] = []

    def add(task: dict | None) -> None:
        if not isinstance(task, dict):
            return
        if task not in variants:
            variants.append(task)
        projected = _legacy_published_at_projection(task)
        if projected is not None and projected not in variants:
            variants.append(projected)

    add(current_task)
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        return variants
    current = legacy = None
    try:
        current = normalized_delivery_task(payload, cfg=cfg)
        add(current)
    except Exception:
        pass
    try:
        legacy = _legacy_normalized_delivery_task(payload, cfg)
        add(legacy)
    except Exception:
        pass
    # Between the long-link fix and tracking support, a batch could contain
    # both a full reader URL and an unmodified tracked section. Reconstruct
    # that whole version, never arbitrary mixtures of per-entry rules.
    if current != legacy:
        try:
            add(normalized_delivery_task(payload, cfg=cfg, ignore_section_tracking=False))
        except Exception:
            pass
    return variants


def delivery_task_matches(
    payload: dict, stored_task: dict, *, current_task: dict | None = None,
    cfg: Any = None,
) -> bool:
    """Only exact current/historical normalization may prove a legacy match."""
    if not isinstance(stored_task, dict):
        return False
    return stored_task in delivery_task_variants(
        payload, current_task=current_task, cfg=cfg,
    )


class _WebhookEntry:
    """Minimal entry wrapper compatible with process_entry"""

    def __init__(
        self, title: str, link: str, summary: str = "",
        published_at=None, received_at=None, reader_url: str = "",
    ):
        self.title = title
        self.link = link
        self.summary = summary
        self.published_at = published_at
        self.received_at = received_at
        self.reader_url = reader_url

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class WebhookPayloadError(ValueError):
    def __init__(self, message, status=400, **details):
        super().__init__(message)
        self.payload = {"error": message, **details}
        self.status = status


def normalize_webhook_delivery(body: bytes) -> dict:
    """The one normalization path, frozen once for a controlled transfer."""
    try:
        payload = json.loads(body)
    except Exception as error:
        raise WebhookPayloadError("Invalid JSON") from error
    if not isinstance(payload, dict) or "entries" not in payload:
        raise WebhookPayloadError("Missing entries")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise WebhookPayloadError("entries must be an array")
    if len(entries) > _webhook_max_entries:
        raise WebhookPayloadError("Too many entries", 413, max_entries=_webhook_max_entries)
    return normalized_delivery_task(payload)


def normalized_delivery_task(
    payload: dict, *, cfg: Any = None, ignore_section_tracking: bool = True,
) -> dict:
    """Reconstruct the persisted task, including older deliveries accepted under a larger limit."""
    cfg = _cfg() if cfg is None else cfg
    feed_info = payload.get("feed", {})
    if not isinstance(feed_info, dict):
        feed_info = {}
    normalized_entries = _normalize_webhook_entries(
        payload["entries"], cfg, ignore_section_tracking=ignore_section_tracking,
    )
    raw_feed_url = str(feed_info.get("feed_url", "unknown") or "").strip()
    # Resolve configured aliases before bounding; alias matching must see the
    # original upstream URL, not an already truncated digest wrapper.
    canonical_feed_url = DB.canonical_feed_url(cfg, raw_feed_url)
    # A configured source keeps its resolvable identity even when its URL is
    # longer than the generic unknown-feed bound. Unconfigured values remain
    # bounded as before; no configured threshold silently falls back to 6.0.
    task_feed_url = (
        canonical_feed_url
        if DB.get_feed_config(cfg, canonical_feed_url)
        else bound_identity_url(canonical_feed_url, _MAX_URL_CHARS)
    )
    durable_entries = []
    for item in normalized_entries:
        if "identity_url" not in item:
            durable_entries.append(item)
            continue
        durable = {
            key: value for key, value in item.items()
            if key not in {"identity_url", "reader_url"}
        }
        durable["url"] = item["identity_url"]
        if item.get("reader_url"):
            durable["reader_url"] = item["reader_url"]
        durable_entries.append(durable)
    return {
        "feed_url": task_feed_url,
        "entries": durable_entries,
    }


def _find_notify_threshold(cfg: dict, feed_url: str) -> float:
    return DB.get_feed_thresholds(cfg, feed_url)["notify"]
