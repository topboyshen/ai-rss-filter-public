from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from scripts import legacy_feed_guard as guard


OP = "ab" * 32
OTHER = "cd" * 32


def test_operation_is_not_a_sql_identifier_input():
    for bad in (None, 1, "", "A" * 64, "a" * 63, "a" * 64 + ";", OP + "\n"):
        with pytest.raises(guard.GuardError):
            guard.verify(None, bad, OP)
        with pytest.raises(guard.GuardError):
            guard.arm(None, OP, bad)


def native_pg15():
    # The CI fixture is an extracted PGDG package. Its maintainer scripts never run.
    candidates = [Path("/opt/ai-filter-test-pg15/usr/lib/postgresql/15/bin"), Path("/usr/lib/postgresql/15/bin")]
    if binary := shutil.which("initdb"):
        candidates.append(Path(binary).parent)
    for path in candidates:
        if (path / "initdb").is_file() and (path / "postgres").is_file():
            version = subprocess.check_output([path / "postgres", "--version"], text=True, timeout=3)
            if version.startswith("postgres (PostgreSQL) 15."):
                return path
    return None


@contextmanager
def temporary_postgres():
    # The test exclusively owns the newly initialized cluster and socket. Never
    # consume an externally supplied DSN or data directory.
    psycopg = pytest.importorskip("psycopg")
    fixture = os.environ.get("LEGACY_PG_TEST_ROOTFS")
    binaries = None if fixture else native_pg15()
    if not fixture and binaries is None:
        pytest.skip("requires local PostgreSQL 15 binaries or an isolated fixture rootfs")
    with tempfile.TemporaryDirectory(prefix="rss-pg-", dir="/tmp") as path:
        local = Path(path)
        env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": "/tmp"}
        credentials = {}
        if os.geteuid() == 0:
            os.chown(path, 65534, 65534)
        if fixture:
            root = Path(fixture).resolve(strict=True)
            # Keep the fixture's existing PG data out of the test. Mount only our
            # fresh temp directory into a private mount namespace, with networking off.
            command = ["unshare", "--mount", "--net", "--pid", "--fork", "--kill-child", "--mount-proc", "--",
                       "sh", "-eu", "-c", """
                mount --make-rprivate /
                mount --bind "$1" "$2/tmp"
                pg=/usr/lib/postgresql/15/bin
                chroot --userspec=65534:65534 --groups=65534 "$2" "$pg/initdb" \
                  -D /tmp/data -U postgres --no-locale -E UTF8 -A trust
                exec chroot --userspec=65534:65534 --groups=65534 "$2" "$pg/postgres" \
                  -D /tmp/data -k /tmp -c listen_addresses= -c autovacuum=off
                """, "rss-test", path, str(root)]
        else:
            if os.geteuid() == 0:
                credentials = {"user": 65534, "group": 65534, "extra_groups": []}
            subprocess.run([binaries / "initdb", "-D", str(local / "data"), "-U", "postgres", "--no-locale",
                            "-E", "UTF8", "-A", "trust"], check=True, stdout=subprocess.DEVNULL,
                           env=env, cwd=path, **credentials)
            command = [binaries / "postgres", "-D", str(local / "data"), "-k", path, "-c", "listen_addresses=", "-c", "autovacuum=off"]
        with (local / "server.log").open("w") as log:
            server = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True, cwd=path, **credentials)
            try:
                def connect(database):
                    return psycopg.connect(dbname=database, host=path, user="postgres", port=5432,
                                           application_name="synthetic-fixture", autocommit=True, connect_timeout=2)

                for _ in range(150):
                    if server.poll() is not None:
                        pytest.fail("temporary server failed: " + (local / "server.log").read_text()[-1200:])
                    try:
                        with connect("postgres") as conn:
                            assert conn.info.server_version // 10000 == 15
                        break
                    except psycopg.OperationalError:
                        time.sleep(.1)
                else:
                    pytest.fail("temporary PG did not start")
                yield connect
            finally:
                if server.poll() is None:
                    os.killpg(server.pid, signal.SIGTERM)
                    server.wait(timeout=10)


