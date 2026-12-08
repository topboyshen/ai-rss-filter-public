"""Phase-2 deterministic qualification on the phase-1 storage contract."""

from __future__ import annotations

import json
import runpy
import sqlite3
from pathlib import Path

import pytest

from db import event_core
from db.event_core import EventCoreSchemaError
from db.event_possible_same import (
    active_possible_same_pairs as stored_pairs,
    init_event_possible_same_schema,
    retract_possible_same,
)
from services.event_possible_same_qualify import (
    possible_same_evidence_fingerprint,
    qualify_possible_same_pair,
    record_possible_same,
)
from services.event_possible_same_read import (
    active_possible_same_components,
    active_possible_same_pairs,
    possible_same_peer_events,
)
from services.event_possible_same_shadow import scan_possible_same_shadow

NOW = 1_800_000_000
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "event_layer_possible_same"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    event_core.init_event_core_schema(conn)
    init_event_possible_same_schema(conn)
    return conn


def _events(conn: sqlite3.Connection, titles: list[str]) -> list[str]:
    event_ids: list[str] = []
    for index, title in enumerate(titles):
        event_id = event_core.resolve_or_create_event(
            conn,
            {"test": f"possible-same:{index}"},
            title=title,
            event_type="other",
            direction="中性",
            priority=8.0,
            occurred_at=NOW - (index + 1) * 600,
            strategy_version="test",
            model_version="test",
            now=NOW,
        )
        event_core.upsert_event_evidence(
            conn,
            event_id,
            source_uri=f"https://source.test/{index}",
            source_name="phase-2 test",
            claim_key=f"claim:{index}",
            claim_text=title,
            observed_at=NOW,
            now=NOW,
        )
        event_ids.append(event_id)
    return event_ids


def _event_rows(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT event_id, title, version, merge_state, merged_into "
        "FROM events ORDER BY event_id"
    ).fetchall()


def _evidence_rows(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT event_id, source_uri, claim_key, claim_text "
        "FROM event_evidence ORDER BY event_id, source_uri"
    ).fetchall()


def test_record_persists_qualified_pair_and_preserves_sources():
    conn = _conn()
    openai = _load("openai_trio.json")["titles"]
    event_ids = _events(conn, openai[:2])
    before_events = _event_rows(conn)
    before_evidence = _evidence_rows(conn)

    result, key = record_possible_same(
        conn, event_ids[0], event_ids[1], actor="phase-2-test", now=NOW + 10
    )
    assert result.qualified, result.rejection_reason
    assert key == tuple(sorted(event_ids[:2])) + ("possible-same-v1",)
    assert stored_pairs(conn) == [tuple(sorted(event_ids[:2]))]
    assert active_possible_same_pairs(conn)[0]["event_ids"] == tuple(
        sorted(event_ids[:2])
    )
    assert _event_rows(conn) == before_events
    assert _evidence_rows(conn) == before_evidence

    components = active_possible_same_components(conn)
    assert len(components) == 1
    assert components[0]["event_ids"] == sorted(event_ids[:2])
    peers = possible_same_peer_events(conn, event_id=event_ids[0])
    assert [peer["event_id"] for peer in peers] == [event_ids[1]]
    assert peers[0]["title"] == openai[1]


def test_record_rejects_unqualified_pair_without_write():
    conn = _conn()
    event_ids = _events(conn, ["OpenAI发布新模型", "某公司宣布人事变动"])
    result, key = record_possible_same(
        conn, event_ids[0], event_ids[1], actor="phase-2-test", now=NOW
    )
    assert not result.qualified
    assert result.rejection_reason == "anchors:insufficient"
    assert key is None
    assert stored_pairs(conn) == []


def test_retract_and_reactivate_keep_event_and_source_rows():
    conn = _conn()
    openai = _load("openai_trio.json")["titles"]
    event_ids = _events(conn, openai[:2])
    before_events = _event_rows(conn)
    before_evidence = _evidence_rows(conn)
    record_possible_same(conn, event_ids[0], event_ids[1], actor="test", now=NOW)

    retract_possible_same(
        conn, event_ids[0], event_ids[1], actor="test", now=NOW + 10
    )
    assert stored_pairs(conn) == []
    assert _event_rows(conn) == before_events
    assert _evidence_rows(conn) == before_evidence

    rerecorded, key = record_possible_same(
        conn, event_ids[0], event_ids[1], actor="test", now=NOW + 20
    )
    assert rerecorded.qualified
    assert key is not None
    assert stored_pairs(conn) == [tuple(sorted(event_ids[:2]))]
    assert _event_rows(conn) == before_events
    assert _evidence_rows(conn) == before_evidence


def test_missing_schema_fails_closed_and_read_model_is_empty():
    conn = sqlite3.connect(":memory:")
    event_core.init_event_core_schema(conn)
    event_ids = _events(conn, ["OpenAI发布新模型", "OpenAI发布新模型二"])
    assert active_possible_same_pairs(conn) == []
    assert active_possible_same_components(conn) == []
    with pytest.raises(EventCoreSchemaError):
        record_possible_same(conn, event_ids[0], event_ids[1], actor="test", now=NOW)


