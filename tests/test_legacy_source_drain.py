"""Real PG15 and storage locks; the socket peer models an independent source."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import hashlib
import hmac
from pathlib import Path
import select
import socket
from types import SimpleNamespace
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest

from scripts import legacy_source_drain as drain
from tests.test_legacy_delivery_custody import BODY, KEY, OP, PEER, accept, capture
from tests.test_legacy_delivery_custody import storage  # noqa: F401
from tests.test_legacy_feed_guard import database, pg_cluster_fixture  # noqa: F401


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux peer credentials and process identity")
PORTS = (18082, 18083)


def sample(conn, plan, binding, spec, key):
    # These tests isolate the data checks. The CLI tests exercise the retained window.
    return drain._observe(conn, plan, binding, spec, key, PORTS, lambda: None)


@pytest.fixture
def scope(database, storage, tmp_path):  # noqa: F811
    archive, spool = storage
    with database() as conn:
        conn.execute("ALTER TABLE feeds ADD user_id bigint DEFAULT 1, ADD webhook_url text")
        conn.execute("""CREATE TABLE integrations(user_id bigint PRIMARY KEY, webhook_url text,
            webhook_secret text, webhook_enabled boolean)""")
        conn.execute("INSERT INTO integrations VALUES(1,%s,%s,true)", (drain.routing._url(PORTS[0]), KEY.decode()))
        binding = drain.feeds.inspect(conn)["binding"]
        drain.routing.route(conn, "arm", OP, binding, KEY, *PORTS)
        drain.feeds.arm(conn, OP, binding)
    journal = drain.disk.directory(tmp_path / "natural_score_continuations", create=True)
    drain.disk.create_lock(journal / ".lock")
    db = tmp_path / "cache.db"
    with sqlite3.connect(db) as sql:
        sql.execute("CREATE TABLE app_meta(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
        sql.executemany("INSERT INTO app_meta VALUES(?,?)", zip(drain.inventory.META_KEYS, ("2", "2", "100")))
    db.chmod(0o600)
    spec = {"spool": str(spool), "journal": str(journal), "database": str(db),
            "identities": {"spool": drain.disk.identity(spool), "journal": drain.disk.identity(journal),
                           "database": drain.inventory._identity(db.lstat())}}
    return archive, spool, binding, spec


@contextmanager
def peer(scope, fault="none"):
    archive, spool, _, _ = scope
    expected = drain.gate._hash([hashlib.sha256(BODY).hexdigest()])
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        address = str(Path(short) / "peer")
        with subprocess.Popen([sys.executable, "-IB", "-c", PEER, address, fault, expected],
                              stdout=subprocess.PIPE) as child:
            try:
                assert child.stdout.readline() == b"ready\n"
                yield {"operation_id": OP, "handover": {
                    "socket": address, "supervisor": drain.legacy._process(child.pid), "generation": "a" * 64,
                    "archive": str(archive), "spool": str(spool),
                    "identities": {"archive": drain.disk.identity(archive), "spool": drain.disk.identity(spool)}}}
            finally:
                child.terminate()
                child.wait(timeout=5)


@pytest.fixture
def approved(monkeypatch):
    # Binary registration is tested by test_legacy_delivery_custody. Authenticate
    # this fixture process and all socket replies using the real challenge path.
    calls = []
    monkeypatch.setattr(drain.legacy, "_approved_observer", lambda plan, peer: calls.append(peer))
    return calls


def test_locked_report_with_real_completed_receipt(database, scope, approved, monkeypatch):  # noqa: F811
    archive, spool, binding, spec = scope
    assert capture(archive) == accept(spool)
    challenge = drain.custody.challenge

    def while_held(*args):
        for lock in (archive / ".lock", spool / ".lock", Path(spec["journal"]) / ".lock"):
            with pytest.raises(BlockingIOError), drain.inventory.existing_lock(lock):
                pytest.fail("competing lock granted")
        return challenge(*args)

    monkeypatch.setattr(drain.custody, "challenge", while_held)
    with database() as conn, peer(scope) as plan:
        result = sample(conn, plan, binding, spec, KEY)
        assert result["custody"]["deliveries"] == 1
        assert len(set(result["source_challenges"])) == 2
        assert result["outbox_blockers"] == ["postgres_not_observed"]
        assert not result["switch_authorized"]
        assert approved == [plan["handover"]["supervisor"]] * 2


@pytest.mark.parametrize(("fault", "reason"), [
    ("async_integrations", "handover not confirmed"), ("unconfirmed_deliveries", "handover not confirmed"),
    ("late", "handover not confirmed"), ("roster", "handover not confirmed"),
    ("unconfirmed_receipt", "unfinished work"), ("missing_original", "handover not confirmed"),
    ("wrong_key", "signing key differ"), ("bad_signature", "invalid legacy signed original"),
    ("queue", "unfinished work"), ("outbox", "without an outbox"),
])
def test_source_and_storage_must_agree(database, scope, approved, fault, reason):  # noqa: F811
    archive, spool, binding, spec = scope
    if fault != "missing_original":
        delivery = capture(archive)
        if fault == "bad_signature":
            path = archive / (delivery + ".json")
            drain.disk.write(path, dict(drain.disk.read(path), signature="0" * 64))
    accept(spool, status="accepted" if fault == "unconfirmed_receipt" else "completed")
    if fault == "queue":
        task = {"entries": [], "type": "refresh"}
        digest = drain.gate._hash(task)
        drain.disk.write(spool / (digest + ".json"), {"version": 1, "digest": digest, "task": task, "attempts": 0})
    with database() as conn, peer(scope, fault) as plan:
        if fault == "outbox":
            conn.execute("CREATE TABLE webhook_outbox(id bigint)")
        with pytest.raises(drain.gate.AdmissionError, match=reason):
            sample(conn, plan, binding, spec, b"invalid" if fault == "wrong_key" else KEY)


def test_missing_review_blocks(database, scope, monkeypatch):  # noqa: F811
    _, _, binding, spec = scope
    with database() as conn, peer(scope) as plan:
        monkeypatch.setattr(drain.legacy, "OBSERVER_REVIEW", Path(spec["database"]).parent / "absent-review")
        with pytest.raises(FileNotFoundError):
            sample(conn, plan, binding, spec, KEY)


@pytest.mark.parametrize(("action", "error", "reason"), [
    ("connect", drain.feeds.GuardError, "client"),
    ("disconnect", drain.gate.AdmissionError, "session history changed"),
    ("add_outbox", drain.gate.AdmissionError, "schema changed"),
])
def test_connection_arriving_during_second_challenge(database, scope, approved, monkeypatch, action, error, reason):  # noqa: F811
    archive, spool, binding, spec = scope
    assert capture(archive) == accept(spool)
    challenge = drain.custody.challenge
    with database() as conn, peer(scope) as plan:
        calls = []
        competing = None

        def observe_source(*args):
            nonlocal competing
            reply = challenge(*args)
            calls.append(reply)
            if len(calls) == 2:
                competing = database()
                if action == "add_outbox":
                    competing.execute("CREATE TABLE public.webhook_outbox(id bigint)")
                if action != "connect":
                    competing.close()
            return reply

        monkeypatch.setattr(drain.custody, "challenge", observe_source)
        try:
            with pytest.raises(error, match=reason):
                sample(conn, plan, binding, spec, KEY)
        finally:
            if competing is not None:
                competing.close()
        assert len(calls) == 2


def test_actual_pg_waiter_arriving_during_last_challenge_blocks(database, scope, approved, monkeypatch):  # noqa: F811
    archive, spool, binding, spec = scope
    assert capture(archive) == accept(spool)
    challenge = drain.custody.challenge
    with database() as conn, peer(scope) as plan, ThreadPoolExecutor(1) as pool:
        calls = []

        def read_feeds():
            with database() as competing:
                competing.execute("SET statement_timeout='5s'")
                return competing.execute("SELECT count(*) FROM public.feeds").fetchone()

        def observe_source(*args):
            reply = challenge(*args)
            calls.append(reply)
            if len(calls) == 2:
                future = pool.submit(read_feeds)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    blocked = conn.execute("""SELECT EXISTS (SELECT FROM pg_locks WHERE
                        relation='public.feeds'::regclass AND NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))""").fetchone()[0]
                    if blocked:
                        break
                    time.sleep(.01)
                assert blocked and not future.done()
            return reply

        monkeypatch.setattr(drain.custody, "challenge", observe_source)
        with pytest.raises(drain.gate.AdmissionError, match="lock waiter"):
            sample(conn, plan, binding, spec, KEY)
        assert len(calls) == 2


@pytest.mark.parametrize(("change", "reason"), [
    ("ALTER TABLE public.feeds DISABLE TRIGGER rss_legacy_feed_hold", "held feed state changed"),
    ("ALTER TABLE public.integrations DISABLE TRIGGER rss_hold_route", "route binding or guard changed"),
    (f"UPDATE rss_route_{OP[:48]}.receipt SET binding=repeat('0',64)", "route binding or guard changed"),
])
def test_guard_drift_after_shared_verify(database, scope, approved, monkeypatch, change, reason):  # noqa: F811
    _, _, binding, spec = scope
    verify = drain.feeds.verify

    def loosen_after_check(*args):
        result = verify(*args)
        with database() as contender:
            contender.execute(change)
        return result

    monkeypatch.setattr(drain.feeds, "verify", loosen_after_check)
    with database() as conn, peer(scope) as plan, pytest.raises(drain.gate.AdmissionError, match=reason):
        sample(conn, plan, binding, spec, KEY)


def first_hop(root, archive, spool, fault, monkeypatch):
    wire = drain.supervisor.wire.Ingress(root / "wire", archive, OP, KEY, PORTS[0])
    wire.init()
    monkeypatch.setattr(wire, "_forward", lambda body, signature, delivery: accept(spool, body))
    delivery = wire.accept(len(BODY), hmac.digest(KEY, BODY, "sha256").hex(), lambda _: BODY)
    if fault == "reading":
        wire.before_accept()
    if fault == "dispatched":
        state = wire._load()
        state["deliveries"][delivery] = "dispatched"
        wire._save(state)
    if fault == "bad_copy":
        path = wire.originals / (delivery + ".json")
        drain.disk.write(path, dict(drain.disk.read(path), signature="0" * 64))
    return wire


@pytest.mark.parametrize("fault", ["none", "live", "unheld", "resume_in_locks", "foreign_layout", "missing_wal",
                                   "reading", "dispatched", "bad_copy", "journal_busy", "originals_busy",
                                   "late_backlog", "late_wire"])
def test_fixed_cli_under_two_real_locks(database, scope, approved, monkeypatch, capsys, fault):  # noqa: F811
    import os

    from services.production_release_lock import retained_release_lock
    from tests.test_production_legacy_takeover import container

    archive, spool, binding, spec = scope
    if fault == "missing_wal":
        with sqlite3.connect(spec["database"]) as sql:
            assert sql.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        sql.close()
    with database() as probe:
        dsn = probe.info.dsn
    with (peer(scope) as plan, tempfile.TemporaryDirectory(dir="/tmp") as root,
          socket.socket() as listener, socket.socket() as client):
        control = Path(root)
        wire = first_hop(control, archive, spool, fault, monkeypatch)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        def capture_listener(cfg, original, observed):
            assert original is cap and observed is wire and cfg is setup
            drain.gate._require(not select.select([listener], [], [], 0)[0], "capture backlog not empty")
        monkeypatch.setattr(drain.supervisor, "_capture_listener", capture_listener)
        rows = {r: container(i, r) for i, r in enumerate(drain.legacy.ROLES, 1)}
        for row in rows.values():
            row["Mounts"] = [{"Source": str(spool.parent), "Type": "bind", "Destination": "/app/data", "RW": True}]
            row["Config"]["Env"] = []
            row["State"].update(Running=False, Status="exited", FinishedAt="synthetic-stop")
        if fault == "live":
            rows["worker"]["State"].update(Running=True, Status="running")
        if fault == "foreign_layout":
            rows["worker"]["Config"]["Env"] = ["AI_FILTER_DB_PATH=/app/data/other.db"]
        identities = {r: drain.legacy.container_identity(row) for r, row in rows.items()}
        plan.update(docker={"path": "/fixture/docker"}, containers=identities)
        by_id = {row["Id"]: row for row in rows.values()}
        cap = SimpleNamespace(root=control, plan=plan,
                              transport=SimpleNamespace(inspect=lambda _, ident: by_id[ident]))
        cap._containers = lambda: drain.legacy.LegacyTakeover._containers(cap)
        release_path, writer_path = control / "release.lock", control / "writer.lock"
        for path in (release_path, writer_path):
            drain.disk.create_lock(path)
        dsn_file = control / "dsn"
        dsn_file.write_text(dsn)
        dsn_file.chmod(0o400)
        monkeypatch.setattr(drain.legacy, "ROOT_UID", os.geteuid())
        setup = {"operation_id": OP, "feed_binding": binding, "dsn": drain.legacy._record(dsn_file)[0],
                 "capture": {"listen_port": PORTS[1]}}
        monkeypatch.setattr(drain.supervisor, "_review", lambda: (setup, {}))

        def still_locked(*, active=True):
            assert active
            for lock in (release_path, writer_path):
                with pytest.raises(BlockingIOError), drain.inventory.existing_lock(lock):
                    pytest.fail("control lock unavailable")

        cap.check = still_locked
        stops = []

        def check_stopped():
            still_locked()
            status = cap._containers()
            drain.gate._require(all(not row["running"] and row["status"] == "exited" for row in status.values()),
                                "simulated original stop is not sealed")
            stops.append(status)
            return {"operation_id": OP, "containers": status}

        cap.check_stopped = check_stopped

        @contextmanager
        def window(operation):
            assert operation == OP
            with retained_release_lock(release_path) as lock, drain.inventory.existing_lock(writer_path):
                yield SimpleNamespace(cap=cap, release=lock, p=setup, wire=wire,
                                      producers=SimpleNamespace(query=lambda: "partial" if fault == "unheld" else "held"))
        monkeypatch.setattr(drain.supervisor, "original_window", window)
        real_challenge = drain.custody.challenge
        def challenge(*args):
            for item in (wire.journal, wire.originals):
                with pytest.raises(BlockingIOError), drain.inventory.existing_lock(item / ".lock"):
                    pytest.fail("first-hop lock released during joint inventory")
            result = real_challenge(*args)
            if fault == "resume_in_locks":
                rows["worker"]["State"].update(Running=True, Status="running")
            if fault == "late_backlog" and not select.select([listener], [], [], 0)[0]:
                client.connect(listener.getsockname())
            if fault == "late_wire":
                state = wire._load()
                state["reading"]["0" * 64] = "connection"
                wire._save(state)
            return result
        monkeypatch.setattr(drain.custody, "challenge", challenge)
        exclusive = []
        transaction = drain.feeds._transaction
        def tracked(conn, **kwargs):
            if kwargs["exclusive"]:
                exclusive.append(True)
            return transaction(conn, **kwargs)
        monkeypatch.setattr(drain.feeds, "_transaction", tracked)
        other = {"journal_busy": wire.journal, "originals_busy": wire.originals}.get(fault)
        with drain.inventory.existing_lock(other / ".lock") if other else nullcontext():
            code = drain.main(["--operation-id", OP])
        output = capsys.readouterr()
        if fault == "none":
            result = drain.gate._parsed(output.out.encode())
            assert code == 0 and result["switch_authorized"] is False and len(stops) == 2
            assert result["stopped_sha256"] == drain.gate._hash({"operation_id": OP, "containers": stops[0]})
        else:
            assert code == 1 and not output.out and dsn not in output.err
            assert drain.gate._parsed(output.err.encode())["switch_authorized"] is False
            assert bool(exclusive) is (fault in {"resume_in_locks", "late_backlog", "late_wire"})
        if fault == "missing_wal":
            assert not any(Path(spec["database"] + part).exists() for part in ("-wal", "-shm"))


def test_cli_refuses_paths_or_dsn_arguments():
    with pytest.raises(SystemExit) as error:
        drain.main(["--operation-id", OP, "--dsn", "synthetic"])
    assert error.value.code == 2
