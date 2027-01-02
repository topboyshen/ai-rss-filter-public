"""Bounded raw storage recheck, not a release permit or a recovery command.

No HTTP receipt recovery, ReceiptStore construction, chmod, cleanup, model,
queue consumer or journal retry is used. The caller must first stop producers
and freeze application activity. ``locked_inventory`` keeps the *actual*
spool/journal locks until its caller leaves the context; a returned old sample
cannot authorize a later switch. Unknown files and incomplete writes fail shut.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import resource
import sqlite3
import stat
import sys
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
HEX = re.compile(r"[0-9a-f]{64}\Z")
MAX_FILES = 24000
# The original shared budget included up to 4096 continuation identities.
# Keep the extension bounded even if the store grows again.
BASE_JOURNAL_CAPACITY = 4096
BUDGETED_JOURNAL_CAPACITY = 8192
MAX_BYTES = 272 * 1024**2
MAX_SINGLE = 8 * 1024**2
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_ARCHIVE_RECORDS = 65536
MAX_ARCHIVE_DECOMPRESSED_BYTES = 512 * 1024**2
ARCHIVE_DIRECTORY = "receipt-archive"
ARCHIVE_MARKER = ".receipt-archive-v1"
ARCHIVE_MAGIC = b"webhook-receipt-archive-v1\n"
ARCHIVE_SCHEMA_VERSION = 1
ARCHIVE_SOURCE_FILES = (
    "scripts/independent_drain_inventory.py",
    "services/webhook_receipt_archive.py",
    "services/webhook_receipts.py",
    "services/sender_drain_contract.py",
    "services/receiver_drain_transfer.py",
)
META_KEYS = ("dashboard_realtime_input_revision", "dashboard_realtime_published_revision",
             "dashboard_realtime_published_at")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capacity = _load("independent_capacity", ROOT / "scripts/observe_handoff_capacity.py")
# The standalone verifier loads this file by path under python -I. Resolve
# the journal's URL validators from the same checkout, never from the cwd.
sys.path.insert(0, str(ROOT))
try:
    continuations = _load("independent_continuations", ROOT / "services/natural_score_continuations.py")
finally:
    sys.path.remove(str(ROOT))
receipt_format = capacity.receipt


class InventoryError(Exception):
    """No zero proof is available. Original storage must be retained."""


def require(value, reason):
    if not value:
        raise InventoryError(reason)


def _identity(info):
    return {"device": info.st_dev, "inode": info.st_ino, "uid": info.st_uid}


def _verify_lock(path, expected):
    info = Path(path).lstat()
    require(_identity(info) == expected and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 0, "inventory lock replaced")


def directory_identity(path):
    info = Path(path).lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid(), "unsafe inventory directory")
    return _identity(info)


def journal_file_limit(*, records, locks):
    """Count only the fixed work of additional records and identity locks."""
    def extra(count):
        return max(0, min(count, BUDGETED_JOURNAL_CAPACITY) - BASE_JOURNAL_CAPACITY)

    # Directory entry, open and first nonempty block per record. Each lock
    # is enumerated at discovery and rechecked while held. Additional blocks
    # and all other directories keep sharing the original work allowance.
    return MAX_FILES + 3 * extra(records) + 2 * extra(locks)


class Reader:
    def __init__(self, seconds):
        require(type(seconds) is int and 1 <= seconds <= 10, "invalid inventory deadline")
        self.deadline, self.files, self.bytes = time.monotonic() + seconds, 0, 0
        self.file_limit = MAX_FILES
        self.fingerprints = {}
        self._observed = {}

    @staticmethod
    def _signature(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def observe(self, path, info=None):
        # Keep the first observation across discovery and the locked scan.
        # Atime may change on a successful read and is intentionally excluded.
        if info is None:
            info = path.lstat()
        self._observed.setdefault(path, self._signature(info))

    def verify_unchanged(self):
        """Recheck metadata before exposing any result under the retained locks."""
        for path, original in self._observed.items():
            require(time.monotonic() <= self.deadline, "inventory deadline")
            kind = "directory" if stat.S_ISDIR(original[2]) else "file"
            try:
                current = path.lstat()
            except OSError as error:
                raise InventoryError(f"inventory {kind} changed") from error
            require(self._signature(current) == original, f"inventory {kind} changed")
        require(time.monotonic() <= self.deadline, "inventory deadline")

    def tick(self):
        require(time.monotonic() <= self.deadline, "inventory deadline")
        self.files += 1
        require(self.files <= self.file_limit, "inventory file budget")

    def entries(self, path):
        directory_identity(path)
        self.observe(path)
        with os.scandir(path) as items:
            result = []
            for entry in items:
                self.tick()
                result.append(Path(entry.path))
        return result

    def read(self, path, limit=MAX_SINGLE):
        self.tick()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(fd)
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                    and before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == 0o600
                    and before.st_size <= limit, "unsafe inventory file")
            raw = b""
            while len(raw) <= limit:
                part = os.read(fd, min(65536, limit + 1 - len(raw)))
                if not part:
                    break
                raw += part
                self.tick()
            after = os.fstat(fd)
            self.observe(Path(path), before)
            require(self._signature(before) == self._signature(after) == self._signature(Path(path).lstat())
                    and len(raw) == before.st_size, "inventory file changed")
        finally:
            os.close(fd)
        self.bytes += len(raw)
        require(self.bytes <= MAX_BYTES, "inventory byte budget")
        self.fingerprints[str(path)] = hashlib.sha256(raw).hexdigest()
        return raw

    def json(self, path, limit=MAX_SINGLE):
        def pairs(items):
            value = {}
            for key, item in items:
                require(key not in value, "duplicate inventory JSON key")
                value[key] = item
            return value
        return json.loads(self.read(path, limit), object_pairs_hook=pairs,
                          parse_constant=lambda _: require(False, "nonfinite inventory JSON"))

    def fingerprint_file(self, path, limit=MAX_ARCHIVE_BYTES):
        """Hash a bounded private file without loading the whole archive into memory."""
        path = Path(path)
        self.tick()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        digest = hashlib.sha256()
        total = 0
        try:
            before = os.fstat(fd)
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                    and before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == 0o600
                    and 0 < before.st_size <= limit, "unsafe inventory archive file")
            require(self.bytes + before.st_size <= MAX_BYTES, "inventory byte budget")
            self.observe(path, before)
            while True:
                require(time.monotonic() <= self.deadline, "inventory deadline")
                part = os.read(fd, 65536)
                if not part:
                    break
                total += len(part)
                require(total <= limit, "inventory file budget")
                digest.update(part)
            after = os.fstat(fd)
            require(self._signature(before) == self._signature(after)
                    == self._signature(path.lstat()) and total == before.st_size,
                    "inventory file changed")
        finally:
            os.close(fd)
        self.bytes += total
        self.fingerprints[str(path)] = digest.hexdigest()
        return digest.hexdigest()


def source_binding():
    """Return the fixed source inventory that defines archive and drain checks."""
    files = {}
    for relative in ARCHIVE_SOURCE_FILES:
        path = ROOT / relative
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                "unsafe drain inventory source file")
        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return {"files": files, "sha256": hashlib.sha256(encoded).hexdigest()}


@contextmanager
def existing_lock(path):
    """Never create a missing lock and never infer emptiness from lock absence."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 0,
                "unsafe inventory lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _verify_lock(path, _identity(info))
        yield fd
        _verify_lock(path, _identity(info))
    finally:
        os.close(fd)


