"""Audited recovery of legacy title-binding ambiguity stays explicit and safe."""
import json
import stat
import time

import pytest

from db import database
from services import natural_score_continuations as store
from services import title_binding_recovery as recovery
from tests.test_frozen_title_missing_verdict import (
    FEED,
    LINK,
    PROMPT,
    SUMMARY,
    TITLE,
    _drop_binding,
    _expire_cache_row,
    _notices,
    _record,
    pipeline,  # noqa: F401
)

UNIQUE = LINK + "/legacy-unique"
AMBIGUOUS = LINK + "/legacy-ambiguous"
MANUAL = LINK + "/manual-review"
LATER = LINK + "/later-normal"
PAYLOAD_KEYS = ("title", "link", "summary", "prompt", "feed_url", "few_shot_context")


def _signal(link):
    with database.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM backtest_signals WHERE link = ? ORDER BY id", (link,),
        ).fetchall()
        return [dict(row) for row in rows]


def _score_legacy(p, link, *, drop=True):
    p.control["mode"] = "recovered"
    result, reason = p.run(link=link, title=f"Legacy title {link}", summary=SUMMARY)
    assert result is not None and reason == "scored"
    _expire_cache_row(link)
    signal = _signal(link)[0]
    if drop:
        _drop_binding(signal)
    return signal


def _add_second_title(base, link, title="second historical headline"):
    with database.get_connection() as conn:
        database._record_article_evidence(
            conn, event_id=base["event_id"], link=link, raw_title=title,
            feed_url=FEED, summary="", announcement_at=None,
            observed_at=base["available_at"],
        )
        conn.commit()


def _isolated(record_link, strategy, detail="ambiguous_title"):
    outcome = store.record_missing_verdict(strategy, record_link, detail)
    assert outcome in {"stored", "duplicate"}
    with store.locked_record(strategy, record_link) as record:
        assert record is not None and store.is_missing_verdict(record.data)


def _journal_files():
    directory = store.journal_directory()
    if not directory.exists():
        return {}
    return {
        path.name: path.read_bytes()
        for path in sorted(directory.glob("*.json"))
    }


def _archive_files():
    directory = store.journal_directory().parent / "title_binding_recovery" / "archive"
    if not directory.exists():
        return {}
    return {path.name: path.read_bytes() for path in sorted(directory.glob("*.json"))}


def _bindings_for_links():
    with database.get_connection() as conn:
        return {
            str(row[0]): (int(row[1]), str(row[2]), str(row[3]))
            for row in conn.execute(
                "SELECT b.link, b.ledger_signal_id, b.binding_source, b.claim_key "
                "FROM backtest_signal_title_bindings AS b ORDER BY b.ledger_signal_id"
            )
        }


def _setup_mixed_legacy(p):
    p.control["mode"] = "recovered"
    bound_result, _ = p.run(persist=False)
    assert bound_result is not None
    bound_signal = _signal(LINK)[0]
    assert _bindings_for_links()[LINK][0] == bound_signal["id"]
    unique = _score_legacy(p, UNIQUE)
    ambiguous = _score_legacy(p, AMBIGUOUS)
    _add_second_title(ambiguous, AMBIGUOUS)
    strategy = p.cfg["scoring_strategy_version"]
    _isolated(UNIQUE, strategy, "missing_title")
    _isolated(AMBIGUOUS, strategy, "ambiguous_title")
    return strategy, bound_signal, unique, ambiguous


