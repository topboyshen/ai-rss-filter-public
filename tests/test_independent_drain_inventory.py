"""Real private queue/journal/receipt files and SQLite, never production."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("drain", ROOT / "scripts/independent_drain_inventory.py")
drain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drain)


class IndependentInventoryTests(unittest.TestCase):
    def test_isolated_legacy_verifier_can_load_journal_url_validation(self):
        verifier = ROOT / "ops/miniflux/held-access/verify_legacy.py"
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(verifier), "--help"],
                cwd=cwd, capture_output=True, text=True, timeout=15,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--container", result.stdout)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="actual-drain-", dir=os.environ.get("AI_FILTER_CUTOVER_EVIDENCE_DIR")))
        self.spool, self.journal, self.db = (self.root / n for n in ("spool", "journal", "cache.db"))
        for folder in (self.spool, self.journal, self.spool / "inflight", self.spool / "dead-letter"):
            folder.mkdir(mode=0o700)
        for path in (self.spool / ".lock", self.journal / ".lock"):
            self.write(path, b"")
        store = drain.capacity.receipt.ReceiptStore(self.spool)
        record, _ = store.accept(b"synthetic exact bytes", {"entries": []},
                                 strategy="synthetic", revision="synthetic", accepted_at=100.0)
        self.record, self.store = record, store
        store.update_status(record["delivery_id"], status="completed", completion={"synthetic": True})
        with sqlite3.connect(self.db) as connection:
            connection.execute("CREATE TABLE app_meta (k TEXT PRIMARY KEY,v TEXT NOT NULL)")
            connection.executemany("INSERT INTO app_meta VALUES (?,?)", zip(drain.META_KEYS, ("5", "5", "100")))
        os.chmod(self.db, 0o600)
        self.spec = {"spool": str(self.spool), "journal": str(self.journal), "database": str(self.db),
                     "identities": {"spool": drain.directory_identity(self.spool),
                                    "journal": drain.directory_identity(self.journal),
                                    "database": drain._identity(self.db.lstat())}}

    @staticmethod
    def write(path, raw):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)

    @staticmethod
    def sender():
        # Sampler protocol fixture only; real PostgreSQL is a separate native test.
        return drain.capacity._postgres_counts([("outbox", "acked", 1, 1024, 1, 0, 1, 0)])

    def _terminal_with_locks(self, count):
        folder = self.journal / ".locks"
        folder.mkdir(mode=0o700)
        paths = []
        for i in range(count):
            link = f"https://example.invalid/held/{i}"
            key = drain.continuations.identity("synthetic", link)[2]
            value = {"schema": 1, "article_key": key, "link": link, "strategy_version": "synthetic",
                     "state": "completed", "attempts": 1, "created_at": 100, "updated_at": 101, "next_attempt_at": 102}
            self.write(self.journal / (key + ".json"), json.dumps(value).encode())
            paths.append(folder / (key + ".lock"))
            self.write(paths[-1], b"")
        return paths

    def _receipt_change(self):
        path = self.spool / "receipts" / (self.record["delivery_id"] + ".json")
        raw = path.read_bytes()
        value = drain.capacity.journal_module.parsed(raw)
        value["completion"] = {"different": True}
        replacement = drain.capacity.receipt._encode_record(value)
        self.assertNotEqual(raw, replacement)
        self.assertEqual(len(raw), len(replacement))
        return path, replacement

    def test_equal_size_completed_receipts_are_bound_to_the_evidence(self):
        path, replacement = self._receipt_change()
        with self.sample() as before:
            self.assertTrue(before["storage_drained"])
        path.write_bytes(replacement)
        with self.sample() as after:
            self.assertTrue(after["storage_drained"])
            for key in ("states", "bytes_read", "records", "reserved_bytes"):
                self.assertEqual(before["receiver"][key], after["receiver"][key])
            self.assertNotEqual(before["evidence_sha256"], after["evidence_sha256"])

    def test_receipt_change_during_sender_read_stops_before_yield(self):
        path, replacement = self._receipt_change()

        def changed():
            path.write_bytes(replacement)
            return self.sender()

        with self.assertRaisesRegex(drain.InventoryError, "inventory file changed"), self.sample(postgres=changed):
            self.fail("a stale receipt was exposed")

    def test_new_work_during_sender_read_stops_before_yield(self):
        def changed():
            self.write(self.spool / "inflight" / ("a" * 64 + ".json"), b"unexpected")
            return self.sender()

        with self.assertRaisesRegex(drain.InventoryError, "inventory directory changed"), self.sample(postgres=changed):
            self.fail("a late task escaped the scan")

    def test_journal_changed_in_place_after_read_stops_before_yield(self):
        self._terminal_with_locks(1)
        path = next(self.journal.glob("*.json"))

        def changed():
            original = path.read_bytes()
            modified = original.replace(b'"attempts": 1', b'"attempts": 2')
            self.assertNotEqual(original, modified)
            self.assertEqual(len(original), len(modified))
            path.write_bytes(modified)
            return self.sender()

        with self.assertRaisesRegex(drain.InventoryError, "inventory file changed"), self.sample(postgres=changed):
            self.fail("a stale continuation was exposed")

    def test_publication_lag_introduced_by_sender_sample_blocks(self):
        def changed():
            with sqlite3.connect(self.db) as connection:
                connection.execute("UPDATE app_meta SET v='6' WHERE k=?", (drain.META_KEYS[0],))
            return self.sender()

        with self.sample(postgres=changed) as result:
            self.assertIn("publication_not_caught_up", result["blockers"])
            self.assertFalse(result["storage_drained"])

    def test_discovery_does_not_spend_the_locked_read_budget_on_payloads(self):
        count = 16
        paths = self._terminal_with_locks(count)
        original = drain.Reader.json
        calls = []

        def checked(reader, path, *args):
            if path.parent == self.journal:
                for lock in paths:
                    with lock.open("rb") as handle, self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                calls.append(path)
            return original(reader, path, *args)

        # A smaller work budget makes the large-directory regression reproducible
        # on hosts with low fd limits. These records only use the base allowance.
        with mock.patch.object(drain, "MAX_FILES", 100), mock.patch.object(drain.Reader, "json", checked):
            with self.sample() as result:
                self.assertEqual(len(result["lock_identities"]), count + 2)
                self.assertEqual(result["journal"]["completed"], count)
                self.assertLessEqual(result["files_inspected"], 100)
                self.assertFalse(result["switch_authorized"])
        self.assertCountEqual(calls, self.journal.glob("*.json"))
        with mock.patch.object(drain, "MAX_FILES", 60), self.assertRaisesRegex(drain.InventoryError, "file budget"):
            with self.sample():
                self.fail("a partial inventory cannot be returned")

    def test_only_additional_journal_identities_earn_fixed_work(self):
        self.assertEqual(drain.continuations.MAX_RECORDS, 8192)
        for records, locks, limit in (
            (0, 0, 24000), (4096, 4096, 24000), (4097, 4096, 24003),
            (4096, 4097, 24002), (5000, 5000, 28520),
            (8192, 8192, 44480), (9000, 9000, 44480),
        ):
            with self.subTest(records=records, locks=locks):
                self.assertEqual(drain.journal_file_limit(records=records, locks=locks), limit)

    def test_larger_journal_keeps_a_single_budget_including_spool_and_extra_chunks(self):
        self._terminal_with_locks(8)
        with self.sample() as baseline:
            total = baseline["files_inspected"]
            evidence = baseline["evidence_sha256"]

        # Scale the base down to exercise an exact fit with four additional
        # identities. The second lock enumeration crosses the base at scale.
        base = total - 4 * 5
        with mock.patch.object(drain, "BASE_JOURNAL_CAPACITY", 4):
            with mock.patch.object(drain, "MAX_FILES", base):
                with self.sample() as result:
                    self.assertEqual(result["files_inspected"], total)
                    self.assertEqual(result["evidence_sha256"], evidence)
                    self.assertEqual(result["journal"]["completed"], 8)
                    self.assertEqual(len(result["lock_identities"]), 10)
                    self.assertFalse(result["switch_authorized"])
            with mock.patch.object(drain, "MAX_FILES", base - 1), self.assertRaisesRegex(
                    drain.InventoryError, "file budget"), self.sample():
                self.fail("discovery or final read escaped the budget")

            payload = next(self.journal.glob("*.json"))
            payload.write_bytes(payload.read_bytes().ljust(65537, b" "))
            with mock.patch.object(drain, "MAX_FILES", base), self.assertRaisesRegex(
                    drain.InventoryError, "file budget"), self.sample():
                self.fail("a second block consumed an extra allowance")
            with mock.patch.object(drain, "MAX_BYTES", 100), self.assertRaisesRegex(
                    drain.InventoryError, "byte budget"), self.sample():
                self.fail("a journal credit cannot buy bytes")

    def test_low_descriptor_limit_refuses_before_holding_identity_locks(self):
        paths = self._terminal_with_locks(3)
        with mock.patch.object(drain.resource, "getrlimit", return_value=(4, 4096)):
            with self.assertRaisesRegex(drain.InventoryError, "RLIMIT_NOFILE"), self.sample():
                self.fail("cannot sample with insufficient descriptors")
        for lock in [*paths, self.spool / ".lock", self.journal / ".lock"]:
            with drain.existing_lock(lock):
                pass

    def test_descriptor_slots_include_sqlite_and_do_not_double_count_root_locks(self):
        # fd 12 is already above the soft limit, so it consumes no usable slot.
        with mock.patch.object(drain.resource, "getrlimit", return_value=(10, 100)), \
                mock.patch.object(drain.os, "listdir", side_effect=[
                    FileNotFoundError(), ["0", "1", "2", "12"], ["0", "1", "2", "12"]]):
            self.assertTrue(drain.lock_descriptors_available(4, roots_held=True))
            self.assertFalse(drain.lock_descriptors_available(4, roots_held=False))

    def test_lock_discovery_rejects_unknown_or_linked_lock_directories(self):
        lock, = self._terminal_with_locks(1)
        lock.rename(lock.with_name("unexpected.lock"))
        with self.assertRaisesRegex(drain.InventoryError, "unknown journal identity lock"), self.sample():
            self.fail("a malformed lock cannot pass")
        real = self.root / "elsewhere"
        lock.parent.rename(real)
        lock.parent.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(drain.InventoryError, "unsafe inventory directory"), self.sample():
            self.fail("a linked directory cannot pass")

    def test_lock_replaced_before_yield_is_not_an_inventory(self):
        lock, = self._terminal_with_locks(1)

        def changed():
            lock.unlink()
            self.write(lock, b"")
            return self.sender()

        with self.assertRaisesRegex(drain.InventoryError, "lock replaced"), self.sample(postgres=changed):
            self.fail("the caller must not act on a replaced lock")

    def test_lock_set_change_and_bad_payload_refuse_even_after_discovery(self):
        lock, = self._terminal_with_locks(1)
        original = drain.retain_journal_locks

        def changed(*args):
            found = original(*args)
            self.write(lock.with_name("f" * 64 + ".lock"), b"")
            return found

        with mock.patch.object(drain, "retain_journal_locks", changed), \
                self.assertRaisesRegex(drain.InventoryError, "lock inventory changed"), self.sample():
            self.fail("the lock set changed")
        payload = next(self.journal.glob("*.json"))
        payload.write_bytes(b"broken")
        with self.assertRaises(json.JSONDecodeError), self.sample():
            self.fail("a malformed record cannot pass")
        self.assertEqual(payload.read_bytes(), b"broken")

    @contextmanager
    def sample(self, **kwargs):
        with drain.locked_inventory(self.spec, postgres=kwargs.pop("postgres", self.sender), **kwargs) as value:
            yield value

    def test_actual_empty_storage_locks_retained_and_no_switch_permit(self):
        before = {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with self.sample() as value:
            self.assertTrue(value["storage_drained"])
            self.assertFalse(value["switch_authorized"])
            for lock in (self.spool / ".lock", self.journal / ".lock"):
                with lock.open("rb") as stream:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(value["sender"]["states"]["held"], 0)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_staging_review_retains_lock_and_blocks_drain(self):
        from services import natural_overflow_staging as staging

        link = "https://article.invalid/staged"
        with mock.patch.dict(os.environ, AI_FILTER_DB_PATH=str(self.db)):
            self.assertEqual(staging.stage("old", link, {
                "title": "t", "link": link, "summary": "", "prompt": "p",
                "feed_url": "https://feed.invalid/f", "few_shot_context": "",
            }, frozen_result={"kind": "scored"}), "stored")
            self.assertEqual(staging.promote("next")["manual_review"], 1)
            with self.sample() as value:
                self.assertFalse(value["storage_drained"])
                self.assertIn("staging_review_required", value["blockers"])
                self.assertEqual(value["staging"]["manual_review"], 1)
                with (staging.staging_directory() / ".lock").open("rb") as stream:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_absent_postgres_is_not_synthetic_zero(self):
        with self.sample(postgres=None) as value:
            self.assertFalse(value["storage_drained"])
            self.assertIn("postgres_not_observed", value["blockers"])

    def envelope(self, folder=None, **changes):
        task = {"entries": [], "type": "refresh"}
        digest = hashlib.sha256(json.dumps(task, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        value = {"task": task, "digest": digest, "version": 1, "attempts": 0, **changes}
        self.write((folder or self.spool) / (digest + ".json"), json.dumps(value).encode())

    def test_pending_queue_blocks(self):
        self.envelope()
        with self.sample() as value:
            self.assertIn("queue_pending", value["blockers"])

    def test_inflight_blocks_and_frozen_result_is_not_empty(self):
        self.envelope(self.spool / "inflight", frozen_result={"score": 4})
        with self.sample() as value:
            self.assertIn("queue_inflight", value["blockers"])

    def test_archive_intent_blocks(self):
        self.envelope(archive_pending={"synthetic": True})
        with self.sample() as value:
            self.assertIn("archive_pending", value["blockers"])

    def test_uncompleted_receipt_blocks_even_queue_empty(self):
        self.store.accept(b"another", {"entries": [{"id": 2}]}, strategy="synthetic", revision="synthetic")
        with self.sample() as value:
            self.assertIn("uncompleted_receipts", value["blockers"])

    def test_publication_read_of_stopped_wal_database_does_not_create_sidecars(self):
        connection = sqlite3.connect(self.db)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            connection.close()
        before = set(self.root.iterdir())
        self.assertFalse(any(p.name.endswith(("-wal", "-shm")) for p in before))
        counters = drain._publication(drain.Reader(5), self.db, self.spec["identities"]["database"])
        self.assertEqual(counters["published"], 5)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_publication_reads_committed_wal_and_rejects_incomplete_storage(self):
        connection = sqlite3.connect(self.db)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("UPDATE app_meta SET v='9' WHERE k=?", (drain.META_KEYS[0],))
            connection.commit()
            counters = drain._publication(drain.Reader(5), self.db, self.spec["identities"]["database"])
            self.assertEqual(counters["input"], 9)
        finally:
            connection.close()
        for suffix in ("-shm", "-wal", "-journal"):
            sidecar = Path(str(self.db) + suffix)
            self.write(sidecar, b"")
            try:
                with self.assertRaises(drain.InventoryError):
                    drain._publication(drain.Reader(5), self.db, self.spec["identities"]["database"])
            finally:
                sidecar.unlink()

    def test_sidecars_appearing_during_a_frozen_read_invalidate_the_result(self):
        connect = sqlite3.connect

        def changed(*args, **kwargs):
            connection = connect(*args, **kwargs)
            for suffix in ("-shm", "-wal"):
                self.write(Path(str(self.db) + suffix), b"")
            return connection

        with mock.patch.object(drain.sqlite3, "connect", changed):
            with self.assertRaisesRegex(drain.InventoryError, "database changed"):
                drain._publication(drain.Reader(5), self.db, self.spec["identities"]["database"])

    def test_inventory_rejects_linked_sidecars_without_opening_sqlite(self):
        self.write(Path(str(self.db) + "-wal"), b"")
        Path(str(self.db) + "-shm").symlink_to(self.db)
        with mock.patch.object(drain.sqlite3, "connect", side_effect=AssertionError("opened unsafe storage")):
            with self.assertRaisesRegex(drain.InventoryError, "unsafe SQLite sidecar"):
                drain._publication(drain.Reader(5), self.db, self.spec["identities"]["database"])

    def test_publication_lag_blocks(self):
        with sqlite3.connect(self.db) as connection:
            connection.execute("UPDATE app_meta SET v='6' WHERE k=?", (drain.META_KEYS[0],))
        with self.sample() as value:
            self.assertIn("publication_not_caught_up", value["blockers"])

    def test_sender_pending_or_inflight_blocks(self):
        for state in ("pending", "inflight"):
            with self.subTest(state=state):
                value = self.sender()
                value["states"][state] = 1
                value["rows"] += 1
                value["outbox_rows"] += 1
                with self.sample(postgres=lambda: value) as result:
                    self.assertIn("sender_unfinished", result["blockers"])

    def test_held_outbox_or_legacy_never_claims_independent_zero(self):
        for source, blocker in (("outbox", "sender_held_retained"), ("legacy", "sender_legacy_held")):
            value = drain.capacity._postgres_counts([(source, "held", 1, 1024, 0, 0, 0, 0)])
            with self.subTest(source=source), self.sample(postgres=lambda: value) as result:
                self.assertFalse(result["storage_drained"])
                self.assertFalse(result["switch_authorized"])
                self.assertIn(blocker, result["blockers"])

    def test_old_outbox_only_sample_cannot_hide_legacy(self):
        for value in ({"states": {"pending": 0, "inflight": 0, "held": 0, "acked": 0}, "rows": 0},
                      {**self.sender(), "legacy": {}}):
            with self.subTest(value=value), self.assertRaises((drain.capacity.ObservationError, KeyError)), \
                    self.sample(postgres=lambda: value):
                pass

    def test_terminal_journal_retained_not_automatically_erased(self):
        strategy, link = "synthetic", "https://example.invalid/test"
        _, _, key = drain.continuations.identity(strategy, link)
        value = {"schema": 1, "article_key": key, "link": link, "strategy_version": strategy,
                 "state": "exhausted", "attempts": 3, "created_at": 100, "updated_at": 101,
                 "next_attempt_at": 102}
        self.write(self.journal / (key + ".json"), json.dumps(value).encode())
        with self.sample() as result:
            self.assertEqual(result["journal"]["exhausted"], 1)
            self.assertTrue(result["storage_drained"])
        self.assertTrue((self.journal / (key + ".json")).exists())

    def test_all_active_journal_states_block_with_frozen_result_retained(self):
        for state in ("pending", "running", "commit_pending"):
            link = "https://example.invalid/" + state
            _, _, key = drain.continuations.identity("synthetic", link)
            value = {"schema": 1, "article_key": key, "link": link, "strategy_version": "synthetic",
                     "state": state, "attempts": 1, "created_at": 100, "updated_at": 101, "next_attempt_at": 102,
                     "payload": {"title": "synthetic", "summary": "", "prompt": "synthetic", "feed_url": "synthetic"}}
            if state == "commit_pending":
                value["frozen_result"] = {"synthetic": True}
            self.write(self.journal / (key + ".json"), json.dumps(value).encode())
        with self.sample() as result:
            for state in ("pending", "running", "commit_pending"):
                self.assertIn("journal_" + state, result["blockers"])
            self.assertFalse(result["storage_drained"])

    def test_partial_unknown_and_symlink_artifacts_fail(self):
        for name in (".tmp-crash", "odd", "x.json"):
            with self.subTest(name=name):
                path = self.spool / name
                self.write(path, b"{}")
                with self.assertRaises(drain.InventoryError), self.sample():
                    pass
                path.unlink()  # Only this test's known synthetic artifact.
        (self.spool / "receipts" / "tasks" / ("a" * 64 + ".json")).symlink_to(self.db)
        with self.assertRaises(Exception), self.sample():
            pass

    def test_missing_or_busy_lock_is_not_zero(self):
        path = self.journal / ".lock"
        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError), self.sample():
                pass
        path.unlink()
        with self.assertRaises(FileNotFoundError), self.sample():
            pass
        self.assertFalse(path.exists())

    def test_directory_identity_and_database_replacement_fail(self):
        changed = copy.deepcopy(self.spec)
        changed["identities"]["spool"]["inode"] += 1
        with self.assertRaises(drain.InventoryError), drain.locked_inventory(changed):
            pass
        self.db.rename(self.root / "original.db")
        self.write(self.db, b"not a database")
        with self.assertRaises(drain.InventoryError), self.sample():
            pass

    def test_duplicate_json_is_not_valid_queue(self):
        self.write(self.spool / ("a" * 64 + ".json"), b'{"task":{},"task":{}}')
        with self.assertRaises(drain.InventoryError), self.sample():
            pass


if __name__ == "__main__":
    unittest.main()
