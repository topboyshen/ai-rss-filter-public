"""Contracts for event-layer reversible possible-same storage and qualification.

Design: docs/event-layer-possible-same.md

- Phase-1 storage, identity, scoring isolation and title-boundary tests run.
- Phase-2 deterministic qualification runs against the gold fixtures.
- Report assembly remains a phase-3 task; the active-pair query below does not
  claim those surfaces are connected.
"""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from importlib import import_module
from itertools import combinations
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.display_title_fold import (
    headlines_possibly_same,
    normalize_display_headline,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "event_layer_possible_same"
EVIDENCE_FINGERPRINT = "a" * 64


def _load(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def event_pair():
    """Real, independent stable events; no production database or scorer."""
    from db import event_core

    conn = sqlite3.connect(":memory:")
    try:
        event_core.init_event_core_schema(conn)
        titles = _load("wind_power_pair.json")["titles"]
        event_ids = [
            event_core.resolve_or_create_event(
                conn,
                {"fixture": name},
                title=titles[name],
                priority=8.0 + index,
                occurred_at=90,
                strategy_version="fixture-strategy-v1",
                model_version="fixture-model-v1",
                now=100,
            )
            for index, name in enumerate(("wind_half_sky", "wind_comma"))
        ]
        assert len(set(event_ids)) == 2
        yield conn, *event_ids
    finally:
        conn.close()


def test_fixture_openai_trio_still_fails_display_phase2():
    """Do not lower Phase-2 guards to force-green today's wording cluster."""
    data = _load("openai_trio.json")
    titles = data["titles"]
    assert len(titles) == 3
    for i, left in enumerate(titles):
        for right in titles[i + 1 :]:
            assert headlines_possibly_same(left, right) is False


def test_fixture_wind_pair_phase1_vs_phase2_boundary():
    data = _load("wind_power_pair.json")
    titles = data["titles"]
    assert normalize_display_headline(
        titles["wind_comma"]
    ) == normalize_display_headline(titles["wind_space"])
    assert (
        headlines_possibly_same(titles["wind_half_sky"], titles["wind_comma"]) is False
    )
    assert (
        headlines_possibly_same(titles["wind_half_sky"], titles["wind_space"]) is False
    )


def test_display_phase2_constants_unchanged_by_this_feature():
    """Guardrail: feature must not silently edit Phase-2 thresholds."""
    import services.display_title_fold as fold

    assert fold._PHASE2_RATIO_MIN == 0.90
    assert fold._PHASE2_JACCARD_MIN == 0.75
    assert fold._PHASE2_LENGTH_MIN == 0.85


def test_fixture_expectations_forbid_identity_rewrite_and_scoring_change():
    openai = _load("openai_trio.json")
    wind = _load("wind_power_pair.json")
    for data in (openai, wind):
        assert data["expectations"]["rewrite_event_id"] is False
        assert data["expectations"]["scoring_main_path_change"] is False
        assert data["expectations"]["hard_merge_without_identical_snapshots"] is False


def test_possible_same_api_does_not_rewrite_event_id_or_merge_state(
    event_pair, monkeypatch
):
    """Both complete event rows and hard-merge history survive each operation."""
    from db import event_core
    from services import event_enrichment

    merge_spy = Mock(side_effect=AssertionError("possible-same must never hard-merge"))
    monkeypatch.setattr(event_core, "merge_events", merge_spy)
    monkeypatch.setattr(event_enrichment, "merge_events", merge_spy)

    from db.event_possible_same import (
        init_event_possible_same_schema,
        retract_possible_same,
        upsert_possible_same,
    )

    conn, left_id, right_id = event_pair
    before = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    identities_before = conn.execute(
        "SELECT * FROM event_identities ORDER BY identity_type, identity_key"
    ).fetchall()
    history_before = conn.execute("SELECT * FROM event_merge_history").fetchall()
    assert len(before) == 2

    init_event_possible_same_schema(conn)
    upsert_possible_same(
        conn,
        left_id,
        right_id,
        reason_codes=["shared_anchor:海上风电", "claim_equiv:半壁江山"],
        evidence_fingerprint=EVIDENCE_FINGERPRINT,
        actor="test",
        now=200,
    )
    assert conn.execute("SELECT * FROM events ORDER BY event_id").fetchall() == before
    assert (
        conn.execute("SELECT * FROM event_merge_history").fetchall() == history_before
    )

    retract_possible_same(conn, right_id, left_id, actor="test", now=300)
    assert conn.execute("SELECT * FROM events ORDER BY event_id").fetchall() == before
    assert (
        conn.execute("SELECT * FROM event_merge_history").fetchall() == history_before
    )
    assert (
        conn.execute(
            "SELECT * FROM event_identities ORDER BY identity_type, identity_key"
        ).fetchall()
        == identities_before
    )
    states = conn.execute(
        "SELECT event_id, merge_state, merged_into FROM events"
    ).fetchall()
    assert {row[0] for row in states} == {left_id, right_id}
    assert all(row[1:] == ("active", None) for row in states)
    merge_spy.assert_not_called()


def test_possible_same_active_query_is_reversible(event_pair):
    """The phase-1 read API withdraws a pair; report wiring stays in phase 3."""
    from db.event_possible_same import (
        active_possible_same_pairs,
        init_event_possible_same_schema,
        retract_possible_same,
        upsert_possible_same,
    )

    conn, left_id, right_id = event_pair
    pair = tuple(sorted((left_id, right_id)))
    init_event_possible_same_schema(conn)
    assert active_possible_same_pairs(conn) == []
    upsert_possible_same(
        conn,
        left_id,
        right_id,
        reason_codes=["shared_anchor:海上风电"],
        evidence_fingerprint=EVIDENCE_FINGERPRINT,
        actor="test",
        now=200,
    )
    assert active_possible_same_pairs(conn) == [pair]
    retract_possible_same(conn, right_id, left_id, actor="test", now=300)
    assert active_possible_same_pairs(conn) == []
    upsert_possible_same(
        conn,
        right_id,
        left_id,
        reason_codes=["shared_anchor:海上风电"],
        evidence_fingerprint=EVIDENCE_FINGERPRINT,
        actor="test",
        now=400,
    )
    assert active_possible_same_pairs(conn) == [pair]


def test_possible_same_does_not_touch_scoring_main_path(event_pair):
    """Exercise writes while denying every non-relation data mutation."""
    import core.processor as processor
    import core.scorer as scorer

    config_module = import_module("core.config")
    defaults_before = deepcopy(config_module.DEFAULTS)
    code_fingerprint = config_module._strategy_code_fingerprint()
    strategy_fingerprint = config_module._strategy_fingerprint(defaults_before)
    bindings = (
        processor.process_entry,
        processor._score_stage_with_identity,
        processor.send_telegram_notification,
        scorer.Scorer,
        scorer.Scorer.score,
        scorer.Scorer.score_stage1_with_identity,
        scorer.Scorer.score_stage2_with_identity,
    )

    from db.event_possible_same import (
        init_event_possible_same_schema,
        retract_possible_same,
        upsert_possible_same,
    )

    conn, left_id, right_id = event_pair
    init_event_possible_same_schema(conn)
    event_rows = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    attempted_writes = []

    def authorize(action, table, column, database, trigger):
        if action in (
            sqlite3.SQLITE_INSERT,
            sqlite3.SQLITE_UPDATE,
            sqlite3.SQLITE_DELETE,
        ):
            attempted_writes.append(table)
            if table != "event_possible_same_relations":
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    try:
        upsert_possible_same(
            conn,
            left_id,
            right_id,
            reason_codes=["shared_anchor:海上风电"],
            evidence_fingerprint=EVIDENCE_FINGERPRINT,
            actor="test",
            now=200,
        )
        retract_possible_same(conn, left_id, right_id, actor="test", now=300)
    finally:
        conn.set_authorizer(None)

    assert attempted_writes
    assert set(attempted_writes) == {"event_possible_same_relations"}
    assert (
        conn.execute("SELECT * FROM events ORDER BY event_id").fetchall() == event_rows
    )
    assert config_module.DEFAULTS == defaults_before
    assert config_module._strategy_code_fingerprint() == code_fingerprint
    assert (
        config_module._strategy_fingerprint(config_module.DEFAULTS)
        == strategy_fingerprint
    )
    assert (
        processor.process_entry,
        processor._score_stage_with_identity,
        processor.send_telegram_notification,
        scorer.Scorer,
        scorer.Scorer.score,
        scorer.Scorer.score_stage1_with_identity,
        scorer.Scorer.score_stage2_with_identity,
    ) == bindings


@pytest.mark.parametrize("fixture_name", ("openai_trio.json", "wind_power_pair.json"))
def test_gold_title_pairs_without_identical_snapshots_do_not_hard_merge(fixture_name):
    """Run the real hard-merge decision, including the wind punctuation twins."""
    from core.digest_engine import normalize_event_identity_key
    from services.event_enrichment import _automatic_merge_decision

    titles = _load(fixture_name)["titles"]
    if isinstance(titles, dict):
        titles = list(titles.values())
    events = [
        {
            "event_id": f"00000000-0000-4000-8000-{index:012d}",
            "title": title,
            "occurred_at": 90,
            "snapshots": {f"distinct-frozen-snapshot-{index}"},
        }
        for index, title in enumerate(titles)
    ]
    identity_keys = {
        event["event_id"]: normalize_event_identity_key(event["title"])
        for event in events
    }
    anchors = {event["event_id"]: events[0]["event_id"] for event in events}
    for left, right in combinations(events, 2):
        assert (
            _automatic_merge_decision(
                left,
                right,
                identity_keys=identity_keys,
                confirmation_anchors=anchors,
                replay_anchors=anchors,
            )
            is None
        )


def test_openai_and_wind_fixtures_qualify_for_possible_same_not_hard_merge():
    """Deterministic qualification accepts the gold pairs and rejects twins."""
    from services.event_possible_same_qualify import (
        possible_same_evidence_fingerprint,
        qualify_possible_same_pair,
    )

    openai = _load("openai_trio.json")
    wind = _load("wind_power_pair.json")
    assert openai["expectations"]["possible_same_after_impl"] is True
    assert wind["expectations"]["possible_same_half_vs_5000_after_impl"] is True

    openai_titles = openai["titles"]
    for i, left in enumerate(openai_titles):
        for j, right in enumerate(openai_titles[i + 1 :], start=i + 1):
            result = qualify_possible_same_pair(
                {
                    "title": left,
                    "event_id": f"00000000-0000-4000-8000-{i:012d}",
                    "occurred_at": 100,
                    "merge_state": "active",
                },
                {
                    "title": right,
                    "event_id": f"00000000-0000-4000-8000-{j:012d}",
                    "occurred_at": 160,
                    "merge_state": "active",
                },
            )
            assert result.qualified, result.rejection_reason
            assert len(possible_same_evidence_fingerprint(result)) == 64

    titles = wind["titles"]
    for right_index, right in enumerate(
        (titles["wind_comma"], titles["wind_space"]), start=1
    ):
        result = qualify_possible_same_pair(
            titles["wind_half_sky"],
            right,
        )
        assert result.qualified, result.rejection_reason
        assert "shared_cjk:海上风电" in result.reason_codes

    punctuation_twin = qualify_possible_same_pair(
        titles["wind_comma"],
        titles["wind_space"],
    )
    assert not punctuation_twin.qualified
    assert punctuation_twin.rejection_reason == "identity:equal"