def test_preflight_is_read_only_and_classifies_legacy_evidence(pipeline):  # noqa: F811
    p = pipeline
    strategy, bound_signal, unique, _ambiguous = _setup_mixed_legacy(p)
    before_files = _journal_files()
    before_bindings = _bindings_for_links()
    archive_dir = store.journal_directory().parent / "title_binding_recovery"

    report = recovery.preflight(strategy)

    assert report["mode"] == "preflight" and report["ok"] is True
    assert report["bindings_table_present"] is True
    assert report["signals"]["total"] == 3
    assert report["signals"]["bound_valid"] == 1
    assert report["signals"]["recoverable_unique"] == 1
    assert report["signals"]["ambiguous_title"] == 1
    unresolved = report["unresolved_signals"]
    assert len(unresolved) == 1 and unresolved[0]["status"] == "ambiguous_title"
    assert unresolved[0]["needs_binding"] is False
    assert report["journal"]["missing_verdict_total"] == 2
    dispositions = report["journal"]["dispositions"]
    assert dispositions == {
        "blocked_ambiguous_title": 1, "ready_to_bind_and_clear": 1,
    }
    assert _journal_files() == before_files
    assert _bindings_for_links() == before_bindings
    assert not archive_dir.exists()
    encoded = json.dumps(report)
    for marker in (LINK, UNIQUE, AMBIGUOUS, TITLE, FEED, "second historical headline"):
        assert marker not in encoded
    assert _bindings_for_links()[LINK][0] == bound_signal["id"]
    assert UNIQUE not in _bindings_for_links()


def test_apply_binds_unique_evidence_clears_only_verified_isolation(pipeline, monkeypatch):  # noqa: F811
    p = pipeline
    notices = _notices(monkeypatch)
    strategy, _bound_signal, unique, ambiguous = _setup_mixed_legacy(p)
    before_journal = _journal_files()
    ambiguous_file = f"{store.identity(strategy, AMBIGUOUS)[2]}.json"
    unique_file = f"{store.identity(strategy, UNIQUE)[2]}.json"
    archive_before = _archive_files()
    paid = len(p.calls)
    notices.clear()

    first = recovery.apply(strategy)

    assert first["bound_new"] == 1 and first["already_bound"] == 1
    assert first["binding_conflict"] == 0
    assert first["unresolved_signals"] == {"ambiguous_title": 1}
    assert first["journal_outcomes"] == {"blocked": 1, "cleared": 1}
    bindings = _bindings_for_links()
    assert bindings[UNIQUE][0] == unique["id"]
    assert bindings[UNIQUE][1] == "recovery"
    assert AMBIGUOUS not in bindings
    after_files = _journal_files()
    assert after_files[ambiguous_file] == before_journal[ambiguous_file]
    with store.locked_record(strategy, UNIQUE) as record:
        assert record is not None
        assert record.data["state"] == "completed"
        assert "payload" not in record.data and "stop_reason" not in record.data
        assert "stop_detail" not in record.data and record.data["attempts"] == 0
    archived = _archive_files()
    assert len(archived) == len(archive_before) + 1
    unique_key = store.identity(strategy, UNIQUE)[2]
    archived_bytes = [raw for name, raw in archived.items() if name.startswith(unique_key)]
    assert archived_bytes == [before_journal[unique_file]]
    for directory in (
        store.journal_directory().parent / "title_binding_recovery",
        store.journal_directory().parent / "title_binding_recovery" / "archive",
    ):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for name in archived:
        path = store.journal_directory().parent / "title_binding_recovery" / "archive" / name
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    reused, reason = p.run(
        link=UNIQUE, title="new delivery must not replace the frozen title",
        summary="different summary", persist=False,
    )
    assert reason == "cache" and reused is not None
    assert reused._raw_title == f"Legacy title {UNIQUE}"
    assert len(p.calls) == paid and notices == []
    assert _record(p.cfg) is None
    assert p.run(link=AMBIGUOUS, persist=False) == (None, "missing_cached_verdict")
    assert len(p.calls) == paid

    p.control["mode"] = "recovered"
    later, later_reason = p.run(link=LATER, title="later normal news", summary=SUMMARY)
    assert later is not None and later_reason == "scored"
    assert len(p.calls) > paid and _signal(LATER)
    assert _journal_files()[ambiguous_file] == before_journal[ambiguous_file]

    bindings_after_first = _bindings_for_links()
    archive_after_first = _archive_files()
    second = recovery.apply(strategy)
    assert second["bound_new"] == 0 and second["already_bound"] == 3
    assert second["unresolved_signals"] == {"ambiguous_title": 1}
    assert second["journal_outcomes"] == {"blocked": 1}
    assert _bindings_for_links() == bindings_after_first
    assert _archive_files() == archive_after_first
    assert _journal_files()[ambiguous_file] == before_journal[ambiguous_file]
    assert ambiguous["id"] not in {value[0] for value in _bindings_for_links().values()}
    assert p.run(link=AMBIGUOUS, persist=False) == (None, "missing_cached_verdict")


