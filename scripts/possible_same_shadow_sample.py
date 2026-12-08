#!/usr/bin/env python3
"""Run the possible-same shadow sample against gold fixtures.

The script creates synthetic active events in an isolated SQLite database,
initializes the phase-1 relation table, records only qualified shadow edges,
reads them back, retracts one edge and reactivates it.  It never calls a model
or ``merge_events`` and never changes event or evidence rows.

Expected result:
- OpenAI trio: three pairs qualify.
- Wind half-sky vs 5000万 wording: two pairs qualify.
- Wind comma/space punctuation twins: rejected by equal identity (Phase-1).
- Event ids, merge states, versions and evidence rows stay unchanged.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db import event_core  # noqa: E402
from db.event_possible_same import (  # noqa: E402
    init_event_possible_same_schema,
    retract_possible_same,
)
from services.event_possible_same_qualify import record_possible_same  # noqa: E402
from services.event_possible_same_read import (  # noqa: E402
    active_possible_same_components,
    active_possible_same_pairs,
    possible_same_peer_events,
)

FIXTURE_DIR = ROOT / "tests" / "fixtures" / "event_layer_possible_same"
DEFAULT_NOW = int(
    datetime(2026, 12, 8, 12, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
)


def _load(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _seed_event(conn, fixture_id: str, index: int, title: str, now: int) -> str:
    event_id = event_core.resolve_or_create_event(
        conn,
        {"shadow": f"{fixture_id}:{index}"},
        title=title,
        event_type="other",
        direction="中性",
        priority=8.0,
        occurred_at=now - (index + 1) * 900,
        strategy_version="possible-same-shadow-20261208",
        model_version="shadow",
        now=now,
    )
    event_core.upsert_event_evidence(
        conn,
        event_id,
        source_uri=f"https://shadow.example/{fixture_id}/{index}",
        source_name="possible-same shadow sample",
        claim_key=f"shadow:{fixture_id}:{index}",
        claim_text=title,
        observed_at=now - (index + 1) * 900,
        now=now,
    )
    return event_id


def _event_rows(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT event_id, title, version, merge_state, merged_into "
        "FROM events ORDER BY event_id"
    ).fetchall()
    return [
        {
            "event_id": str(row[0]),
            "title": str(row[1]),
            "version": int(row[2]),
            "merge_state": str(row[3]),
            "merged_into": row[4],
        }
        for row in rows
    ]


def _evidence_rows(conn) -> list[tuple]:
    return conn.execute(
        "SELECT event_id, source_uri, claim_key, claim_text "
        "FROM event_evidence ORDER BY event_id, source_uri, claim_key"
    ).fetchall()


def _pair_report(result, relation_key) -> dict:
    return {
        "qualified": bool(result),
        "rejection_reason": result.rejection_reason,
        "reason_codes": list(result.reason_codes),
        "shared_anchors": list(result.shared_anchors),
        "relation_key": None if relation_key is None else list(relation_key),
    }


def _fixture_titles(fixture: dict) -> list[str]:
    if str(fixture["id"]).startswith("openai"):
        return list(fixture["titles"])
    titles = fixture["titles"]
    return [
        titles["wind_half_sky"],
        titles["wind_comma"],
        titles["wind_space"],
    ]


def _seed_fixtures(connection, now: int) -> list[dict]:
    fixtures = []
    for fixture in (_load("openai_trio.json"), _load("wind_power_pair.json")):
        fixture_id = str(fixture["id"])
        titles = _fixture_titles(fixture)
        event_ids = [
            _seed_event(connection, fixture_id, index, title, now)
            for index, title in enumerate(titles)
        ]
        fixtures.append(
            {
                "fixture_id": fixture_id,
                "titles": titles,
                "event_ids": event_ids,
            }
        )
    return fixtures


def _record_pairs(connection, fixtures: list[dict], now: int) -> list[dict]:
    pair_reports: list[dict] = []
    for fixture in fixtures:
        event_ids = fixture["event_ids"]
        titles = fixture["titles"]
        for left_index in range(len(event_ids)):
            for right_index in range(left_index + 1, len(event_ids)):
                result, relation_key = record_possible_same(
                    connection,
                    event_ids[left_index],
                    event_ids[right_index],
                    actor="possible-same-shadow",
                    now=now,
                )
                pair_reports.append(
                    {
                        "fixture_id": fixture["fixture_id"],
                        "left_title": titles[left_index],
                        "right_title": titles[right_index],
                        "left_event_id": event_ids[left_index],
                        "right_event_id": event_ids[right_index],
                        **_pair_report(result, relation_key),
                    }
                )
    return pair_reports


def _rehearse_retraction(connection, pair_reports: list[dict], now: int) -> dict:
    # Phase 1 keeps one current row per pair; reactivation reuses the key.
    target = next(item for item in pair_reports if item["qualified"])
    retract_possible_same(
        connection,
        target["left_event_id"],
        target["right_event_id"],
        actor="possible-same-shadow",
        now=now + 60,
    )
    active_after_retract = active_possible_same_pairs(connection)
    rerecorded, relation_key = record_possible_same(
        connection,
        target["left_event_id"],
        target["right_event_id"],
        actor="possible-same-shadow",
        now=now + 120,
    )
    active_after_rerecord = active_possible_same_pairs(connection)
    peers = possible_same_peer_events(
        connection, event_id=target["left_event_id"]
    )
    return {
        "target": target,
        "rerecorded": rerecorded,
        "relation_key": relation_key,
        "active_after_retract": active_after_retract,
        "active_after_rerecord": active_after_rerecord,
        "peers": peers,
    }


def _build_checks(
    *,
    pair_reports: list[dict],
    before_events: list[dict],
    after_events: list[dict],
    before_evidence: list[tuple],
    after_evidence: list[tuple],
    active: list[dict],
    components: list[dict],
    rehearsal: dict,
) -> dict[str, bool]:
    expected_qualified = 5
    expected_rejected = 1
    rejected = [item for item in pair_reports if not item["qualified"]]
    wind_rejected = [
        item
        for item in rejected
        if item["fixture_id"].startswith("china-offshore-wind")
    ]
    all_ids = {
        event_id
        for item in pair_reports
        for event_id in (item["left_event_id"], item["right_event_id"])
    }
    return {
        "qualified_count": sum(
            1 for item in pair_reports if item["qualified"]
        ) == expected_qualified,
        "rejected_count": len(rejected) == expected_rejected,
        "wind_punctuation_twin_rejected": bool(
            wind_rejected
            and all(
                item["rejection_reason"] == "identity:equal"
                for item in wind_rejected
            )
        ),
        "identity_unchanged": before_events == after_events,
        "evidence_unchanged": before_evidence == after_evidence,
        "active_count": len(active) == expected_qualified,
        "components": len(components) == 2,
        "retract_one": len(rehearsal["active_after_retract"])
        == expected_qualified - 1,
        "rerecord": bool(rehearsal["rerecorded"])
        and len(rehearsal["active_after_rerecord"]) == expected_qualified,
        "peer_views": bool(rehearsal["peers"])
        and all(peer["event_id"] in all_ids for peer in rehearsal["peers"]),
    }


def run(now: int = DEFAULT_NOW) -> dict:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    event_core.init_event_core_schema(connection)
    init_event_possible_same_schema(connection)

    fixtures = _seed_fixtures(connection, now)
    before_events = _event_rows(connection)
    before_evidence = _evidence_rows(connection)
    pair_reports = _record_pairs(connection, fixtures, now)
    after_events = _event_rows(connection)
    active = active_possible_same_pairs(connection)
    components = active_possible_same_components(connection)
    rehearsal = _rehearse_retraction(connection, pair_reports, now)
    after_evidence = _evidence_rows(connection)
    checks = _build_checks(
        pair_reports=pair_reports,
        before_events=before_events,
        after_events=after_events,
        before_evidence=before_evidence,
        after_evidence=after_evidence,
        active=active,
        components=components,
        rehearsal=rehearsal,
    )
    target = rehearsal["target"]
    return {
        "sample": "possible-same-shadow-20261208",
        "now": now,
        "fixtures": fixtures,
        "pairs": pair_reports,
        "active_pairs": active,
        "components": components,
        "retract_target": {
            "left_event_id": target["left_event_id"],
            "right_event_id": target["right_event_id"],
            "active_after_retract": len(rehearsal["active_after_retract"]),
            "active_after_rerecord": len(rehearsal["active_after_rerecord"]),
            "relation_key": (
                None
                if rehearsal["relation_key"] is None
                else list(rehearsal["relation_key"])
            ),
            "peers": rehearsal["peers"],
        },
        "checks": checks,
        "passed": all(checks.values()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--now", type=int, default=DEFAULT_NOW)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = run(now=args.now)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
