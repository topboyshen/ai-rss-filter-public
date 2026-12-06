"""Skeleton contracts for event-layer reversible possible-same relations.

Design: docs/event-layer-possible-same.md

- Fixture / Phase-2 boundary tests run now (they only use existing code).
- API / qualify / reversibility tests stay skip-marked until implementation.
  Removing those skips without landing the APIs must fail import/collection.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from services.display_title_fold import (
    headlines_possibly_same,
    normalize_display_headline,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "event_layer_possible_same"


def _load(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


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
    assert normalize_display_headline(titles["wind_comma"]) == normalize_display_headline(
        titles["wind_space"]
    )
    assert headlines_possibly_same(titles["wind_half_sky"], titles["wind_comma"]) is False
    assert headlines_possibly_same(titles["wind_half_sky"], titles["wind_space"]) is False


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


@pytest.mark.skip(
    reason=(
        "event-layer possible-same API not implemented yet; "
        "see docs/event-layer-possible-same.md"
    )
)
def test_possible_same_api_does_not_rewrite_event_id_or_merge_state():
    """Implementation must expose upsert/retract that leave identity rows intact."""
    from db import event_core
    from db.event_core import merge_events
    from db.event_possible_same import (  # type: ignore
        retract_possible_same,
        upsert_possible_same,
    )

    conn = sqlite3.connect(":memory:")
    event_core.init_event_core_schema(conn)
    left_id = "aaaaaaaa-bbbb-cccc-dddd-000000000001"
    right_id = "aaaaaaaa-bbbb-cccc-dddd-000000000002"
    # Impl PR: create two active events, then:
    before = conn.execute(
        "SELECT event_id, merge_state, merged_into FROM events ORDER BY event_id"
    ).fetchall()

    upsert_possible_same(
        conn,
        left_id,
        right_id,
        reason_codes=["shared_anchor:海上风电", "claim_equiv:半壁江山"],
        actor="test",
    )
    after_upsert = conn.execute(
        "SELECT event_id, merge_state, merged_into FROM events ORDER BY event_id"
    ).fetchall()
    assert after_upsert == before
    assert all(row[1] == "active" and row[2] is None for row in after_upsert)

    retract_possible_same(conn, left_id, right_id, actor="test")
    after_retract = conn.execute(
        "SELECT event_id, merge_state, merged_into FROM events ORDER BY event_id"
    ).fetchall()
    assert after_retract == before
    assert callable(merge_events)


@pytest.mark.skip(
    reason=(
        "event-layer possible-same read model not implemented yet; "
        "see docs/event-layer-possible-same.md"
    )
)
def test_possible_same_is_reversible_for_report_surfaces():
    """After retract, daily/weekly assembly must not keep the pair grouped."""
    from db.event_possible_same import (  # type: ignore
        retract_possible_same,
        upsert_possible_same,
    )
    from services.event_possible_same_read import (  # type: ignore
        active_possible_same_pairs,
    )

    assert callable(upsert_possible_same)
    assert callable(retract_possible_same)
    assert callable(active_possible_same_pairs)


@pytest.mark.skip(
    reason=(
        "event-layer possible-same API not implemented yet; "
        "see docs/event-layer-possible-same.md"
    )
)
def test_possible_same_does_not_touch_scoring_main_path():
    """Importing/using possible-same must not alter scorer/processor contracts."""
    import core.processor as processor
    import core.scorer as scorer

    processor_fingerprint = getattr(processor, "__file__", None)
    scorer_fingerprint = getattr(scorer, "__file__", None)

    from db.event_possible_same import upsert_possible_same  # type: ignore  # noqa: F401

    assert getattr(processor, "__file__", None) == processor_fingerprint
    assert getattr(scorer, "__file__", None) == scorer_fingerprint


@pytest.mark.skip(
    reason=(
        "event-layer possible-same qualify not implemented yet; "
        "see docs/event-layer-possible-same.md"
    )
)
def test_openai_and_wind_fixtures_qualify_for_possible_same_not_hard_merge():
    """After impl: fixtures build possible-same; hard-merge decision stays None."""
    from services.event_possible_same_qualify import (  # type: ignore
        qualify_possible_same_pair,
    )

    openai = _load("openai_trio.json")
    wind = _load("wind_power_pair.json")
    assert openai["expectations"]["possible_same_after_impl"] is True
    assert wind["expectations"]["possible_same_half_vs_5000_after_impl"] is True
    assert callable(qualify_possible_same_pair)