def test_binding_write_interruption_keeps_isolation_then_repeat_recovers(pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    _score_legacy(p, UNIQUE)
    _isolated(UNIQUE, strategy, "ambiguous_title")
    before_journal = _journal_files()
    archive_before = _archive_files()
    with database.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER test_block_recovery_binding "
            "BEFORE INSERT ON backtest_signal_title_bindings BEGIN "
            "SELECT RAISE(ABORT, 'synthetic binding write failure'); END"
        )
        conn.commit()
    try:
        with pytest.raises(Exception):
            recovery.apply(strategy)
    finally:
        with database.get_connection() as conn:
            conn.execute("DROP TRIGGER test_block_recovery_binding")
            conn.commit()
    assert UNIQUE not in _bindings_for_links()
    assert _journal_files() == before_journal
    assert _archive_files() == archive_before

    result = recovery.apply(strategy)

    assert result["bound_new"] == 1 and result["journal_outcomes"] == {"cleared": 1}
    assert UNIQUE in _bindings_for_links()
    with store.locked_record(strategy, UNIQUE) as record:
        assert record is not None and record.data["state"] == "completed"


def test_journal_write_interruption_preserves_original_until_repeat(pipeline, monkeypatch):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    _score_legacy(p, UNIQUE)
    _isolated(UNIQUE, strategy, "ambiguous_title")
    before_journal = _journal_files()
    original_write = store._write
    calls = []

    def fail_tombstone(path, data):
        calls.append(path.name)
        raise OSError("synthetic journal write interruption")

    monkeypatch.setattr(store, "_write", fail_tombstone)
    first = recovery.apply(strategy)

    assert first["bound_new"] == 1
    assert first["journal_outcomes"] == {"error": 1}
    assert first["journal_non_cleared"][0]["detail"] == "journal_write_failed"
    assert _journal_files() == before_journal
    assert UNIQUE in _bindings_for_links()
    assert calls
    assert recovery.preflight(strategy)["journal"]["dispositions"] == {"ready_to_clear": 1}

    monkeypatch.setattr(store, "_write", original_write)
    second = recovery.apply(strategy)
    assert second["bound_new"] == 0 and second["already_bound"] == 1
    assert second["journal_outcomes"] == {"cleared": 1}
    with store.locked_record(strategy, UNIQUE) as record:
        assert record is not None and record.data["state"] == "completed"


def test_archive_failure_keeps_original_isolation_record(pipeline, monkeypatch):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    _score_legacy(p, UNIQUE)
    _isolated(UNIQUE, strategy, "missing_title")
    before_journal = _journal_files()

    def fail_archive(*_args, **_kwargs):
        raise OSError("synthetic archive failure")

    monkeypatch.setattr(recovery, "_archive_record", fail_archive)
    result = recovery.apply(strategy)

    assert result["bound_new"] == 1
    assert result["journal_outcomes"] == {"error": 1}
    assert result["journal_non_cleared"][0]["detail"] == "archive_failed"
    assert _journal_files() == before_journal
    with store.locked_record(strategy, UNIQUE) as record:
        assert record is not None and store.is_missing_verdict(record.data)


