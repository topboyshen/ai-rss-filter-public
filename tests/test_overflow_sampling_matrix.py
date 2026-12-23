"""Refresh completeness matrix: real tail failures vs explicit cap sampling."""
import pytest

from core import processor
from db import database
from services import natural_score_continuations as store
from services import refresh
from tests.test_natural_score_continuation import (  # noqa: F401
    FEED, LINK, PROMPT, SUMMARY, TITLE, _entry, pipeline,
)
from tests.test_overflow_reconciliation import _capped
from tests.test_refresh_semantics import _configure_refresh

BASELINE_FULL_REFRESH = 1_700_000_000


def _stats(**overrides):
    base = {
        "total": 2, "passed": 1, "api_calls": 0,
        "rss_overflow_pending": 0, "rss_overflow_unadmitted": 0,
        "rss_overflow_unadmitted_reasons": {},
    }
    base.update(overrides)
    return base


def _full_refresh_ts():
    from db.quality_queries import get_last_full_refresh_ts

    return get_last_full_refresh_ts()


def _strict_readiness(monkeypatch, cfg):
    import routes.admin_routes as admin_routes
    import routes.shared as shared

    monkeypatch.setattr(shared, "is_refresh_job_running", lambda: False)
    monkeypatch.setattr(admin_routes, "is_refresh_job_running", lambda: False)
    monkeypatch.setattr(admin_routes, "check_api_key", lambda: False)
    monkeypatch.setattr(admin_routes, "_cfg", lambda: cfg)
    from app import app

    with app.test_client() as client:
        strict = client.get("/readiness?strict=1")
        body = client.get("/readiness")
    return strict, body.get_json()


def _run_attempt(monkeypatch, outcome, *, accept):
    refresh_module, recorded = _configure_refresh(monkeypatch, [outcome])
    cfg = refresh_module._cfg()
    cfg["readiness"] = {"accept_rss_overflow": accept}
    cfg["staleness_warn_seconds"] = 10**12
    result = refresh_module._execute_feed_refresh()
    return cfg, result, recorded


def _store_attempt(result, recorded):
    successful_at = recorded[-1][1] if recorded else None
    database.init_db()
    database.set_app_meta("last_full_refresh", str(BASELINE_FULL_REFRESH))
    database.record_refresh_attempt(result, successful_at=successful_at)
    return successful_at


# ---- table row 1: reliably queued, healthy queue --------------------------

@pytest.mark.parametrize("accept", [False, True])
def test_reliably_queued_tail_advances_and_is_ready(monkeypatch, accept):
    outcome = ([], _stats(rss_overflow_pending=3), None, "source")
    cfg, result, recorded = _run_attempt(monkeypatch, outcome, accept=accept)
    successful_at = _store_attempt(result, recorded)

    assert result["status"] == "partial"
    assert result["collection_complete"] is True
    assert successful_at == result["finished_at"]
    assert _full_refresh_ts() == result["finished_at"]
    strict, body = _strict_readiness(monkeypatch, cfg)
    assert strict.status_code == 200
    assert body["degraded"] is False and body["warnings"] == []
    assert body["live_queue"].get("rss_overflow_unadmitted", 0) == 0


# ---- table row 2: only an explicit per-source cap sampled -----------------

@pytest.mark.parametrize("accept,complete,status_code", [
    (False, False, 503), (True, True, 200),
])
def test_only_explicit_source_cap_sampling_follows_the_flag(
    monkeypatch, accept, complete, status_code,
):
    outcome = ([], _stats(
        rss_overflow_pending=4, rss_overflow_unadmitted=2,
        rss_overflow_unadmitted_reasons={"overflow_source_limit": 2},
    ), None, "source")
    cfg, result, recorded = _run_attempt(monkeypatch, outcome, accept=accept)
    successful_at = _store_attempt(result, recorded)

    assert result["collection_complete"] is complete
    assert successful_at == (result["finished_at"] if complete else None)
    assert _full_refresh_ts() == (
        result["finished_at"] if complete else BASELINE_FULL_REFRESH
    )
    strict, body = _strict_readiness(monkeypatch, cfg)
    assert strict.status_code == status_code
    if complete:
        assert body["degraded"] is False
        assert body["warnings"] == ["rss_overflow_sampled"]
        assert body["live_queue"]["rss_overflow_unadmitted"] == 2
        assert body["live_queue"]["rss_overflow_cap_sampled"] == 2
        assert body["live_queue"]["rss_overflow_unadmitted_failures"] == 0
        assert body["last_attempt"]["rss_overflow_unadmitted"] == 2
    else:
        assert body["degraded"] is True
        assert body["warnings"] == []
        assert "unadmitted_unresolved" in body["degraded_reasons"]