@pytest.fixture(scope="module", name="cluster")
def pg_cluster_fixture():
    with temporary_postgres() as connect:
        yield connect


@pytest.fixture
def database(cluster, request):
    db = "synthetic_" + request.function.__name__
    with cluster("postgres") as admin:
        from psycopg import sql

        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
        with cluster(db) as conn:
            conn.execute("CREATE TABLE schema_version(version text NOT NULL); INSERT INTO schema_version VALUES('131')")
            conn.execute("CREATE TABLE feeds(id bigint PRIMARY KEY, disabled boolean, feed_url text, "
                         "parsing_error_count int, next_check_at timestamptz)")
            conn.execute("INSERT INTO feeds VALUES(1,false,'https://one.invalid/',14,'2020-01-01 00:00 UTC'), "
                         "(2,true,'https://two.invalid/',10,'2020-01-02 UTC'),(3,NULL,'https://three.invalid/',0,now())")
            conn.execute("CREATE TABLE entries(id bigint PRIMARY KEY, body bytea NOT NULL)")
            conn.execute("INSERT INTO entries VALUES(1,decode('efbbbf0d0a','hex'))")
        try:
            yield lambda: cluster(db)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db)))


def test_disconnect_dml_replay_and_exact_rollback(database):
    import psycopg

    with database() as conn:
        before = conn.execute("SELECT * FROM feeds ORDER BY id").fetchall()
        state = guard.inspect(conn)
        assert state["enabled_count"] == 1 and state["feed_count"] == 3
        binding = state["binding"]
        assert guard.verify(conn, OP, binding)["state"] == "open"
        assert guard.arm(conn, OP, binding)["state"] == "held"

    with database() as conn:
        assert guard.verify(conn, OP, binding)["state"] == "held"
        assert not conn.execute("SELECT id FROM feeds WHERE disabled IS false AND next_check_at<now()").fetchall()
        for command in ("UPDATE feeds SET disabled=false", "DELETE FROM feeds", "INSERT INTO feeds DEFAULT VALUES",
                        "TRUNCATE feeds", "COPY feeds FROM STDIN"):
            with pytest.raises(psycopg.errors.RaiseException, match="maintenance hold"):
                if command.startswith("COPY"):
                    with conn.cursor().copy(command) as copy:
                        copy.write("3\tf\ttest\t0\t2020-01-01\n")
                else:
                    conn.execute(command)
        conn.execute("SET session_replication_role=replica")
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE feeds SET disabled=false")
        conn.execute("SET session_replication_role=origin")
        for op, expected in ((OP, OTHER), (OTHER, binding)):
            with pytest.raises(guard.GuardError):
                guard.restore(conn, op, expected)
        with pytest.raises(guard.GuardError):
            guard.arm(conn, OP, binding)
        assert guard.restore(conn, OP, binding)["state"] == "restored"

    with database() as conn:
        assert guard.verify(conn, OP, binding)["state"] == "restored"
        assert conn.execute("SELECT * FROM feeds ORDER BY id").fetchall() == before
        assert conn.execute("SELECT encode(body,'hex') FROM entries").fetchall() == [("efbbbf0d0a",)]
        with pytest.raises(guard.GuardError):
            guard.restore(conn, OP, binding)
        with pytest.raises(guard.GuardError):
            guard.arm(conn, OP, binding)


