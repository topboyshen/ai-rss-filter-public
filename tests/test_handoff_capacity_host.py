import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ops import ai_filter_ops_check as checks
from ops import handoff_capacity as monitor


def sample(**updates):
    values = dict(rows=200, pending=0, inflight=0, held=0, held_approved=0, legacy=0,
                  charged_bytes=60000, hot_records=100, active=0, reserved_bytes=3000000,
                  free_bytes=1 << 33, archive_bytes=0, recovery_due=False,
                  cleanup_lag_s=0, max_attempts=0, last_day_rows=200, last_day_bytes=60000,
                  binding="test", tombstones=0, held_quarantine_ok=True,
                  held_manifest_invalid=False, held_identity_mismatch=False,
                  held_new=0, held_quarantine_sha256="a" * 64)
    return {**values, **updates}


def _manifest(n=1, *, state="held"):
    rows = []
    for index in range(1, n + 1):
        identity = hashlib.sha256(f"held-{index}".encode()).hexdigest()
        row = {
            "delivery_id": identity, "body_sha256": identity, "body_digest": identity,
            "body_bytes": 120, "user_id": 1, "feed_id": 1, "entry_id": index,
            "target_url": "https://receiver.invalid/webhook",
            "signature": "b" * 64, "contract": "contract", "state": state,
            "attempts": 20, "created_at": "2026-12-17T00:00:00.000000Z",
            "next_attempt_at": "2026-12-17T00:00:00.000000Z",
            "lease_token": None, "lease_until": None, "acked_at": None,
            "last_error": "receipt_or_status_requires_review",
        }
        row["row_sha256"] = hashlib.sha256(json.dumps(row, sort_keys=True,
            separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
        rows.append(row)
    rows.sort(key=lambda item: item["delivery_id"])
    doc = {
        "schema": "ai-filter-historical-held-quarantine-v1",
        "created_at": "2026-12-18T00:00:00Z",
        "authorization": "test approval",
        "state": "held", "count": n,
        "total_body_bytes": sum(row["body_bytes"] for row in rows),
        "identities_sha256": hashlib.sha256(json.dumps(rows, sort_keys=True,
            separators=(",", ":"), ensure_ascii=True).encode()).hexdigest(),
        "rows": rows,
    }
    return doc


class CapacityTests(unittest.TestCase):
    def test_thresholds_and_queue(self):
        for values, level, mode in (
            ({}, "OK", "open"),
            ({"rows": 3500}, "WARN", "open"),
            ({"rows": 4000}, "CRIT", "open"),
            ({"rows": 4500}, "STOP", "drain"),
            ({"held": 1}, "STOP", "closed"),
            ({"active": 120}, "STOP", "closed"),
            ({"inflight": 1, "active": 4, "pending": 123}, "STOP", "closed"),
            ({"hot_records": 3700}, "STOP", "closed"),
            ({"reserved_bytes": 224 * monitor.MIB}, "STOP", "closed"),
            ({"archive_bytes": monitor.ARCHIVE_BYTES}, "STOP", "closed"),
            ({"free_bytes": 1000}, "STOP", "closed"),
            ({"max_attempts": 10}, "STOP", "closed"),
            ({"cleanup_lag_s": 3601}, "CRIT", "open"),
        ):
            with self.subTest(values=values):
                result = monitor.evaluate(sample(**values), 5000)
                self.assertEqual((result["level"], result["proposed"]), (level, mode))
        self.assertEqual(monitor.evaluate(sample(rows=29000), 49152)["level"], "OK")

    def test_approved_historical_held_counts_capacity_without_blocking(self):
        approved = monitor.evaluate(sample(held=7, held_approved=7, rows=11), 49152)
        self.assertEqual((approved["level"], approved["proposed"]), ("OK", "open"))
        self.assertIn("sender_rows", approved["basis_points"])
        self.assertNotIn("held_new", approved["basis_points"])
        for updates, reason in (
            ({"held": 8, "held_approved": 7, "held_new": 1}, "new_held"),
            ({"held": 7, "held_approved": 7, "held_identity_mismatch": True}, "held_identity_mismatch"),
            ({"held": 7, "held_approved": 7, "held_manifest_invalid": True}, "held_manifest_invalid"),
        ):
            result = monitor.evaluate(sample(**updates), 49152)
            self.assertEqual((result["level"], result["proposed"]), ("STOP", "closed"), updates)
            self.assertIn(reason, result["reasons"])

    def test_quarantine_manifest_hash_and_identity_verification(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manifest.json"
            doc = _manifest(2)
            raw = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()
            path.write_bytes(raw)
            os.chmod(path, 0o600)
            config = {"held_quarantine_path": str(path),
                      "held_quarantine_sha256": hashlib.sha256(raw).hexdigest()}
            values = {"held": 2, "held_rows": [{k: v for k, v in row.items() if k != "row_sha256"}
                                               for row in doc["rows"]]}
            verified = monitor.verify_held_quarantine(values, config)
            self.assertTrue(verified["held_quarantine_ok"])
            self.assertEqual((verified["held_approved"], verified["held_new"]), (2, 0))
            self.assertNotIn("held_rows", values)
            def db_row(row):
                return {k: v for k, v in row.items() if k != "row_sha256"}
            extra = db_row(doc["rows"][0])
            extra["delivery_id"] = hashlib.sha256(b"new").hexdigest()
            extra["body_sha256"] = extra["delivery_id"]
            extra["body_digest"] = extra["delivery_id"]
            new_result = monitor.verify_held_quarantine(
                {"held": 3, "held_rows": [db_row(row) for row in doc["rows"]] + [extra]}, config)
            self.assertFalse(new_result["held_quarantine_ok"])
            self.assertEqual(new_result["held_new"], 1)
            changed = [db_row(row) for row in doc["rows"]]
            changed[0]["attempts"] = 19
            bad_row = monitor.verify_held_quarantine({"held": 2, "held_rows": changed}, config)
            self.assertTrue(bad_row["held_identity_mismatch"])
            path.write_bytes(raw + b" ")
            corrupt = monitor.verify_held_quarantine({"held": 2, "held_rows": [db_row(row) for row in doc["rows"]]}, config)
            self.assertTrue(corrupt["held_manifest_invalid"])
            self.assertFalse(corrupt["held_quarantine_ok"])

    def test_latched_producer_no_auto_resume(self):
        with tempfile.TemporaryDirectory() as d, patch.object(monitor, "STATE", Path(d)), \
                patch.object(monitor, "PRIVATE", Path(d)), \
                patch.object(monitor, "CONFIG", Path(d) / "config.json"):
            (Path(d) / "config.json").write_text('{"mode":"open"}')
            def report(values):
                base = sample(**values)
                return dict(base, **monitor.evaluate(base, 5000), requested="open")
            monitor.publish(dict(report({"held": 1}), sampled_at=100))
            self.assertEqual((Path(d) / "gate").read_bytes(), b"v1 100 closed\n")
            monitor.publish(dict(report({}), sampled_at=101))
            self.assertEqual((Path(d) / "gate").read_bytes(), b"v1 101 closed\n")
            self.assertEqual((Path(d) / "gate").stat().st_mode & 0o777, 0o644)
            with patch.object(checks, "Path", return_value=Path(d) / "status.json"):
                result = checks.check_handoff_capacity(None, 101)
                self.assertFalse(result.ok)
                self.assertIn("operator_review", result.detail)
                self.assertIn("stale", checks.check_handoff_capacity(None, 300).detail)
            saved = json.loads((Path(d) / "status.json").read_text())
            self.assertTrue(saved["latched"])
            self.assertEqual(saved["held_new"], 0)

    def test_sample_lock_wait_and_transient_error_without_latch(self):
        self.assertGreaterEqual(monitor.SAMPLE_LOCK_WAIT_S, 10)
        with tempfile.TemporaryDirectory() as d, patch.object(monitor, "STATE", Path(d)), \
                patch.object(monitor, "PRIVATE", Path(d)), \
                patch.object(monitor, "CONFIG", Path(d) / "config.json"):
            (Path(d) / "config.json").write_text('{"mode":"open"}')
            error = dict(sampled_at=100, level="STOP", reasons=["sample_ValueError"],
                         requested="closed", proposed="closed")
            monitor.publish(error, latch_on_stop=False)
            self.assertFalse((Path(d) / "STOP").exists())
            self.assertEqual((Path(d) / "gate").read_bytes(), b"v1 100 closed\n")
            saved = json.loads((Path(d) / "status.json").read_text())
            self.assertEqual(saved["reasons"], ["sample_ValueError"])
            self.assertFalse(saved["latched"])
            monitor.publish(dict(sampled_at=115, level="OK", reasons=[],
                                 requested="open", proposed="open"))
            self.assertEqual((Path(d) / "gate").read_bytes(), b"v1 115 open\n")
            saved = json.loads((Path(d) / "status.json").read_text())
            self.assertEqual(saved["level"], "OK")
            self.assertFalse(saved["latched"])
            monitor.publish(dict(sampled_at=130, level="STOP", reasons=["new_held"],
                                 requested="open", proposed="closed"))
            self.assertTrue((Path(d) / "STOP").exists())

    def test_checker_level_and_staleness(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "status.json"
            monitor.atomic(p, json.dumps(dict(
                sampled_at=10, level="OK", gate="open", reasons=[],
                held_approved=7, held_new=0, held_quarantine_ok=True,
                held_quarantine_sha256="a" * 64,
            )).encode())
            with patch.object(checks, "Path", return_value=p):
                ok = checks.check_handoff_capacity(None, 100)
                self.assertTrue(ok.ok)
                self.assertIn("held_approved=7", ok.detail)
                self.assertFalse(checks.check_handoff_capacity(None, 101).ok)
                os.chmod(p, 0o644)
                self.assertFalse(checks.check_handoff_capacity(None, 10).ok)

    def test_archive_failure_and_identity_change(self):
        config = dict(mode="open", archive=True, max_rows=49152, binding="test")
        with patch.object(monitor, "sample", return_value=sample(hot_records=2000)), \
                patch.object(monitor, "check_images"), patch.object(monitor, "archive_batch", side_effect=OSError()):
            result = monitor.cycle(config, 10, {"archive_failures": 3})
            self.assertEqual(result["archive_failures"], 4)
            self.assertEqual(result["proposed"], "closed")
            with self.assertRaises(ValueError):
                monitor.cycle({**config, "binding": "changed"}, 10, {})
            with self.assertRaises(ValueError):
                monitor.cycle(config, 10, {"tombstones": 1})

    def test_restore_gate_checker(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            base = {"schema": "ai-filter-staged-restore-v1", "stage": 2,
                    "enabled_feeds": [101, 102, 103, 104, 105], "last_check_at": 100}
            monitor.atomic(p, json.dumps({**base, "status": "observing"}).encode())
            with patch.object(checks, "Path", return_value=p):
                ok = checks.check_restore_gate(None, 105)
                self.assertTrue(ok.ok)
                self.assertIn("observing stage=2 feeds=5", ok.detail)
                self.assertFalse(checks.check_restore_gate(None, 300).ok)
            monitor.atomic(p, json.dumps({**base, "status": "stopped", "stop_reason": "new_held"}).encode())
            with patch.object(checks, "Path", return_value=p):
                stopped = checks.check_restore_gate(None, 105)
                self.assertFalse(stopped.ok)
                self.assertIn("restore stopped stage=2 reason=new_held", stopped.detail)
            monitor.atomic(p, json.dumps({**base, "status": "complete"}).encode())
            with patch.object(checks, "Path", return_value=p):
                self.assertTrue(checks.check_restore_gate(None, 100000).ok)


if __name__ == "__main__":
    unittest.main()
