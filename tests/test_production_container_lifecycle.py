"""Real migration/SQLite/files/flock; Docker is a narrow unit transport double."""
from copy import deepcopy

import pytest

from test_production_migration import prepared  # noqa: F401
from services import admission_fence as gate, production_migration as migration
from services import production_container_lifecycle as lifecycle


def container(identifier, name, role, image):
    return {"Id": identifier, "Image": image, "RestartCount": 0,
        "Config": {"User": "0:0", "Labels": {"com.docker.compose.service": name}, "Env": ["AI_FILTER_ROLE=" + role]},
        "HostConfig": {"GroupAdd": [], "PortBindings": {}}, "Mounts": [], "NetworkSettings": {"Networks": {}},
        "State": {"Status": "created", "Running": False, "Paused": False, "Restarting": False,
                  "Dead": False, "StartedAt": "0001-01-01T00:00:00Z", "FinishedAt": "0001-01-01T00:00:00Z"}}


@pytest.fixture
def setup_lifecycle(prepared, monkeypatch):  # noqa: F811
    p = prepared
    dirs = [p["directory"] / name for name in ("grants", "slots", "lifecycle")]
    for directory in dirs:
        directory.mkdir(mode=0o700)
    runtime_root, state, evidence = dirs
    rows = [container("1" * 64, "previous-api", "web", "sha256:" + "c" * 64),
            container("2" * 64, "previous-worker", "worker", "sha256:" + "c" * 64)]
    contract = {"app_services": ["candidate-api", "candidate-worker"], "review": {
        "existing_topology": lifecycle.private.runtime_topology(rows),
        "service_mapping": {"candidate-api": ["previous-api"], "candidate-worker": ["previous-worker"]}}}
    manifest = {"services": {"candidate-api": {"environment": {"AI_FILTER_ROLE": "web", "AI_FILTER_EVENT_WORKBENCH": "off"}},
                             "candidate-worker": {"environment": {"AI_FILTER_ROLE": "worker", "AI_FILTER_EVENT_WORKBENCH": "off"}}}}
    calls = []
    monkeypatch.setattr(lifecycle.private, "load", lambda *a, **kw: (contract, manifest, "e" * 64))
    monkeypatch.setattr(lifecycle.private, "preflight", lambda *a: None)
    monkeypatch.setattr(lifecycle.private, "inspect_project", lambda *a: deepcopy(rows))
    def compose(*args):
        command = args[-1]
        calls.append(command)
        assert "--no-recreate" in command and "up" not in command and "--remove-orphans" not in command
        assert "--no-deps" not in command
        assert command[-7:] == ["create", "--no-recreate", "--no-build", "--pull", "never", "candidate-api", "candidate-worker"]
        rows.extend([container("3" * 64, "candidate-api", "web", p["permit"]["source"]["image_id"]),
                     container("4" * 64, "candidate-worker", "worker", p["permit"]["source"]["image_id"])])
    monkeypatch.setattr(lifecycle.private, "compose", compose)
    def verify(_session, _root, _state, _descriptor, identifier, role, *, running):
        row = next(r for r in rows if r["Id"] == identifier)
        gate._require(row["Image"] == p["permit"]["source"]["image_id"] and row["RestartCount"] == 0
                      and row["State"]["Running"] is running, "synthetic execution drift")
        return row
    monkeypatch.setattr(lifecycle.startup, "verify_container", verify)
    def run(command):
        calls.append(command)
        assert command == ["docker", "start", "3" * 64, "4" * 64]
        for row in rows[2:]:
            row["State"].update(Status="running", Running=True, StartedAt="2026-10-27T00:00:00Z")
        for path in runtime_root.glob("*.grant.json"):
            grant = gate._read(path)
            gate._write(state / f"{grant['slot']}.0.json", grant)
        return b""
    monkeypatch.setattr(lifecycle.private, "run", run)
    def query(_session, _root, _state, *, slot, attempt, operation_id):
        grant = gate._read(runtime_root / f"{slot}.0.grant.json")
        assert attempt == 0 and operation_id == grant["attempt_operation_id"]
        return {"status": "closed_initialized", "receipt_sha256": gate._hash(grant), "business_open": False}
    monkeypatch.setattr(lifecycle.startup, "query", query)
    paths = {"database": str(p["db"]), "config": p["permit"]["config"]["path"],
             "freeze": str(p["fence"].root), "state": str(state)}
    with migration.locked_session(p["root"], p["permit"]) as session:
        session.authorize()
        session.migrate()
        yield {**p, "session": session, "dirs": dirs, "paths": paths, "rows": rows,
               "calls": calls, "contract": contract, "manifest": manifest, "run": run}