def _archive_completed(record):
    completion = record.get("completion") if isinstance(record, dict) else None
    task = record.get("task") if isinstance(record, dict) else None
    require(record.get("status") == "completed" and isinstance(completion, dict)
            and isinstance(task, dict) and isinstance(task.get("entries"), list)
            and completion.get("task_digest") == record.get("task_digest")
            and completion.get("terminal_count") == 0
            and completion.get("entry_count") == completion.get("next_entry_index") == len(task["entries"]),
            "receipt archive completion invalid")
    finished = completion.get("finished_at")
    require(type(finished) in (int, float) and not isinstance(finished, bool)
            and math.isfinite(finished) and finished >= 0, "receipt archive completion time invalid")
    return finished


def _archive_index_columns(connection, index):
    rows = connection.execute(f'PRAGMA index_xinfo("{index}")').fetchall()
    return tuple(row[2] for row in rows if row[5] == 1)


def _validate_archive_indexes(connection):
    """Require the runtime archive's unique and lookup indexes exactly."""
    def indexes(table):
        return connection.execute(f'PRAGMA index_list("{table}")').fetchall()
    def has(table, columns, *, unique=False, partial=None):
        for row in indexes(table):
            name, is_unique, is_partial = row[1], row[2], row[4]
            if is_unique == unique and (partial is None or bool(is_partial) == partial) \
                    and _archive_index_columns(connection, name) == tuple(columns):
                return True
        return False
    require(has("objects", ("sha256",), unique=True)
            and has("objects", ("delivery_id",), unique=True)
            and has("objects", ("task_digest",))
            and has("tombstones", ("delivery_id",), unique=True)
            and has("tombstones", ("task_digest",), unique=True, partial=True),
            "receipt archive required unique index missing")
    partial_sql = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='tombstones' "
        "AND lower(replace(replace(sql, char(10), ' '), char(9), ' ')) LIKE '%where delivery_id=primary_delivery_id%'"
    ).fetchone()
    require(partial_sql is not None, "receipt archive primary task unique index missing")


