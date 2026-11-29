"""Run in a staged API/worker container to check the restricted runtime contract."""

import fcntl
import os
from pathlib import Path
import sqlite3
import stat
import tempfile


def _check_existing_spool(spool):
    # Webhook startup chmods the root. ReceiptStore checks 0700 directories
    # and 0600 single-link files against the process UID before using them.
    directories = ("", "inflight", "dead-letter", "receipts", "receipts/tasks", "receipts/alias-intents")
    for name in directories:
        directory = spool / name
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        receipt = name.startswith("receipts")
        if (not stat.S_ISDIR(info.st_mode) or not os.access(directory, os.R_OK | os.W_OK | os.X_OK)
                or (not name or receipt) and info.st_uid != os.geteuid()
                or receipt and stat.S_IMODE(info.st_mode) != 0o700):
            raise RuntimeError(f"legacy runtime path has incompatible permissions: {directory.name}")
        for path in directory.iterdir():
            lock = not name and path.name == ".lock"
            if not (lock or (not name and path.name == ".completed-digests") or path.suffix == ".json"
                    or receipt and path.name.endswith(".json.pending")):
                continue
            info = os.lstat(path)
            access = os.R_OK | os.W_OK if lock else os.R_OK
            if (not stat.S_ISREG(info.st_mode) or not os.access(path, access)
                    or receipt and (info.st_uid != os.geteuid() or info.st_nlink != 1
                                    or stat.S_IMODE(info.st_mode) != 0o600)):
                raise RuntimeError(f"legacy runtime path has incompatible permissions: {path.name}")


def check():
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if (os.geteuid(), os.getegid()) != (65532, 65532) or int(status["CapEff"], 16) or int(status["NoNewPrivs"]) != 1:
        raise RuntimeError("expected uid/gid 65532, zero effective capabilities and no-new-privileges")
    for directory in ("/", "/app/data/releases"):
        if not os.statvfs(directory).f_flag & os.ST_RDONLY:
            raise RuntimeError(f"expected read-only mount: {directory}")
    data = Path(os.environ.get("AI_FILTER_DB_PATH", "/app/data/cache.db")).parent
    for key in ("AI_FILTER_CONFIG_PATH", "AI_FILTER_INTEGRATION_TOKEN_FILE", "AI_FILTER_SESSION_SECRET_FILE",
                "AI_FILTER_QUANT_TOKEN_FILE"):
        path = os.environ.get(key)
        if path and not os.access(path, os.R_OK):
            raise RuntimeError(f"unreadable runtime file for {key}")
    # A newly writable root cannot fix legacy SQLite/WAL files or the existing
    # spool directories. Check their effective access without changing owners.
    database = Path(os.environ.get("AI_FILTER_DB_PATH", "/app/data/cache.db"))
    spool = Path(os.environ.get("WEBHOOK_SPOOL_DIR", data / "webhook_spool"))
    for path in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
        if path.exists() and not os.access(path, os.R_OK | os.W_OK | (os.X_OK if path.is_dir() else 0)):
            raise RuntimeError(f"legacy runtime path has incompatible permissions: {path.name}")
    _check_existing_spool(spool)
    with tempfile.TemporaryDirectory(prefix=".permission-probe-", dir=data) as probe:
        con = sqlite3.connect(Path(probe) / "probe.db")
        try:
            if con.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite WAL unavailable")
            con.execute("CREATE TABLE permission_probe(value)")
            con.execute("INSERT INTO permission_probe VALUES (1)")
            con.commit()
        finally:
            con.close()
        with open(Path(probe) / "spool.lock", "xb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with tempfile.TemporaryFile(dir="/tmp") as handle:
        handle.write(b"ok")
    print("OK restricted process, secret/config access, existing DB/spool access and isolated WAL/flock probe")


if __name__ == "__main__":
    check()