def create(p):
    return lifecycle.create(p["session"], *p["dirs"], operation_id="9" * 64, paths=p["paths"], web_workers=2, threads=4)


def test_create_grant_start_query_preserves_previous_ids(setup_lifecycle):
    p = setup_lifecycle
    previous = deepcopy(p["rows"])
    created = create(p)
    assert created["containers"] == {"web": "3" * 64, "worker": "4" * 64}
    assert all(not r["State"]["Running"] for r in p["rows"])
    result = lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
    assert result["status"] == "closed_initialized" and not result["business_open"]
    assert p["rows"][:2] == previous
    assert lifecycle.query(p["session"], *p["dirs"], operation_id="9" * 64) == result
    assert len(p["calls"]) == 2
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)


@pytest.mark.parametrize("field,value", [("Running", True), ("Paused", True), ("Restarting", True), ("Status", "dead")])
def test_previous_must_be_stopped_before_any_create(setup_lifecycle, field, value):
    p = setup_lifecycle
    p["rows"][0]["State"][field] = value
    with pytest.raises(gate.AdmissionError, match="safely stopped"):
        create(p)
    assert not p["calls"] and not (p["dirs"][2] / "create.intent.json").exists()


def test_create_ack_loss_never_recreates_and_retains_evidence(setup_lifecycle, monkeypatch):
    p = setup_lifecycle
    original = lifecycle.private.compose
    def lost(*args):
        original(*args)
        raise TimeoutError("synthetic create ACK unknown")
    monkeypatch.setattr(lifecycle.private, "compose", lost)
    with pytest.raises(TimeoutError):
        create(p)
    assert (p["dirs"][2] / "create.intent.json").exists() and len(p["rows"]) == 4
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        create(p)
    assert len(p["calls"]) == 1


def test_start_ack_loss_query_confirms_without_second_start(setup_lifecycle, monkeypatch):
    p = setup_lifecycle
    create(p)
    def lost(command):
        p["run"](command)
        raise TimeoutError("synthetic start ACK unknown")
    monkeypatch.setattr(lifecycle.private, "run", lost)
    with pytest.raises(TimeoutError):
        lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
    result = lifecycle.query(p["session"], *p["dirs"], operation_id="9" * 64)
    assert result["status"] == "closed_initialized" and len(p["calls"]) == 2


@pytest.mark.parametrize("drift", ["old_restart", "old_running", "new_identity", "new_restart", "foreign", "grant"])
def test_identity_changes_block_start_without_replacing_anything(setup_lifecycle, drift):
    p = setup_lifecycle
    create(p)
    if drift == "old_restart":
        p["rows"][0]["RestartCount"] = 1
    elif drift == "old_running":
        p["rows"][0]["State"]["Running"] = True
    elif drift == "new_identity":
        p["rows"][2]["Id"] = "a" * 64
    elif drift == "new_restart":
        p["rows"][2]["RestartCount"] = 1
    elif drift == "foreign":
        p["rows"].append(container("a" * 64, "foreign", "web", "sha256:" + "b" * 64))
    else:
        path = p["dirs"][0] / "web-1.0.grant.json"
        grant = gate._read(path)
        gate._write(path, {**grant, "container_id": "a" * 64})
    with pytest.raises(gate.AdmissionError):
        lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
    assert len(p["calls"]) == 1


