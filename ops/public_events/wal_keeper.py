"""Keep an idle read-only SQLite handle while the WAL side files are usable."""
import sqlite3
import threading


class WalKeeper:
    """One post-fork thread owns its connection. Requests never borrow it."""

    def __init__(self, path, authorize, *, release_bytes=64 * 1024 * 1024):
        self.db = path
        self.wal = path.with_name(path.name + "-wal")
        self.shm = path.with_name(path.name + "-shm")
        self.authorize = authorize
        self.release_bytes = release_bytes
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sqlite-wal-keeper", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join(timeout=2)

    def _identity(self):
        # Allow writers to retire a large WAL naturally, e.g. after VACUUM.
        # Never create, remove, truncate or checkpoint any database file here.
        try:
            wal = self.wal.stat()
            if wal.st_size >= self.release_bytes:
                return None
            return tuple((s.st_dev, s.st_ino) for s in (self.db.stat(), wal, self.shm.stat()))
        except OSError:
            return None

    def _hold(self, identity):
        conn = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=0.15,
                               isolation_level=None, cached_statements=0)
        try:
            conn.execute("PRAGMA query_only=ON")
            if (conn.execute("PRAGMA query_only").fetchall() != [(1,)]
                    or conn.execute("PRAGMA journal_mode").fetchall() != [("wal",)]):
                return
            conn.set_authorizer(self.authorize)
            # Exhaust the statement. No BEGIN, open cursor, read snapshot or
            # periodic database work can hold back a WAL checkpoint.
            conn.execute("SELECT observed_at FROM event_evidence LIMIT 1").fetchall()
            if conn.in_transaction or conn.total_changes or self._identity() != identity:
                return
            print("wal keeper attached", flush=True)
            while not self.stopping.wait(0.5):
                if self._identity() != identity:
                    print("wal keeper releasing after file change or size limit", flush=True)
                    break
        finally:
            conn.close()

    def _run(self):
        while not self.stopping.is_set():
            identity = self._identity()
            if identity is not None:
                try:
                    self._hold(identity)
                except (sqlite3.Error, OSError):
                    # A last-close race is normal. Wait for the next writer.
                    pass
            self.stopping.wait(0.2)
