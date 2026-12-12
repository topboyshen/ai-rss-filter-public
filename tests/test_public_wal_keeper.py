"""Exercise the public WAL keeper with an independent SQLite writer."""
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from ops.public_events.wal_keeper import WalKeeper


# A separate process is important here. Closing another descriptor for the
# same inode in the keeper's process could affect POSIX locking.
_WRITER = """
import sqlite3, sys
db, action = sys.argv[1:]
conn = sqlite3.connect(db, timeout=1, isolation_level=None)
try:
    assert conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.execute('CREATE TABLE IF NOT EXISTS event_evidence(observed_at INTEGER, payload BLOB)')
    if action == 'attach':
        conn.execute('INSERT INTO event_evidence VALUES (1, NULL)')
        sys.stdin.read()  # Parent waits for the read-only connection to attach.
    elif action == 'checkpoint':
        conn.execute('INSERT INTO event_evidence VALUES (2, NULL)')
        assert conn.execute('SELECT sum(observed_at) FROM event_evidence').fetchone() == (3,)
        assert conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
    elif action == 'grow':
        conn.execute('INSERT INTO event_evidence VALUES (3, zeroblob(524288))')
    else:
        assert action == 'open'
finally:
    conn.close()
"""


class PublicWalKeeperTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name).resolve() / 'cache.db'
        self.attached = threading.Event()

        def authorize(action, table, column, _db, _trigger):
            if action == sqlite3.SQLITE_READ and (table, column) == ('event_evidence', 'observed_at'):
                self.attached.set()
            if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        self.keeper = WalKeeper(self.db, authorize, release_bytes=128 * 1024)
        self.wal, self.shm = (Path(str(self.db) + suffix) for suffix in ('-wal', '-shm'))

    def start_keeper(self):
        self.keeper.start()
        self.addCleanup(self.keeper.stop)

    def writer(self, action):
        self.attached.clear()
        with subprocess.Popen([sys.executable, '-I', '-B', '-c', _WRITER, str(self.db), action],
                              stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                seen = action != 'attach' or self.attached.wait(5)
                _, error = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        self.assertEqual(proc.returncode, 0, error)
        self.assertTrue(seen, 'keeper did not read the evidence table')

    def assert_retired(self):
        self.assertFalse(self.wal.exists())
        self.assertFalse(self.shm.exists())

    def test_no_creation_then_attach_checkpoint_and_stop(self):
        self.writer('open')
        self.assertTrue(self.db.exists())
        self.assert_retired()
        self.start_keeper()
        self.assertFalse(self.attached.wait(0.45))
        self.assert_retired()
        self.writer('attach')
        self.assertTrue(self.wal.is_file() and self.shm.is_file())
        self.writer('checkpoint')
        self.assertEqual(self.wal.stat().st_size, 0)
        self.assertTrue(self.shm.is_file())
        self.keeper.stop()
        self.assertFalse(self.keeper.thread.is_alive())
        self.writer('open')
        self.assert_retired()

    def test_large_wal_released_then_reattached(self):
        self.start_keeper()
        self.assertFalse(self.attached.wait(0.45))
        self.assertFalse(self.db.exists())
        self.assert_retired()
        self.writer('attach')
        self.assertTrue(self.wal.is_file())
        self.writer('grow')
        # Only a writer may clean up after the idle reader lets go.
        deadline = time.monotonic() + 5
        while self.wal.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
            self.writer('open')
        self.assert_retired()
        self.writer('attach')
        self.assertTrue(self.wal.is_file() and self.shm.is_file())


if __name__ == '__main__':
    unittest.main()