def test_partial_grant_failure_preserves_all_prior_material(setup_lifecycle, monkeypatch):
    p = setup_lifecycle
    original = lifecycle.startup.grant
    def fail(*args, **kwargs):
        if kwargs["slot"] == "web-2":
            raise OSError("synthetic directory sync failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(lifecycle.startup, "grant", fail)
    with pytest.raises(OSError):
        create(p)
    assert (p["dirs"][0] / "web-1.0.grant.json").exists()
    assert not (p["dirs"][2] / "created.json").exists()
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        create(p)
    assert len(p["calls"]) == 1


@pytest.mark.parametrize("recover_before_first_start", [False, True])
def test_created_rename_sync_failure_requires_start_directory_barrier(
    setup_lifecycle, monkeypatch, recover_before_first_start,
):
    p = setup_lifecycle
    evidence = p["dirs"][2]
    created_path = evidence / "created.json"
    original_sync, original_run = gate._sync_directory, lifecycle.private.run
    sync_failed, events = [True], []

    def sync(path):
        if path == evidence and created_path.exists():
            events.append("sync_failed" if sync_failed[0] else "sync_confirmed")
            if sync_failed[0]:
                raise OSError("synthetic created/start directory sync failure")
        original_sync(path)

    def run(command):
        assert events[-1] == "sync_confirmed"
        events.append("docker_start")
        return original_run(command)

    monkeypatch.setattr(gate, "_sync_directory", sync)
    monkeypatch.setattr(lifecycle.private, "run", run)
    with pytest.raises(OSError, match="directory sync failure"):
        create(p)
    created_bytes = created_path.read_bytes()
    created_inode = created_path.stat().st_ino
    assert not created_path.with_suffix(".json.pending").exists()
    assert len(p["calls"]) == 1 and events == ["sync_failed"]

    sync_failed[0] = not recover_before_first_start
    if recover_before_first_start:
        result = lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
        assert result["status"] == "closed_initialized"
        assert events[:3] == ["sync_failed", "sync_confirmed", "docker_start"]
        assert len(p["calls"]) == 2
    else:
        with pytest.raises(OSError, match="directory sync failure"):
            lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
        assert (evidence / "start.intent.json").exists()
        assert events == ["sync_failed", "sync_failed"] and len(p["calls"]) == 1
        sync_failed[0] = False
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        lifecycle.start(p["session"], *p["dirs"], operation_id="9" * 64)
    assert created_path.read_bytes() == created_bytes and created_path.stat().st_ino == created_inode
    assert events.count("docker_start") == int(recover_before_first_start)


@pytest.mark.parametrize("role", ["web", "worker"])
def test_existing_internal_host_alias_never_grants_a_new_port_or_alias(role):
    service = {"environment": {"AI_FILTER_ROLE": role}, "restart": "no",
               "extra_hosts": ["host.docker.internal:host-gateway"]}
    if role == "web":
        service["expose"] = ["5000"]
    manifest = {"services": {"candidate": service}}
    contract = {"review": {"service_mapping": {"candidate": ["old"]}}}
    lifecycle._create_scope(manifest)
    for previous in (True, False):
        row = container("a"*64, "old" if previous else "candidate", role, "sha256:"+"b"*64)
        row["HostConfig"].update(ExtraHosts=service["extra_hosts"], PublishAllPorts=False,
                                 RestartPolicy={"Name": "no", "MaximumRetryCount": 0})
        if role == "web":
            row["Config"]["ExposedPorts"] = {"5000/tcp": {}}
        def check():
            lifecycle._check_host_aliases(contract, manifest, {role: "candidate"}, [row], previous=previous)
        check()
        row["HostConfig"]["PublishAllPorts"] = True
        with pytest.raises(gate.AdmissionError):
            check()
        row["HostConfig"].update(PublishAllPorts=False, ExtraHosts=["localhost:host-gateway"])
        with pytest.raises(gate.AdmissionError):
            check()
    for change in ({"expose": ["5001"]}, {"ports": [5000]}, {"extra_hosts": ["unreviewed:host-gateway"]},
                   {"restart": "always"}):
        with pytest.raises(gate.AdmissionError):
            lifecycle._create_scope({"services": {"candidate": {**service, **change}}})


@pytest.mark.parametrize("omitted", ["worker", "web"])
def test_controlled_host_alias_requires_both_roles(omitted):
    services = {role: {"environment": {"AI_FILTER_ROLE": role}, "restart": "no",
                       "extra_hosts": ["host.docker.internal:host-gateway"]} for role in ("web", "worker")}
    services["web"]["expose"] = ["5000"]
    lifecycle._create_scope({"services": services})
    services[omitted] = {"environment": {"AI_FILTER_ROLE": omitted}, "restart": "always"}
    with pytest.raises(gate.AdmissionError, match="host alias"):
        lifecycle._create_scope({"services": services})


@pytest.mark.parametrize("previous", [True, False])
@pytest.mark.parametrize("change", [{"ExtraHosts": ["host.docker.internal:host-gateway"]}, {"PublishAllPorts": True}])
def test_undeclared_runtime_alias_or_port_fails_closed(previous, change):
    row = container("a"*64, "old" if previous else "new", "worker", "sha256:"+"b"*64)
    row["HostConfig"].update(change)
    with pytest.raises(gate.AdmissionError, match="undeclared"):
        lifecycle._check_host_aliases({"review": {"service_mapping": {"new": ["old"]}}},
                                      {"services": {"new": {}}}, {"worker": "new"}, [row], previous=previous)