def test_approved_client_busy_unknown_and_drift(database):
    import psycopg

    with database() as ctrl, database() as old:
        original = guard.inspect(ctrl)
        binding = original["binding"]
        clients = original["clients"]
        assert len(clients) == 1
        with pytest.raises(guard.GuardError, match="unreviewed"):
            guard.arm(ctrl, OP, binding)
        with old.transaction():
            old.execute("SELECT id FROM feeds")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                guard.arm(ctrl, OP, binding, allowed_clients=clients)
        with old.transaction():
            old.execute("SELECT 1")
            with pytest.raises(guard.GuardError, match="busy"):
                guard.arm(ctrl, OP, binding, allowed_clients=clients)
        assert guard.arm(ctrl, OP, binding, allowed_clients=clients)["state"] == "held"
    with database() as ctrl, database():
        with pytest.raises(guard.GuardError, match="unreviewed"):
            guard.restore(ctrl, OP, binding, allowed_clients=clients)
    with database() as ctrl:
        # A privileged external actor can tamper with the database. Never blindly undo it.
        ctrl.execute("ALTER TABLE feeds DISABLE TRIGGER rss_legacy_feed_hold")
        with pytest.raises(guard.GuardError):
            guard.restore(ctrl, OP, binding)
        ctrl.execute("UPDATE feeds SET feed_url='https://changed.invalid/' WHERE id=2")
        ctrl.execute("ALTER TABLE feeds ENABLE ALWAYS TRIGGER rss_legacy_feed_hold")
        with pytest.raises(guard.GuardError):
            guard.restore(ctrl, OP, binding)
        assert ctrl.execute("SELECT bool_and(disabled) FROM feeds").fetchone() == (True,)


def test_prearm_drift_and_wrong_schema(database):
    with database() as ctrl:
        binding = guard.inspect(ctrl)["binding"]
        ctrl.execute("UPDATE feeds SET parsing_error_count=15 WHERE id=1")
        with pytest.raises(guard.GuardError):
            guard.arm(ctrl, OP, binding)
        ctrl.execute("UPDATE schema_version SET version='132'")
        with pytest.raises(guard.GuardError):
            guard.inspect(ctrl)
        assert ctrl.execute("SELECT count(*) FROM feeds WHERE disabled=false").fetchone() == (1,)


def test_disconnect_before_commit_and_lost_mutation_replies(database):
    with database() as conn:
        binding = guard.inspect(conn)["binding"]
        dsn = conn.info.dsn
    child = """
import os, sys
from scripts import legacy_feed_guard as g
import psycopg
dsn, action, op, binding, phase = sys.argv[1:]
with psycopg.connect(dsn, autocommit=True) as conn:
    if phase == 'before':
        original = g._check_clients
        def cut_connection(db, allowed):
            clients = original(db, allowed)
            # Both mutators perform final live checks after their writes.
            if db.execute("SELECT to_regnamespace(%s)", ("rss_fg_" + op[:48],)).fetchone()[0]:
                os._exit(72)
            return clients
        g._check_clients = cut_connection
    getattr(g, action)(conn, op, binding)
    os._exit(73)
"""
    for action, phase, exit_code, state in (("arm", "before", 72, "open"), ("arm", "after", 73, "held"),
                                             ("restore", "after", 73, "restored")):
        rc = subprocess.run([sys.executable, "-c", child, dsn, action, OP, binding, phase], timeout=10).returncode
        assert rc == exit_code
        with database() as conn:
            assert guard.verify(conn, OP, binding)["state"] == state


@pytest.fixture(name="stock_fixture")
def stock_binary_fixture(tmp_path):
    import hashlib

    from scripts.legacy_sender_idle import BINARY_SHA256

    old = os.environ.get("LEGACY_STOCK_TEST_ROOTFS")
    if not old:
        pytest.skip("requires pinned stock 2.3.2 linux/amd64 fixture")
    source = Path(old)
    with (source / "miniflux-stock").open("rb") as binary:
        assert hashlib.file_digest(binary, "sha256").hexdigest() == BINARY_SHA256
    root = tmp_path / "stock"
    (root / "socket").mkdir(parents=True)
    # The unprivileged synthetic sender enters this chroot under a private umask.
    root.chmod(0o755)
    shutil.copytree(source / "lib", root / "lib", symlinks=True)
    shutil.copy2(source / "miniflux-stock", root / "miniflux-stock")

    def migrate(host, database):
        assert database.startswith("synthetic_") and "/" not in database and host.startswith("/tmp/rss-pg-")
        command = ["unshare", "--mount", "--net", "--pid", "--fork", "--kill-child", "--mount-proc",
                   "--", "sh", "-eu", "-c", """
            mount --make-rprivate /
            ip link set lo up
            mount --bind "$1" "$2/socket"
            shift
            stock=$1
            shift
            exec chroot --userspec=65534:65534 --groups=65534 "$stock" /miniflux-stock "$@"
            """, "stock-fixture", host, str(root)]
        env = dict(PATH=os.environ["PATH"], LC_ALL="C", HOME="/", GOMAXPROCS="1",
                   DATABASE_URL=f"postgresql://postgres@/{database}?host=/socket&sslmode=disable",
                   LISTEN_ADDR="127.0.0.1:18080", WORKER_POOL_SIZE="1", POLLING_FREQUENCY="1")
        subprocess.run(command + ["-migrate"], env=env, capture_output=True, timeout=30, check=True)
        return command, env

    return migrate