def test_manual_review_frozen_record_is_never_cleared(pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    payload = {
        "title": "pending frozen title", "link": MANUAL, "summary": SUMMARY,
        "prompt": PROMPT, "feed_url": FEED, "few_shot_context": "",
    }
    assert store.enqueue(strategy, MANUAL, payload, initial_attempts=0) == "stored"
    with store.locked_record(strategy, MANUAL) as record:
        record.save(record.data | {
            "state": "commit_pending", "frozen_result": {"score": 8.0},
            "attempts": 1, "updated_at": time.time(),
        })
    with store.locked_record(strategy, MANUAL) as record:
        assert store.stop_record(
            record, "missing_verdict", time.time(), detail="ambiguous_title",
        )
    before = _journal_files()
    preflight = recovery.preflight(strategy)
    assert preflight["journal"]["dispositions"] == {"manual_review_required": 1}

    result = recovery.apply(strategy)

    assert result["journal_outcomes"] == {"blocked": 1}
    assert _journal_files() == before
    with store.locked_record(strategy, MANUAL) as record:
        assert record is not None
        assert record.data["state"] == "commit_pending"
        assert record.data["manual_review"] == "contract_changed"
        assert record.data["frozen_result"] == {"score": 8.0}
        assert record.data["stop_reason"] == "missing_cached_verdict"


def test_bound_title_rejects_future_or_missing_bound_evidence(pipeline):  # noqa: F811
    p = pipeline
    p.control["mode"] = "recovered"
    result, _ = p.run(persist=False)
    assert result is not None
    base = _signal(LINK)[0]
    _expire_cache_row(LINK)
    with database.get_connection() as conn:
        row = dict(conn.execute(
            "SELECT * FROM event_evidence WHERE source_uri = ? "
            "AND source_type = 'article'", (LINK,),
        ).fetchone())
        conn.execute(
            "DELETE FROM event_evidence WHERE evidence_id = ?", (row["evidence_id"],),
        )
        row["observed_at"] = base["available_at"] + 10
        conn.execute(
            f"INSERT INTO event_evidence VALUES ({','.join('?' * len(row))})",
            tuple(row.values()),
        )
        conn.commit()
    paid = len(p.calls)
    assert p.run(persist=False) == (None, "missing_cached_verdict")
    assert len(p.calls) == paid
    verdict = database.get_latest_signal_verdict(LINK, p.cfg["scoring_strategy_version"])
    assert verdict["title_status"] == "future_title_only" and verdict["raw_title"] == ""


def test_recovery_cli_defaults_to_preflight(pipeline, capsys):  # noqa: F811
    p = pipeline
    strategy, _bound_signal, unique, ambiguous = _setup_mixed_legacy(p)
    from scripts import recover_title_bindings as cli

    assert cli.main(["--strategy", strategy]) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "preflight"
    for marker in (LINK, UNIQUE, AMBIGUOUS, TITLE, FEED):
        assert marker not in output
    assert recovery.preflight(strategy)["signals"]["recoverable_unique"] == 1

    assert cli.main(["--strategy", strategy, "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "apply" and applied["bound_new"] == 1
    assert applied["journal_outcomes"] == {"blocked": 1, "cleared": 1}
    assert recovery.preflight(strategy)["signals"]["recoverable_unique"] == 0
    assert recovery.preflight(strategy)["signals"]["ambiguous_title"] == 1
    assert unique["id"] in {value[0] for value in _bindings_for_links().values()}
    assert ambiguous["id"] not in {value[0] for value in _bindings_for_links().values()}

def test_candidate_code_digest_keeps_audited_baseline_fingerprint(monkeypatch):
    import importlib

    config = importlib.import_module("core.config")
    digest = "b8abbf77946a450d74d6c3377a404c6d2a79de9a53f3b29004334a32c0722667"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest)
    assert config._strategy_code_fingerprint() == "23367c0cabf5"
    near = digest[:-1] + "0"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: near)
    assert config._strategy_code_fingerprint() == near[:12]
