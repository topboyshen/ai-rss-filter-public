"""Synthetic configuration, PG aggregate and retention accounting. No live services."""
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import sender_drain_inventory, simulate_handoff_capacity
from scripts.durable_handoff_cutover import CutoverError
from services import sender_capacity as limits
from test_sender_host_loopback_pg_inventory import DSN, fake  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("value", ["", "4999", "49153", "05000", "+5000", "5000 ", "5e3", "５０００", "5000;"])
def test_invalid_capacity_fails_closed(monkeypatch, value):
    monkeypatch.setenv(limits.ROW_LIMIT_ENV, value)
    with pytest.raises(ValueError, match=limits.ROW_LIMIT_ENV):
        limits.configured_rows()


def test_canonical_row_limit(monkeypatch):
    monkeypatch.delenv(limits.ROW_LIMIT_ENV, raising=False)
    assert limits.configured_rows() == 5000
    for value in (5000, 5001, 32768, 49152):
        monkeypatch.setenv(limits.ROW_LIMIT_ENV, str(value))
        assert limits.configured_rows() == value


# Each process imports all readers at startup under one fixed environment.
CHECK_READERS = """
import sys
sys.path.insert(0, sys.argv[1])
from scripts import observe_handoff_capacity as obs, sender_drain_inventory as inventory
from services import sender_drain_contract as contract, production_admission_lifecycle as life
from services import admission_fence as gate
rows = int(sys.argv[2])
assert obs.SENDER_ROWS == contract.MAX_ROWS == rows
assert obs.PG_SAMPLE_SQL.count(f'LIMIT {rows+1})') == 2
assert inventory.ROWS_SQL.endswith(f'LIMIT {rows+1}')
assert obs.CAPACITY_BYTES == contract.MAX_BYTES == 256 * 1024**2
outbox = ('outbox', 'acked', rows-1, obs.CAPACITY_BYTES-1024, 2, 0, 10, 0)
legacy = ('legacy', 'held', 1, 1024, 0, 0, 0, 0)
sample = obs._postgres_counts([outbox, legacy])
assert contract.validate_sample(obs.validate_sender_sample(sample))['rows'] == rows
assert sample['cleanup_credit'] == sample['legacy']['cleanup_credit'] == 0
for extra in [('legacy', 'held', 2, 1024, 0, 0, 0, 0), ('legacy', 'held', 1, 1025, 0, 0, 0, 0)]:
    try:
        obs._postgres_counts([outbox, extra])
    except obs.ObservationError:
        pass
    else:
        raise AssertionError('shared capacity overflow accepted')
policy = dict(schema=life.SCHEMA, approved_by='synthetic', operation_id='a'*64,
              not_before=0, expires_at=3600, lease_seconds=600, renew_before_seconds=120,
              max_renewals=2, receiver_stop_records=100, receiver_stop_bytes=1024,
              sender_stop_records=rows-1, sender_stop_bytes=1024, minimum_free_bytes=64 * 1024**2)
life.validate_policy(policy)
policy['sender_stop_records'] += 1
try:
    life.validate_policy(policy)
except gate.AdmissionError:
    pass
else:
    raise AssertionError('missing headroom accepted')
print(contract.source_sha256(), life.source_sha256())
"""


def test_startup_matches_sql_validation_and_authority():
    digests = []
    for raw in (None, "5000", "32768", "49152"):
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-c", CHECK_READERS, str(ROOT), raw or "5000"],
            env={} if raw is None else {limits.ROW_LIMIT_ENV: raw},
            text=True, capture_output=True, timeout=10,
        )
        assert process.returncode == 0, process.stderr
        digests.append(process.stdout.split())
    assert digests[0] == digests[1]
    assert all(len(set(values)) == 3 for values in zip(*digests))


def test_insufficient_drain_leases_stop_before_body_fetch(fake, tmp_path):  # noqa: F811
    manifest = fake.manifest
    manifest["inventory_summary"]["states"]["pending"] = 5000
    with pytest.raises(CutoverError, match="first-pass lease capacity"):
        sender_drain_inventory.freeze_bundle(
            fake.connect, DSN, fake.expected, manifest["sender_binding"],
            manifest["control_receipt"], manifest["window"], tmp_path / "bundle", transport=fake.guard,
        )
    assert fake.connections[0].closed
    assert all(event[3] != sender_drain_inventory.ROWS_SQL for event in fake.events if event[0] == "sql")


def test_peak_month_keeps_seven_days_of_acks_and_every_tombstone():
    report = simulate_handoff_capacity.simulate()
    assert report["stop"] is None
    day3, day7, day31 = (report["checkpoints"][key] for key in ("72", "168", "744"))
    assert day3["retained"] == 13000
    assert day7["cleaned"] == 0
    assert day7["retained"] == day31["retained"] == 29000
    assert day31["cleaned"] == 96000
    assert day31["held"] == 1000
    assert day31["hot"] + day31["archived"] == day31["created"] == 124000
    assert max(day31["peak_percent"].values()) < 70


@pytest.mark.parametrize("inputs, resource", [
    ({"max_rows": 5000, "daily_rows": 1200, "held": 300}, "sender_rows"),
    ({"cleanup_batch": 0}, "sender_rows"),
    ({"archive_batch": 0}, "hot_records"),
    ({"charged_bytes": 12288}, "sender_bytes"),
    ({"archive_bytes": 32768}, "archive_bytes"),
    ({"archive_batch": 0, "reserved_bytes": 131072}, "hot_bytes"),
])
def test_pressure_stops_before_exhaustion(inputs, resource):
    stop = simulate_handoff_capacity.simulate(**inputs)["stop"]
    assert stop["resource"] == resource
    assert stop["limit"] * 0.9 <= stop["value"] < stop["limit"]