def test_stock_232_scheduler_tick_after_disconnect(cluster, stock_fixture, tmp_path):
    """Exercise the real stock scheduler on its own schema, socket and private loopback."""
    import hashlib

    with cluster("postgres") as admin:
        admin.execute("CREATE DATABASE synthetic_stock")
        command, env = stock_fixture(admin.info.host, "synthetic_stock")
        with cluster("synthetic_stock") as seed:
            user = seed.execute("INSERT INTO users(username) VALUES ('synthetic') RETURNING id").fetchone()[0]
            category = seed.execute("INSERT INTO categories(user_id,title) VALUES(%s,'synthetic') RETURNING id", (user,)).fetchone()[0]
            seed.execute("""INSERT INTO feeds(user_id,category_id,title,feed_url,site_url,disabled,next_check_at)
                SELECT %s,%s,'synthetic','http://127.0.0.1:18081/'||n,'http://127.0.0.1:18081',flag,
                       now()-interval '1 day' FROM (VALUES(1,false),(2,true),(3,null::boolean)) v(n,flag)""",
                         (user, category))
        with (tmp_path / "stock.log").open("w") as log:
            server = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True)
            try:
                with cluster("synthetic_stock") as conn:
                    for _ in range(150):
                        assert server.poll() is None, (tmp_path / "stock.log").read_text()[-900:]
                        sessions = conn.execute("""SELECT count(*) FROM pg_stat_activity
                            WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='idle'""").fetchone()[0]
                        if sessions:
                            break
                        time.sleep(.1)
                    assert sessions
                    time.sleep(.3)
                    review = guard.inspect(conn)
                    clients, binding = review["clients"], review["binding"]
                    assert clients and review["feed_count"] == 3 and review["enabled_count"] == 1
                    assert guard.arm(conn, OP, binding, allowed_clients=clients)["enabled_count"] == 0
                    marker = conn.execute("SELECT clock_timestamp()").fetchone()[0]

                # All committing connections closed. Observe an actual timer tick.
                with cluster("synthetic_stock") as conn:
                    until = time.monotonic() + 76
                    while time.monotonic() < until:
                        queries = conn.execute("""SELECT query FROM pg_stat_activity
                            WHERE datname=current_database() AND pid<>pg_backend_pid() AND state='idle'
                              AND query_start > %s AND query LIKE 'SELECT id, user_id, feed_url FROM feeds%%'""",
                                               (marker,)).fetchall()
                        if queries:
                            break
                        assert server.poll() is None
                        time.sleep(.2)
                    assert len(queries) == 1 and hashlib.sha256(queries[0][0].encode()).hexdigest() == (
                        "55a35598fa185f974fffd4617e897efd9f384f1661d0a5639ced683ea44da92b")
                    assert guard.verify(conn, OP, binding, allowed_clients=clients)["enabled_count"] == 0
            finally:
                if server.poll() is None:
                    os.killpg(server.pid, signal.SIGTERM)
                    server.wait(timeout=10)
        with cluster("synthetic_stock") as conn:
            assert guard.restore(conn, OP, binding)["enabled_count"] == 1
            assert conn.execute("SELECT disabled FROM feeds ORDER BY id").fetchall() == [(False,), (True,), (None,)]
        admin.execute("DROP DATABASE synthetic_stock")