# ---- table row 3: tail storage failures never become warnings -------------

@pytest.mark.parametrize("reason", [
    "overflow_journal_full", "overflow_storage_busy",
    "overflow_storage_unavailable", "overflow_journal_invalid",
    "overflow_journal_quarantined", "overflow_invalid_payload",
    "overflow_duplicate_read_failed", "overflow_unknown", None,
])
@pytest.mark.parametrize("accept", [False, True])
def test_tail_storage_and_missing_reasons_never_advance(monkeypatch, accept, reason):
    stats = _stats(rss_overflow_pending=2, rss_overflow_unadmitted=1)
    if reason is not None:
        stats["rss_overflow_unadmitted_reasons"] = {reason: 1}
    else:
        stats.pop("rss_overflow_unadmitted_reasons")
    outcome = ([], stats, None, "source")
    cfg, result, recorded = _run_attempt(monkeypatch, outcome, accept=accept)
    successful_at = _store_attempt(result, recorded)

    assert result["collection_complete"] is False
    assert successful_at is None
    assert _full_refresh_ts() == BASELINE_FULL_REFRESH
    strict, body = _strict_readiness(monkeypatch, cfg)
    assert strict.status_code == 503
    assert body["degraded"] is True
    assert "unadmitted_unresolved" in body["degraded_reasons"]
    assert body["warnings"] == []
    if reason is not None:
        assert body["last_attempt"]["rss_overflow_unadmitted_reasons"] == {reason: 1}


@pytest.mark.parametrize("accept", [False, True])
def test_mixed_cap_and_storage_reasons_stay_degraded(monkeypatch, accept):
    outcome = ([], _stats(
        rss_overflow_pending=3, rss_overflow_unadmitted=2,
        rss_overflow_unadmitted_reasons={
            "overflow_source_limit": 1, "overflow_storage_unavailable": 1,
        },
    ), None, "source")
    cfg, result, recorded = _run_attempt(monkeypatch, outcome, accept=accept)
    successful_at = _store_attempt(result, recorded)

    assert result["collection_complete"] is False
    assert successful_at is None
    assert _full_refresh_ts() == BASELINE_FULL_REFRESH
    strict, body = _strict_readiness(monkeypatch, cfg)
    assert strict.status_code == 503
    assert body["degraded"] is True
    assert body["live_queue"]["rss_overflow_cap_sampled"] == 1
    assert body["live_queue"]["rss_overflow_unadmitted_failures"] == 1
    assert body["warnings"] == (["rss_overflow_sampled"] if accept else [])


# ---- table row 4: main-batch unadmitted, source failure, missing verdict --

@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize("scenario", ["main_unadmitted", "upstream", "missing_verdict"])
def test_main_batch_failures_never_advance(monkeypatch, accept, scenario):
    if scenario == "main_unadmitted":
        outcome = ([], _stats(
            score_deferred=1, score_deferred_unadmitted=1,
            rss_overflow_pending=1,
        ), None, "source")
    elif scenario == "upstream":
        outcome = ([], _stats(), "RSS获取失败: timeout", "source")
    else:
        outcome = ([], _stats(
            entry_errors=1, missing_cached_verdict=1,
        ), None, "source")
    cfg, result, recorded = _run_attempt(monkeypatch, outcome, accept=accept)
    successful_at = _store_attempt(result, recorded)

    assert result["collection_complete"] is False
    assert successful_at is None
    assert _full_refresh_ts() == BASELINE_FULL_REFRESH
    strict, body = _strict_readiness(monkeypatch, cfg)
    assert strict.status_code == 503
    assert body["degraded"] is True


# ---- admission-to-summary paths -------------------------------------------