def _archive_object_records(connection, reader):
    """Stream bounded decompression and validate every archived record and alias."""
    total_bytes, records, primaries = 0, 0, {}
    query = """
        SELECT o.sha256,o.payload,o.delivery_id,o.task_digest,
               t.task_digest,t.primary_delivery_id,t.completed_at,t.archive_ref
        FROM objects o JOIN tombstones t
          ON t.delivery_id=o.delivery_id AND t.task_digest=o.task_digest AND t.archive_ref=o.sha256
        ORDER BY CASE WHEN t.delivery_id=t.primary_delivery_id THEN 0 ELSE 1 END, t.delivery_id
    """
    for sha256, payload, delivery, task, t_task, primary, completed_at, archive_ref in connection.execute(query):
        require(time.monotonic() <= reader.deadline and records < MAX_ARCHIVE_RECORDS,
                "receipt archive validation deadline or record budget")
        require(isinstance(payload, bytes) and 0 < len(payload) <= receipt_format.MAX_RECORD_BYTES + 65536,
                "receipt archive payload invalid")
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(payload, receipt_format.MAX_RECORD_BYTES + 1)
        except zlib.error as exc:
            raise InventoryError("receipt archive decompression failed") from exc
        total_bytes += len(raw)
        require(decoder.eof and not decoder.unused_data
                and len(raw) <= receipt_format.MAX_RECORD_BYTES
                and total_bytes <= MAX_ARCHIVE_DECOMPRESSED_BYTES
                and hashlib.sha256(raw).hexdigest() == sha256,
                "receipt archive payload hash mismatch or decompression budget")
        try:
            record = receipt_format._validate(receipt_format._decode(raw), delivery)
        except Exception as exc:
            raise InventoryError("receipt archive record invalid") from exc
        require(isinstance(record, dict) and record.get("task_digest") == task == t_task
                and record.get("primary_delivery_id") == primary
                and archive_ref == hashlib.sha256(raw).hexdigest()
                and receipt_format._encode_record(record) == raw,
                "receipt archive record identity mismatch")
        if delivery == primary:
            require(delivery not in primaries, "receipt archive duplicate primary identity")
            task_hash = hashlib.sha256(json.dumps(record.get("task"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            primaries[delivery] = (
                record.get("task_digest"), _archive_completed(record), task_hash,
                record.get("accepted_strategy"), record.get("accepted_revision"),
            )
            require(completed_at == primaries[delivery][1], "receipt archive completion conflict")
        else:
            original = primaries.get(primary)
            require(original is not None and record.get("status") == "accepted"
                    and "completion" not in record and original[0] == task
                    and completed_at == original[1]
                    and hashlib.sha256(json.dumps(record.get("task"), sort_keys=True, separators=(",", ":")).encode()).hexdigest() == original[2]
                    and record.get("accepted_strategy") == original[3]
                    and record.get("accepted_revision") == original[4],
                    "receipt archive alias conflict")
        records += 1
    require(records == connection.execute("SELECT count(*) FROM tombstones").fetchone()[0],
            "receipt archive object/tombstone identity mismatch")
    return records, primaries


def _archive_header(database):
    """Reject WAL-mode or malformed SQLite headers before any SQLite open/write side effect."""
    try:
        fd = os.open(database, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise InventoryError("receipt archive header unavailable") from exc
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == 0o600
                and 0 < before.st_size <= MAX_ARCHIVE_BYTES, "unsafe receipt archive database")
        data = os.read(fd, 100)
        after = os.fstat(fd)
        require(len(data) == 100 and before.st_size >= 100
                and (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
                "receipt archive header changed")
    finally:
        os.close(fd)
    require(data[:16] == b"SQLite format 3\x00" and data[18:20] == b"\x01\x01",
            "receipt archive WAL or invalid SQLite header")


def _archive_database_summary(database, reader):
    """Validate archive schema, readable records, dedup identities and cleanup watermark."""
    connection = None
    try:
        connection = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        deadline = min(reader.deadline, time.monotonic() + 4)
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        require(version == ARCHIVE_SCHEMA_VERSION, "unsupported receipt archive schema")
        require(connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                "receipt archive integrity check failed")
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        require(journal_mode == "delete", "unsupported receipt archive journal mode")
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        require(tables == {"objects", "tombstones", "cleanup"}, "unexpected receipt archive tables")
        columns = {
            table: {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for table in ("objects", "tombstones", "cleanup")
        }
        require(columns["objects"] == {"sha256", "payload", "delivery_id", "task_digest"}
                and columns["tombstones"] == {"delivery_id", "task_digest", "primary_delivery_id",
                                              "completed_at", "archive_ref"}
                and columns["cleanup"] == {"singleton", "manifest", "sha256"},
                "receipt archive table schema differs")
        objects = connection.execute("SELECT count(*) FROM objects").fetchone()[0]
        tombstones = connection.execute("SELECT count(*) FROM tombstones").fetchone()[0]
        aliases = connection.execute(
            "SELECT count(*) FROM tombstones WHERE delivery_id <> primary_delivery_id"
        ).fetchone()[0]
        cleanup = connection.execute("SELECT count(*) FROM cleanup").fetchone()[0]
        require(type(objects) is int and type(tombstones) is int and type(aliases) is int
                and 0 <= cleanup <= 1 and objects == tombstones,
                "receipt archive object/tombstone counts invalid")
        object_hex_bad = connection.execute("""
            SELECT count(*) FROM objects WHERE
                length(sha256) <> 64 OR sha256 GLOB '*[^0-9a-f]*' OR
                length(delivery_id) <> 64 OR delivery_id GLOB '*[^0-9a-f]*' OR
                length(task_digest) <> 64 OR task_digest GLOB '*[^0-9a-f]*'
        """).fetchone()[0]
        tombstone_hex_bad = connection.execute("""
            SELECT count(*) FROM tombstones WHERE
                length(delivery_id) <> 64 OR delivery_id GLOB '*[^0-9a-f]*' OR
                length(primary_delivery_id) <> 64 OR primary_delivery_id GLOB '*[^0-9a-f]*' OR
                length(task_digest) <> 64 OR task_digest GLOB '*[^0-9a-f]*' OR
                length(archive_ref) <> 64 OR archive_ref GLOB '*[^0-9a-f]*' OR
                typeof(completed_at) NOT IN ('real', 'integer') OR completed_at < 0
        """).fetchone()[0]
        require(object_hex_bad == 0 and tombstone_hex_bad == 0, "receipt archive identity invalid")
        bad_reference = connection.execute("""
            SELECT count(*) FROM tombstones t
            LEFT JOIN objects o ON o.sha256=t.archive_ref
                AND o.delivery_id=t.delivery_id AND o.task_digest=t.task_digest
            WHERE o.sha256 IS NULL
        """).fetchone()[0]
        orphaned = connection.execute("""
            SELECT count(*) FROM objects o
            LEFT JOIN tombstones t ON t.archive_ref=o.sha256
                AND t.delivery_id=o.delivery_id AND t.task_digest=o.task_digest
            WHERE t.delivery_id IS NULL
        """).fetchone()[0]
        require(bad_reference == 0 and orphaned == 0, "receipt archive object/tombstone mismatch")
        primary_bad = connection.execute("""
            SELECT count(*) FROM (
                SELECT task_digest FROM tombstones GROUP BY task_digest
                HAVING SUM(CASE WHEN delivery_id=primary_delivery_id THEN 1 ELSE 0 END) <> 1
            )
        """).fetchone()[0]
        alias_bad = connection.execute("""
            SELECT count(*) FROM tombstones t
            WHERE t.delivery_id <> t.primary_delivery_id AND NOT EXISTS (
                SELECT 1 FROM tombstones p WHERE p.delivery_id=t.primary_delivery_id
                    AND p.task_digest=t.task_digest
                    AND p.delivery_id=p.primary_delivery_id
            )
        """).fetchone()[0]
        require(primary_bad == 0 and alias_bad == 0, "receipt archive duplicate identity")
        _validate_archive_indexes(connection)
        records, primary_meta = _archive_object_records(connection, reader)
        if cleanup:
            manifest, digest = connection.execute(
                "SELECT manifest, sha256 FROM cleanup WHERE singleton=1").fetchone()
            require(isinstance(manifest, bytes) and isinstance(digest, str)
                    and len(manifest) <= 262144
                    and hashlib.sha256(manifest).hexdigest() == digest,
                    "receipt archive cleanup watermark invalid")
        summary = {"schema_version": version, "journal_mode": journal_mode, "objects": objects,
                   "tombstones": tombstones, "aliases": aliases, "cleanup_pending": cleanup}
        identities = {"delivery_ids": {row[0] for row in connection.execute("SELECT delivery_id FROM tombstones")},
                      "task_digests": {row[0] for row in connection.execute("SELECT DISTINCT task_digest FROM tombstones")},
                      "primary_ids": set(primary_meta),
                      "object_count": records}
        return summary, identities
    except sqlite3.Error as error:
        raise InventoryError("receipt archive unavailable or corrupt") from error
    finally:
        if connection is not None:
            connection.close()


def _archive_watermark(watermark):
    """Normalize an optional independently trusted archive high-water mark."""
    if watermark is None:
        return None
    require(isinstance(watermark, dict) and watermark, "invalid archive watermark")
    allowed = {"present", "expected_present", "objects", "tombstones", "archive_bytes",
               "database_sha256", "sha256", "marker_sha256", "database_identity",
               "required_delivery_ids", "required_task_digests", "delivery_ids", "task_digests"}
    require(set(watermark) <= allowed, "invalid archive watermark fields")
    numeric = {}
    for key in ("objects", "tombstones", "archive_bytes"):
        if key in watermark:
            require(type(watermark[key]) is int and watermark[key] >= 0, "invalid archive watermark count")
            numeric[key] = watermark[key]
    required = {}
    for source in ("required_delivery_ids", "delivery_ids", "required_task_digests", "task_digests"):
        if source in watermark:
            values = watermark[source]
            require(isinstance(values, (list, tuple, set)) and len(values) <= MAX_ARCHIVE_RECORDS
                    and all(isinstance(item, str) and HEX.fullmatch(item) for item in values)
                    and len(set(values)) == len(values), "invalid archive watermark required identities")
            target = "delivery_ids" if "delivery" in source else "task_digests"
            required.setdefault(target, set()).update(values)
    present = watermark.get("present", watermark.get("expected_present"))
    if present is not None:
        require(isinstance(present, bool), "invalid archive watermark presence")
    return {"present": present, "numeric": numeric,
            "digests": {key: watermark[key] for key in ("database_sha256", "sha256", "marker_sha256")
                        if key in watermark},
            "identity": watermark.get("database_identity"),
            "required_delivery_ids": required.get("delivery_ids", set()),
            "required_task_digests": required.get("task_digests", set())}


def _check_archive_watermark(watermark, summary, *, database_identity=None, database_sha256=None,
                             identities=None):
    wm = _archive_watermark(watermark)
    if wm is None:
        return
    present = bool(summary.get("present"))
    if wm["present"] is True and not present:
        raise InventoryError("receipt archive missing despite trusted watermark")
    if wm["present"] is False and present:
        raise InventoryError("receipt archive unexpectedly present")
    if not present:
        if (any(wm["numeric"].values()) or wm["digests"] or wm["identity"] is not None
                or wm["required_delivery_ids"] or wm["required_task_digests"]):
            raise InventoryError("receipt archive missing despite trusted watermark")
        return
    if identities is not None:
        require(wm["required_delivery_ids"] <= identities.get("delivery_ids", set())
                and wm["required_task_digests"] <= identities.get("task_digests", set()),
                "receipt archive lost records present in trusted watermark")
    for key, floor in wm["numeric"].items():
        actual = summary.get(key)
        if actual is None and key == "archive_bytes":
            actual = summary.get("database_bytes")
        require(isinstance(actual, int) and actual >= floor,
                "receipt archive watermark regressed or old snapshot")
    equal_counts = all(summary.get(key) == value for key, value in wm["numeric"].items()
                       if key in ("objects", "tombstones"))
    for key, expected in wm["digests"].items():
        if key == "marker_sha256":
            require(summary.get("marker_sha256") == expected, "receipt archive marker differs from watermark")
        elif key in ("database_sha256", "sha256"):
            # A grown archive may legitimately have a new digest; an equal-count
            # replacement, or a digest-only watermark, must match exactly.
            if not wm["numeric"] or equal_counts:
                require(database_sha256 == expected, "receipt archive same-count replacement detected")
    if wm["identity"] is not None and database_identity is not None and equal_counts:
        require(database_identity == wm["identity"], "receipt archive identity replaced")


def _archive(reader, spool, *, watermark=None):
    """Independently validate the optional archived-receipt store under the spool lock."""
    root = spool / ARCHIVE_DIRECTORY
    marker = spool / ARCHIVE_MARKER
    root_present = os.path.lexists(root)
    marker_present = os.path.lexists(marker)
    if not root_present and not marker_present:
        absent = {"present": False, "tombstones": 0, "objects": 0, "aliases": 0,
                  "cleanup_pending": 0, "schema_version": None, "marker": False}
        _check_archive_watermark(watermark, absent)
        reader.archive_ids = {"delivery_ids": set(), "task_digests": set(), "primary_ids": set()}
        reader.archive = absent
        return absent
    require(root_present and marker_present, "incomplete receipt archive storage")
    directory_identity(root)
    require(not marker.is_symlink() and reader.read(marker, 64) == ARCHIVE_MAGIC,
            "invalid receipt archive marker")
    entries = reader.entries(root)
    require(len(entries) == 1 and entries[0].name == "receipts.sqlite3",
            "unknown receipt archive artifact")
    database = entries[0]
    before = database.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
            and before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == 0o600
            and 0 < before.st_size <= MAX_ARCHIVE_BYTES, "unsafe receipt archive database")
    for suffix in ("-journal", "-wal", "-shm"):
        require(not os.path.lexists(str(database) + suffix), "unexpected receipt archive sidecar")
    _archive_header(database)
    database_sha256 = reader.fingerprint_file(database)
    summary, identities = _archive_database_summary(database, reader)
    require(not any(os.path.lexists(str(database) + suffix)
                    for suffix in ("-journal", "-wal", "-shm")),
            "receipt archive sidecar appeared during inventory")
    require(Reader._signature(database.lstat())[:7] == Reader._signature(before)[:7],
            "inventory file changed")
    result = {**summary, "present": True, "marker": True,
              "marker_sha256": hashlib.sha256(ARCHIVE_MAGIC).hexdigest(),
              "database_sha256": database_sha256, "database_bytes": before.st_size,
              "archive_bytes": before.st_size,
              "database_identity": {"device": before.st_dev, "inode": before.st_ino, "uid": before.st_uid}}
    _check_archive_watermark(watermark, result, database_identity=result["database_identity"],
                             database_sha256=database_sha256, identities=identities)
    reader.archive_ids = identities
    return result


def _queue(reader, spool, *, watermark=None):
    counts = {"queue_pending": 0, "queue_inflight": 0, "terminal_pending": 0,
              "archive_pending": 0, "retained_dead_letters": 0}
    reader.queue_digests = set()
    for path in reader.entries(spool):
        if path.name in {"inflight", "dead-letter", "receipts"}:
            directory_identity(path)
        elif path.name in {ARCHIVE_DIRECTORY, ARCHIVE_MARKER}:
            continue
        elif path.name == ".lock":
            require(reader.read(path) == b"", "nonempty spool lock")
        elif path.name == ".completed-digests":
            # Legacy completion records do not prove a raw delivery receipt.
            raw = reader.json(path)
            require(isinstance(raw, (dict, list)), "invalid legacy completion evidence")
        elif path.suffix == ".json" and HEX.fullmatch(path.stem):
            value = _envelope(reader, path)
            reader.queue_digests.add(path.stem)
            counts["queue_pending"] += 1
            counts["archive_pending"] += int("archive_pending" in value)
        else:
            raise InventoryError("unknown or incomplete spool artifact")
    archive = _archive(reader, spool, watermark=watermark)
    reader.archive = archive
    counts["archive_cleanup_pending"] = archive["cleanup_pending"]
    for path in reader.entries(spool / "inflight"):
        require(path.suffix == ".json" and HEX.fullmatch(path.stem), "unknown inflight artifact")
        value = _envelope(reader, path)
        reader.queue_digests.add(path.stem)
        counts["queue_inflight"] += 1
        counts["archive_pending"] += int("archive_pending" in value)
    for path in reader.entries(spool / "dead-letter"):
        require(re.fullmatch(r"[0-9a-f]{64}\.[0-9]+\.(terminal-pending|terminal)\.json", path.name)
                or re.fullmatch(r"[0-9a-f]{64}\.[0-9]+\.json", path.name), "unknown dead-letter artifact")
        value = _envelope(reader, path, digest=path.name.split(".")[0])
        reader.queue_digests.add(path.name.split(".")[0])
        pending = path.name.endswith(".terminal-pending.json")
        counts["terminal_pending"] += int(pending)
        counts["retained_dead_letters"] += int(not pending)
        counts["archive_pending"] += int(pending and "archive_pending" in value)
    return counts


def _envelope(reader, path, digest=None):
    value = reader.json(path)
    task = value.get("task") if isinstance(value, dict) else None
    require(isinstance(task, dict) and value.get("version") == 1, "invalid queue envelope")
    raw = json.dumps(task, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    actual = hashlib.sha256(raw).hexdigest()
    require(value.get("digest") == actual == (digest or path.stem), "queue task identity mismatch")
    require(type(value.get("attempts")) is int and 0 <= value["attempts"] <= 1000,
            "invalid queue budget")
    return value


def lock_descriptor_budget(count, *, roots_held):
    """Report headroom for this process without reserving or raising any limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    additional = count + (0 if roots_held else 2) + 3
    budget = {"additional_slots": additional, "soft": None,
              "hard": None if hard == resource.RLIM_INFINITY else hard,
              "used_below_soft": None, "shortfall": 0}
    if soft == resource.RLIM_INFINITY:
        return budget
    # Count only descriptor slots below the current soft limit. The directory
    # listing itself uses a transient fd. Allow room for SQLite, WAL and SHM.
    try:
        entries = os.listdir("/proc/self/fd")
    except FileNotFoundError:
        entries = os.listdir("/dev/fd")
    used = sum(int(name) < soft for name in entries if name.isdecimal())
    return {**budget, "used_below_soft": used, "soft": soft,
            "shortfall": max(0, used + additional - soft)}


def lock_descriptors_available(count, *, roots_held):
    return lock_descriptor_budget(count, roots_held=roots_held)["shortfall"] == 0


def _identity_paths(reader, directory):
    locks = reader.entries(directory)
    require(len(locks) <= continuations.MAX_RECORDS, "journal hard capacity")
    for lock in locks:
        require(lock.suffix == ".lock" and HEX.fullmatch(lock.stem), "unknown journal identity lock")
    return locks


def discover_journal_locks(reader, journal):
    """Discover only lock names under the journal root lock. Read records after locking."""
    directory = journal / ".locks"
    try:
        directory.lstat()
    except FileNotFoundError:
        return []
    return _identity_paths(reader, directory)


def retain_journal_locks(reader, journal, retain):
    locks = discover_journal_locks(reader, journal)
    require(lock_descriptors_available(len(locks), roots_held=True),
            "insufficient descriptors for journal locks (RLIMIT_NOFILE)")
    for path in sorted(locks):
        require(time.monotonic() <= reader.deadline, "inventory deadline")
        retain(path)
    return locks


def _journal(reader, path):
    states = {key: 0 for key in continuations.ACTIVE_STATES | continuations.TERMINAL_STATES}
    records = []
    lock_dir = None
    for item in reader.entries(path):
        if item.name == ".lock":
            require(reader.read(item) == b"", "nonempty journal lock")
        elif item.name == ".locks":
            lock_dir = item
        else:
            require(item.suffix == ".json" and HEX.fullmatch(item.stem), "unknown journal artifact")
            records.append(item)
    require(len(records) <= continuations.MAX_RECORDS, "journal hard capacity")
    # At capacity the second lock enumeration can cross the base limit.
    # Account for known record names first. Never reset the reader's counters.
    reader.file_limit = journal_file_limit(records=len(records), locks=0)
    locks = _identity_paths(reader, lock_dir) if lock_dir else []
    reader.file_limit = journal_file_limit(records=len(records), locks=len(locks))
    for item in records:
        value = continuations._validate(reader.json(item, continuations.MAX_RECORD_BYTES), key=item.stem)
        states[value["state"]] += 1
    return states, locks


def _staging(reader, path):
    """Read-only staging inventory; old releases ignore this sibling, so it must drain."""
    counts = {"staged": 0, "expired": 0, "contract_changed": 0, "invalid": 0,
              "quarantined": 0, "unreadable": 0, "manual_review": 0}
    if not os.path.lexists(path):
        return counts
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid(), "unsafe staging directory")
    for item in reader.entries(path):
        if item.name == ".lock":
            require(reader.read(item) == b"", "nonempty staging lock")
            continue
        if item.name == ".quarantine":
            qinfo = item.lstat()
            require(stat.S_ISDIR(qinfo.st_mode) and stat.S_IMODE(qinfo.st_mode) == 0o700
                    and qinfo.st_uid == os.getuid(), "unsafe staging quarantine")
            for quarantined in reader.entries(item):
                require(quarantined.suffix == ".json" and HEX.fullmatch(quarantined.stem),
                        "unknown staging quarantine artifact")
                reader.read(quarantined)
                counts["quarantined"] += 1
            continue
        require(item.suffix == ".json" and HEX.fullmatch(item.stem), "unknown staging artifact")
        value = reader.json(item, 256 * 1024)
        state = value.get("state") if isinstance(value, dict) else None
        require(state in {"staged", "expired", "contract_changed", "invalid", "manual_review"},
                "invalid staging state")
        counts[state] += 1
    return counts


def _frozen_storage(path, expected):
    info = Path(path).lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and info.st_nlink == 1 and _identity(info) == expected, "database identity mismatch")
    files = {"main": Reader._signature(info)}
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            sidecar = Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        require(suffix != "-journal", "rollback journal present during frozen inventory")
        require(stat.S_ISREG(sidecar.st_mode) and sidecar.st_nlink == 1 and sidecar.st_uid == info.st_uid,
                "unsafe SQLite sidecar")
        # Opening SQLite can refresh the WAL ctime (ownership) and
        # shared-memory read marks. Still bind WAL length and mtime.
        files[suffix] = Reader._signature(sidecar)[:6 if suffix == "-shm" else 7]
    require(("-wal" in files) == ("-shm" in files), "incomplete SQLite sidecars")
    return files


def _publication(reader, path, expected):
    before = _frozen_storage(path, expected)
    # Only under the caller's freeze, with all committed bytes in the main
    # file. A normal read-only WAL connection could create the absent pair.
    options = "?mode=ro" if "-wal" in before else "?mode=ro&immutable=1"
    connection = sqlite3.connect(Path(path).resolve().as_uri() + options, timeout=0, uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        sql_deadline = min(reader.deadline, time.monotonic() + 3)
        connection.set_progress_handler(lambda: int(time.monotonic() > sql_deadline), 1000)
        connection.execute("BEGIN")
        rows = connection.execute("SELECT k,v FROM app_meta WHERE k IN (?,?,?)", META_KEYS).fetchmany(4)
        require(len(rows) == 3 and {r[0] for r in rows} == set(META_KEYS), "publication metadata missing")
        values = {}
        for key, value in rows:
            require(isinstance(value, str) and value.isascii() and value.isdecimal(), "invalid publication counter")
            values[key] = int(value)
    finally:
        connection.close()
    require(_frozen_storage(path, expected) == before, "database changed during publication inventory")
    return {"input": values[META_KEYS[0]], "published": values[META_KEYS[1]],
            "published_at": values[META_KEYS[2]], "read_only": True}


def sender_blockers(sender):
    """Shared-capacity evidence is necessary; retained held is not drained."""
    if sender is None:
        return ["postgres_not_observed"]
    capacity.validate_sender_sample(sender)
    blockers = []
    if sender["states"]["pending"] or sender["states"]["inflight"]:
        blockers.append("sender_unfinished")
    if sender["states"]["held"]:
        blockers.append("sender_held_retained")
    if sender["legacy"]["rows"]:
        blockers.append("sender_legacy_held")
    return blockers


@contextmanager
def locked_inventory(spec, *, postgres=None, seconds=5, archive_watermark=None):
    """Acquire real storage locks, independently read, and retain locks in yield.

    ``postgres`` must be an actual bound DB sampler in the combined driver;
    absent PG proof blocks switching rather than substituting synthetic zeros.
    This API alone can NEVER authorize switching or opening admission.
    """
    reader = Reader(seconds)
    require(isinstance(spec, dict) and set(spec) == {"spool", "journal", "database", "identities"},
            "invalid inventory specification")
    if archive_watermark is not None:
        _archive_watermark(archive_watermark)
    spool, journal, database = (Path(spec[k]) for k in ("spool", "journal", "database"))
    identities = spec["identities"]
    require(set(identities) == {"spool", "journal", "database"}, "missing inventory identities")
    require(directory_identity(spool) == identities["spool"]
            and directory_identity(journal) == identities["journal"], "storage identity changed")
    with ExitStack() as stack:
        lock_identities = {}
        def retain(path):
            fd = stack.enter_context(existing_lock(path))
            lock_identities[str(path)] = _identity(os.fstat(fd))
        retain(spool / ".lock")
        retain(journal / ".lock")
        # Use a single budget for discovery, retention and the full locked read.
        locks = retain_journal_locks(reader, journal, retain)
        states, again = _journal(reader, journal)
        require(sorted(again) == sorted(locks), "journal lock inventory changed")
        staging_path = journal.parent / "overflow_staging"
        if os.path.lexists(staging_path):
            directory_identity(staging_path)
            retain(staging_path / ".lock")
        staging = _staging(reader, staging_path)
        counts = _queue(reader, spool, watermark=archive_watermark)
        receiver = capacity._receiver_locked(spool, identities["spool"], reader.deadline, [0], [0], audit=reader)
        archive_ids = getattr(reader, "archive_ids", None)
        if archive_ids:
            hot_deliveries = getattr(reader, "receiver_delivery_ids", set()) or set()
            hot_tasks = getattr(reader, "receiver_task_digests", set()) or set()
            queue_digests = getattr(reader, "queue_digests", set()) or set()
            conflict = ((archive_ids["delivery_ids"] & hot_deliveries)
                        | (archive_ids["task_digests"] & (hot_tasks | queue_digests)))
            require(not conflict, "receipt archive conflicts with hot or queued storage")
        sender = postgres() if postgres is not None else None
        publication = _publication(reader, database, identities["database"])
        blockers = [key for key, count in counts.items() if count and key != "retained_dead_letters"]
        blockers += ["journal_" + key for key in continuations.ACTIVE_STATES if states[key]]
        if staging["staged"]:
            blockers.append("staging_staged")
        if staging["manual_review"] or staging["quarantined"] or staging["invalid"]:
            blockers.append("staging_review_required")
        accepted_primaries = getattr(reader, "receiver_accepted_primary_ids", None)
        unfinished_receipts = (len(accepted_primaries) if accepted_primaries is not None
                               else receiver["states"]["accepted"])
        if unfinished_receipts:
            blockers.append("uncompleted_receipts")
        if publication["input"] != publication["published"]:
            blockers.append("publication_not_caught_up")
        blockers += sender_blockers(sender)
        # A replacement at the same name could otherwise be detected only
        # after a caller had acted on the inventory.
        for path, identity in lock_identities.items():
            _verify_lock(path, identity)
        reader.tick()
        source_binding_value = source_binding()
        archive = dict(getattr(reader, "archive", {}))
        if archive:
            archive["source_binding"] = source_binding_value
        result = {"schema": 1, "counts": counts, "journal": states, "staging": staging,
                  "receiver": receiver,
                  "archive": archive, "source_binding": source_binding_value,
                  "publication": publication, "sender": sender, "blockers": sorted(blockers),
                  "storage_drained": not blockers, "locks_held": True, "switch_authorized": False,
                  "lock_identities": lock_identities,
                  "files_inspected": reader.files, "bytes_read": reader.bytes,
                  "evidence_sha256": hashlib.sha256(json.dumps(reader.fingerprints, sort_keys=True).encode()).hexdigest()}
        reader.verify_unchanged()
        yield result
        require(directory_identity(spool) == identities["spool"]
                and directory_identity(journal) == identities["journal"], "storage identity changed")
