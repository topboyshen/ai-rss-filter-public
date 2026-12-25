"""Read-only round reconciliation exposes safe counts without identities."""
import json

import pytest

from db import database
from scripts import check_continuation_cutover as cutover
from scripts import reconcile_ingestion_round as cli
from services import natural_overflow_staging as staging
from services import natural_score_continuations as journal
from tests.test_natural_score_continuation import pipeline  # noqa: F401


def _attempt(refresh_id):
    return {
        "version": 1,
        "refresh_id": refresh_id,
        "status": "partial",
        "started_at": 100,
        "finished_at": 200,
        "enabled_sources": 2,
        "succeeded_sources": 1,
        "partial_sources": 1,
        "failed_sources": 0,
        "source_unrecognized_entries": 0,
        "source_invalid_entries": 0,
        "source_entries": 5,
        "usable_entries": 5,
        "score_deferred_entries": 0,
        "score_terminal_unscored_entries": 0,
        "entry_errors": 1,
        "score_deferred_unadmitted": 0,
        "rss_overflow_pending": 1,
        "rss_overflow_unadmitted": 1,
        "rss_overflow_staged": 1,
        "rss_overflow_errors": 0,
        "missing_cached_verdict": 1,
        "score_continuations": {
            "attempted": 0, "completed": 0, "deferred": 0,
            "terminal_unscored": 0, "errors": 0, "missing_verdict": 0,
            "remaining": {"total": 0, "active": 0, "due": 0, "terminal": 0},
        },
        "source_results": [{
            "source": "https://private-feed.invalid/secret-token", "status": "partial",
            "source_entries": 5, "usable_entries": 5, "head_entries": 4,
            "rss_overflow_seen": 1, "rss_overflow_unique_entries": 1,
            "rss_overflow_pending": 1, "rss_overflow_unadmitted": 1,
            "rss_overflow_staged": 1, "entry_errors": 1,
            "missing_cached_verdict": 1,
        }],
    }


def _insert_log(refresh_id, suffix, **fields):
    values = {
        "processing_id": "proc-" + suffix,
        "article_key": ("a" * 63) + suffix[-1],
        "link": "https://private-article.invalid/secret-" + suffix,
        "feed_url": "https://private-feed.invalid/secret",
        "strategy_version": "strategy-test",
        "started_at": 100.0,
        "finished_at": 101.0,
        "outcome": "scored",
        "state": "completed",
        "error_type": "",
        "model_attempts": 1,
        "result_returned": 1,
        "trigger_source": "natural_feed",
        "refresh_id": refresh_id,
        "continuation_key": "",
        "continuation_attempt": None,
    }
    values.update(fields)
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO news_processing_logs (processing_id, article_key, link, feed_url, "
            "strategy_version, started_at, finished_at, outcome, state, error_type, model_attempts, "
            "result_returned, trigger_source, refresh_id, continuation_key, continuation_attempt) "
            "VALUES (:processing_id, :article_key, :link, :feed_url, :strategy_version, "
            ":started_at, :finished_at, :outcome, :state, :error_type, :model_attempts, "
            ":result_returned, :trigger_source, :refresh_id, :continuation_key, :continuation_attempt)",
            values,
        )
        conn.commit()


def test_round_reconciliation_is_read_only_and_omits_identities(pipeline):  # noqa: F811
    database.init_db()
    refresh_id = "a" * 32
    database.set_app_meta("last_refresh_result", json.dumps(_attempt(refresh_id)))
    _insert_log(refresh_id, "a")
    _insert_log(
        refresh_id, "b", state="error", outcome="missing_cached_verdict",
        error_type="CommittedVerdictUnavailable", model_attempts=0, result_returned=0,
    )
    _insert_log(
        refresh_id, "c", trigger_source="natural_continuation",
        continuation_key="b" * 64, continuation_attempt=1,
    )
    strategy = pipeline.cfg["scoring_strategy_version"]
    assert staging.stage(strategy, "https://article.invalid/staged", {
        "title": "t", "link": "https://article.invalid/staged", "summary": "",
        "prompt": "p", "feed_url": "https://feed.invalid/f", "few_shot_context": "",
    }) == "stored"

    result = cli.reconcile(refresh_id)

    assert result["read_only"] is True and result["round_snapshot_available"] is True
    assert result["source_count"] == 1
    assert result["sources"][0]["source"].startswith("source:")
    assert result["sources"][0]["rss_overflow_staged"] == 1
    assert result["processing_error_rows"] == {"rows": 1, "unique_identities": 1}
    assert result["missing_verdict_rows"] == {"rows": 1, "unique_identities": 1}
    assert result["overflow_staging"]["staged"] == 1
    text = json.dumps(result, ensure_ascii=False)
    for secret in (
        "private-feed.invalid", "secret-token", "private-article.invalid", "secret-a",
        "https://", "article.invalid/staged",
    ):
        assert secret not in text
    with pytest.raises(ValueError):
        cli.reconcile("not-a-refresh-id")


def test_cutover_inventory_blocks_active_staging(pipeline):  # noqa: F811
    database.init_db()
    strategy = pipeline.cfg["scoring_strategy_version"]
    journal._private_directory(journal.journal_directory())
    assert staging.stage(strategy, "https://article.invalid/staged", {
        "title": "t", "link": "https://article.invalid/staged", "summary": "",
        "prompt": "p", "feed_url": "https://feed.invalid/f", "few_shot_context": "",
    }) == "stored"
    result = cutover.inspect_journal(journal.journal_directory(), 8192)
    assert result["ok"] is False
    assert result["staging"]["staged"] == 1
    assert "drain_staged_before_strategy_change" in result["blockers"]
    staging.remove(strategy, "https://article.invalid/staged")
    cleared = cutover.inspect_journal(journal.journal_directory(), 8192)
    assert cleared["staging"]["staged"] == 0
    assert "drain_staged_before_strategy_change" not in cleared["blockers"]


@pytest.mark.parametrize("corrupt", [False, True], ids=["frozen", "quarantine"])
def test_cutover_blocks_review_only_staging(pipeline, corrupt):  # noqa: F811
    strategy = pipeline.cfg["scoring_strategy_version"]
    link = "https://article.invalid/staged"
    journal._private_directory(journal.journal_directory())
    assert staging.stage(strategy, link, {
        "title": "t", "link": link, "summary": "",
        "prompt": "p", "feed_url": "https://feed.invalid/f", "few_shot_context": "",
    }, frozen_result={"kind": "scored"}) == "stored"
    if corrupt:
        next(staging.staging_directory().glob("*.json")).write_bytes(b"broken")
    staging.promote("another-strategy")
    result = cutover.inspect_journal(journal.journal_directory(), 8192)
    assert not result["ok"] and result["staging"]["staged"] == 0
    assert result["staging"]["quarantined" if corrupt else "manual_review"] == 1
    blocker = "review_staging_quarantine" if corrupt else "review_staging_frozen_results"
    assert blocker in result["blockers"]
    assert link not in json.dumps(result)