def test_uncaptured_cap_tail_is_explicit_source_limit_not_admitted(pipeline):  # noqa: F811
    cfg = {
        "scoring_strategy_version": "sampling-matrix",
        "threshold": {"pass": 7.0, "notify": 9.0, "similarity": 0.6},
        "max_entries": 1,
    }
    stats = {
        "rss_overflow_pending": 0, "rss_overflow_unadmitted": 0,
        "rss_overflow_admitted_pending": 0,
        "rss_overflow_unadmitted_reasons": {},
        "total": 1, "passed": 0,
    }
    processor._record_feed_overflow(
        [_entry()], PROMPT, cfg, FEED, stats, [], [], capture=False,
    )
    assert stats["rss_overflow_pending"] == stats["rss_overflow_unadmitted"] == 1
    assert stats["rss_overflow_admitted_pending"] == 0
    assert stats["rss_overflow_unadmitted_reasons"] == {"overflow_source_limit": 1}
    assert processor._feed_overflow_outcome(
        _entry(), PROMPT, cfg, FEED, capture=False,
    ) == (None, "unadmitted")


def _capped_real_refresh(monkeypatch, p):
    stats, recorded, counts, items, cached = _capped(monkeypatch, p)
    p.cfg["readiness"] = {"accept_rss_overflow": True}
    p.cfg["staleness_warn_seconds"] = 10**12
    return stats, recorded, counts, items, cached


@pytest.mark.parametrize("accept", [False, True])
def test_real_healthy_tail_refresh_advances_and_is_ready(monkeypatch, pipeline, accept):  # noqa: F811
    p = pipeline
    stats, recorded, counts, items, cached = _capped_real_refresh(monkeypatch, p)
    p.cfg["readiness"] = {"accept_rss_overflow": accept}
    database.init_db()
    database.set_app_meta("last_full_refresh", str(BASELINE_FULL_REFRESH))

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["rss_overflow_pending"] == 1
    assert result["rss_overflow_unadmitted"] == 0
    assert result["rss_overflow_unadmitted_reasons"] == {}
    assert result["collection_complete"] is True
    assert recorded[-1][1] == result["finished_at"]
    assert _full_refresh_ts() == result["finished_at"]
    strict, body = _strict_readiness(monkeypatch, p.cfg)
    assert strict.status_code == 200
    assert body["degraded"] is False and body["warnings"] == []


@pytest.mark.parametrize("fault,reason", [
    ("capacity_full", "overflow_journal_full"),
    ("busy", "overflow_storage_busy"),
    ("write_failed", "overflow_storage_unavailable"),
    ("quarantined", "overflow_journal_quarantined"),
    ("unknown", "overflow_unknown"),
])
def test_real_tail_storage_faults_stay_visible_with_sampling_enabled(
    monkeypatch, pipeline, fault, reason,  # noqa: F811
):
    p = pipeline
    stats, recorded, counts, items, cached = _capped_real_refresh(monkeypatch, p)
    if fault == "capacity_full":
        monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    elif fault == "busy":
        def busy():
            raise store.ContinuationBusy("synthetic storage busy")
        monkeypatch.setattr(store, "_admissions", busy)
    elif fault == "write_failed":
        original = store._write

        def fail_write(target, data):
            if data.get("link") == LINK:
                raise OSError("synthetic write failure")
            return original(target, data)

        monkeypatch.setattr(store, "_write", fail_write)
    elif fault == "quarantined":
        directory = store.journal_directory()
        store._private_directory(directory)
        quarantine = directory / ".quarantine"
        store._private_directory(quarantine)
        key = store.identity(p.cfg["scoring_strategy_version"], LINK)[2]
        (quarantine / f"{key}.json").write_text("{}", encoding="utf-8")
    elif fault == "unknown":
        monkeypatch.setattr(processor, "_admit_feed_overflow", lambda *_a, **_k: ({}, {}))
    database.init_db()
    database.set_app_meta("last_full_refresh", str(BASELINE_FULL_REFRESH))

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["rss_overflow_unadmitted"] == 1
    assert result["rss_overflow_unadmitted_reasons"] == {reason: 1}
    assert result["collection_complete"] is False
    assert recorded[-1][1] is None
    assert _full_refresh_ts() == BASELINE_FULL_REFRESH
    strict, body = _strict_readiness(monkeypatch, p.cfg)
    assert strict.status_code == 503
    assert body["degraded"] is True
    assert body["warnings"] == []
    assert body["last_attempt"]["rss_overflow_unadmitted_reasons"] == {reason: 1}
    assert result["overflow_reconciliation"]["by_reason"] == {reason: 1}