def test_filing_boilerplate_and_st_prefix_do_not_qualify():
    left = "*ST雅博：关于拟聘任年度审计机构变更项目质量控制复核人的公告"
    right = "ST三木：关于部分债务逾期暨担保进展的公告"
    result = qualify_possible_same_pair(left, right)
    assert not result.qualified
    assert result.rejection_reason == "anchors:insufficient"


def test_qualification_rejects_denial_window_number_and_merged_state():
    openai = _load("openai_trio.json")["titles"]
    left = openai[0]

    denial = qualify_possible_same_pair(
        left, "OpenAI、Anthropic否认后量子密码迁移提前"
    )
    assert not denial.qualified
    assert denial.rejection_reason == "denial:asymmetric"

    outside = qualify_possible_same_pair(
        {"title": left, "occurred_at": 0},
        {"title": openai[1], "occurred_at": 72 * 3600 + 1},
    )
    assert not outside.qualified
    assert outside.rejection_reason == "window:outside"

    numbers = qualify_possible_same_pair(
        "OpenAI、Anthropic后量子密码项目投入100亿元",
        "OpenAI、Anthropic后量子密码项目投入200亿元",
    )
    assert not numbers.qualified
    assert numbers.rejection_reason == "numbers:conflict"

    merged = qualify_possible_same_pair(
        {"title": left, "merge_state": "merged"},
        {"title": openai[1], "merge_state": "active"},
    )
    assert not merged.qualified
    assert merged.rejection_reason == "merge_state:merged"


def test_evidence_fingerprint_is_stable_and_changes_with_evidence():
    openai = _load("openai_trio.json")["titles"]
    first = qualify_possible_same_pair(
        {"title": openai[0], "source_uris": ["https://a.test"]},
        {"title": openai[1], "source_uris": ["https://b.test"]},
    )
    second = qualify_possible_same_pair(
        {"title": openai[0], "source_uris": ["https://a.test"]},
        {"title": openai[1], "source_uris": ["https://c.test"]},
    )
    assert first.qualified and second.qualified
    assert possible_same_evidence_fingerprint(first) == possible_same_evidence_fingerprint(
        qualify_possible_same_pair(
            {"title": openai[0], "source_uris": ["https://a.test"]},
            {"title": openai[1], "source_uris": ["https://b.test"]},
        )
    )
    assert possible_same_evidence_fingerprint(first) != possible_same_evidence_fingerprint(
        second
    )


def test_shadow_scan_dry_run_does_not_write():
    conn = _conn()
    openai = _load("openai_trio.json")["titles"]
    _events(conn, openai + ["某公司宣布人事变动"])
    result = scan_possible_same_shadow(conn, now=NOW, max_events=10, write=False)
    assert result.scanned_events == 4
    assert result.qualified_pairs == 3
    assert result.written_pairs == 0
    assert stored_pairs(conn) == []


def test_shadow_scan_writes_edges_and_preserves_rows():
    conn = _conn()
    openai = _load("openai_trio.json")["titles"]
    _events(conn, openai)
    before_events = _event_rows(conn)
    before_evidence = _evidence_rows(conn)

    result = scan_possible_same_shadow(conn, now=NOW, max_events=10, write=True)
    assert result.scanned_events == 3
    assert result.qualified_pairs == 3
    assert result.written_pairs == 3
    assert result.errors == 0
    assert len(stored_pairs(conn)) == 3
    assert _event_rows(conn) == before_events
    assert _evidence_rows(conn) == before_evidence


def test_shadow_scan_respects_max_events():
    conn = _conn()
    openai = _load("openai_trio.json")["titles"]
    _events(conn, openai + ["某公司宣布人事变动"])
    result = scan_possible_same_shadow(conn, now=NOW, max_events=2, write=False)
    assert result.scanned_events == 2


def test_shadow_sample_script_passes_end_to_end(tmp_path):
    path = (
        Path(__file__).resolve().parent.parent
        / "scripts"
        / "possible_same_shadow_sample.py"
    )
    module = runpy.run_path(str(path), run_name="possible_same_shadow_sample")
    report = module["run"]()
    assert report["passed"] is True
    assert report["checks"]["identity_unchanged"] is True
    assert report["checks"]["evidence_unchanged"] is True
    assert len(report["active_pairs"]) == 5
    assert len(report["components"]) == 2

    output = tmp_path / "shadow-sample.json"
    assert module["main"](["--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["passed"] is True


def test_shadow_scan_cli_dry_run_guard_and_write(tmp_path, capsys):
    scan_path = (
        Path(__file__).resolve().parent.parent
        / "scripts"
        / "possible_same_shadow_scan.py"
    )
    module = runpy.run_path(str(scan_path), run_name="possible_same_shadow_scan")
    with pytest.raises(SystemExit):
        module["main"](["--write"])

    db_path = tmp_path / "scan.sqlite"
    conn = sqlite3.connect(db_path)
    event_core.init_event_core_schema(conn)
    event_ids = _events(conn, _load("openai_trio.json")["titles"])
    conn.commit()
    conn.close()

    assert module["main"](
        ["--db", str(db_path), "--now", str(NOW), "--write", "--max-events", "10"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scanned_events"] == 3
    assert payload["written_pairs"] == 3

    with sqlite3.connect(db_path) as check:
        assert len(stored_pairs(check)) == 3
        assert {row[0] for row in check.execute("SELECT event_id FROM events")} == set(
            event_ids
        )
