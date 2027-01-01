"""Resource/evidence runner guards; these unit checks are not native proof."""
import importlib.util
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest

import pytest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("completion_runner", ROOT / "scripts/verify_cutover_completion_native.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class CompletionNativeGuards(unittest.TestCase):
    def test_non_native_refuses_before_docker_or_build(self):
        with patch.object(runner.platform, "system", return_value="Darwin"), patch.object(runner, "base_runner") as base:
            with self.assertRaises(ValueError):
                runner.run(Path("unused"), Path("unused"))
            base.assert_not_called()

    def test_all_domains_and_historical_crash_recovery_run_under_actual_limits(self):
        expected = {"tests/test_independent_drain_inventory.py", "tests/test_frozen_cutover.py",
                    "tests/test_handoff_runtime_adapter.py", "tests/test_controlled_startup.py",
                    "tests/test_frozen_cutover_actual_startup.py", "tests/test_miniflux_handoff_adapter.py",
                    "tests/test_miniflux_host_joint_native.py", "tests/test_durable_handoff_crash_diagnostics.py",
                    "tests/test_durable_handoff_cutover.py", "tests/test_production_migration.py",
                    "tests/test_production_startup.py", "tests/test_production_startup_native.py",
                    "tests/test_production_sender_driver.py", "tests/test_sender_drain_contract.py",
                    "tests/test_sender_pg_deadlines.py", "tests/test_production_startup_pg_fixture.py",
                    "tests/test_receiver_drain_transfer.py", "tests/test_receiver_drain_driver.py",
                    "tests/test_takeover_readonly_preflight.py", "tests/test_joint_drain_controller.py",
                    "tests/test_receiver_drain_fixture_runtime.py", "tests/test_sender_receiver_joint_native.py",
                    "tests/test_production_activation.py",
                    "tests/test_production_initial_fence.py",
                    "tests/test_production_initial_candidates.py", "tests/test_production_initial_migration.py",
                    "tests/test_production_container_lifecycle.py",
                    "tests/test_production_create_scope.py",
                    "tests/test_production_active_verification.py",
                    "tests/test_release_container_lifecycle.py",
                    "tests/test_miniflux_activation_adapter.py",
                    "tests/test_sender_activation_driver.py",
                    "tests/test_production_activation_native.py",
                    "tests/test_production_release_lock.py", "tests/test_production_admission_lifecycle.py",
                    "tests/test_production_admission_supervisor.py", "tests/test_production_admission_watchdog.py",
                    "tests/test_private_release_control_subpaths.py", "tests/test_production_legacy_mount_fixture.py",
                    "tests/test_production_legacy_takeover.py", "tests/test_sender_namespace_http.py",
                    "tests/test_controlled_production_release.py", "tests/test_controlled_release_finalize.py",
                    "tests/test_controlled_release_shell.py", "tests/test_production_release_adapter_workflow_paths.py",
                    "tests/test_production_gateway_switch.py", "tests/test_production_gateway_native.py",
                    "tests/test_production_namespace_native.py", "tests/test_production_admission_image_sources.py",
                    "tests/test_production_admission_environment.py", "tests/test_production_sender_bootstrap.py",
                    "tests/test_production_sender_bootstrap_native.py", "tests/test_production_sender_native_bridge.py",
                    "tests/test_production_receiver_bootstrap.py",
                    "tests/test_production_receiver_bootstrap_native.py",
                    "tests/test_sender_external_postgres_identity.py",
                    "tests/test_sender_host_loopback_pg.py", "tests/test_sender_host_loopback_postgres_identity.py",
                    "tests/test_production_sender_host_loopback_plan.py", "tests/test_production_sender_bootstrap_direct131.py",
                    "tests/test_sender_host_loopback_pg_inventory.py", "tests/test_production_sender_bootstrap_host_pg.py",
                    "tests/test_sender_namespace_host_listener.py",
                    "tests/test_retained_gateway_configuration.py",
                    "tests/test_retained_gateway_socket_diagnostics.py",
                    "tests/test_retained_gateway_custody.py",
                    "tests/test_production_gateway_custody_lifecycle.py",
                    "tests/test_production_gateway_custody_native.py",
                    "tests/test_legacy_gateway_configuration.py",
                    "tests/test_controlled_release_finalize_custody.py",
                    "tests/test_production_sender_bootstrap_export.py",
                    "tests/test_production_sender_bootstrap_pg_diagnostics.py",
                    "tests/test_production_sender_bootstrap_host_native.py",
                    "tests/test_release_gate_node.py"}
        actual = {node.value for node in ast.walk(ast.parse(runner.CONTAINER_TEST))
                  if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("tests/")}
        self.assertEqual(set(runner.TESTS), expected)
        self.assertEqual(len(runner.TESTS), len(expected))
        self.assertEqual(actual, expected)
        for name in ("app.py", "worker_main.py", "core", "db", "services", "config.yaml", "modules",
                     "ops/miniflux", ".github/workflows", "gunicorn.conf.py", "Dockerfile", "requirements-prod.txt", "start.sh", "pytest.ini"):
            self.assertIn(name, runner.MOUNTS)
        self.assertIn("memory.peak", runner.CONTAINER_TEST)
        self.assertIn("memory.events", runner.CONTAINER_TEST)

    def test_temporary_dependency_image_never_uses_release_tag(self):
        source = Path(runner.__file__).read_text()
        self.assertIn('"ai-filter-isolation-cutover:"', source)
        self.assertNotIn('"my-ai-filter:', source)
        self.assertIn("prepared_image=image[\"Id\"]", source)
        self.assertIn("inspect_actual_runtime", source)


if __name__ == "__main__":
    unittest.main()


def test_only_owned_evidence_child_can_be_the_disk_fixture_mount(tmp_path):
    import os
    base = runner.base_runner()
    root = tmp_path.resolve() / "evidence"
    root.mkdir(mode=0o700)
    args = base.disk_fixture_arguments(root, True)
    assert args == ["--mount", f"type=bind,src={root}/disk-fixtures,dst=/tmp/cutover-fixtures"]
    assert (root / "disk-fixtures").stat().st_mode & 0o777 == 0o700
    assert base.disk_fixture_arguments(root, False) == []
    with pytest.raises(FileExistsError):
        base.disk_fixture_arguments(root, True)
    unsafe = tmp_path.resolve() / "public"
    unsafe.mkdir(mode=0o755)
    # The full gate intentionally uses umask 077; build the actual unsafe mode.
    unsafe.chmod(0o755)
    assert unsafe.stat().st_mode & 0o777 == 0o755
    with pytest.raises(ValueError):
        base.disk_fixture_arguments(unsafe, True)
    link = tmp_path.resolve() / "alias"
    link.symlink_to(root)
    with pytest.raises(ValueError):
        base.disk_fixture_arguments(link, True)
    assert os.getuid() == (root / "disk-fixtures").stat().st_uid


def test_actual_resource_inspect_requires_exact_private_disk_fixture_alias(tmp_path):
    from copy import deepcopy
    import os
    import pytest
    base = runner.base_runner()
    base.READONLY_MOUNTS = runner.MOUNTS
    root = tmp_path.resolve() / "evidence"
    root.mkdir(mode=0o700)
    base.disk_fixture_arguments(root, True)
    state = {"Image": "sha256:fixture", "Config": {"User": f"{os.getuid()}:{os.getgid()}"},
        "HostConfig": {"Memory": base.MEMORY, "MemorySwap": base.MEMORY, "PidsLimit": base.PIDS,
            "NanoCpus": 1000000000, "Tmpfs": base.TMPFS.copy(), "NetworkMode": "none", "ReadonlyRootfs": True,
            "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"]},
        "State": {"OOMKilled": False, "ExitCode": 0, "Running": False},
        "Mounts": [{"Type": "bind", "RW": False, "Destination": "/work/" + name} for name in base.READONLY_MOUNTS] + [
            {"Type": "bind", "RW": True, "Source": str(root), "Destination": "/evidence"},
            {"Type": "bind", "RW": True, "Source": str(root / "disk-fixtures"), "Destination": base.DISK_FIXTURE_TARGET}]}
    assert all(base.check_state(state, "sha256:fixture", disk_fixtures=True, evidence_root=root).values())
    for omit in (False, True):
        wrong = deepcopy(state)
        row = next(item for item in wrong["Mounts"] if item["Destination"] == "/work/pytest.ini")
        if omit:
            wrong["Mounts"].remove(row)
        else:
            row["RW"] = True
        with pytest.raises(ValueError):
            base.check_state(wrong, "sha256:fixture", disk_fixtures=True, evidence_root=root)
    for field, value in (("Source", str(root)), ("Source", "/tmp"), ("Destination", "/tmp"), ("RW", False), ("Type", "volume")):
        wrong = deepcopy(state)
        wrong["Mounts"][-1][field] = value
        with pytest.raises(ValueError):
            base.check_state(wrong, "sha256:fixture", disk_fixtures=True, evidence_root=root)
    for field in ("Memory", "MemorySwap", "PidsLimit", "NanoCpus", "Tmpfs"):
        wrong = deepcopy(state)
        wrong["HostConfig"][field] = None
        with pytest.raises(ValueError):
            base.check_state(wrong, "sha256:fixture", disk_fixtures=True, evidence_root=root)
    wrong = deepcopy(state)
    wrong["State"]["ExitCode"] = 1
    with pytest.raises(ValueError):
        base.check_state(wrong, "sha256:fixture", disk_fixtures=True, evidence_root=root)


def test_cutover_storage_retains_originals_in_place_without_sparse_file_copy():
    parsed = ast.parse(runner.CONTAINER_TEST)
    calls = [node for node in ast.walk(parsed) if isinstance(node, ast.Call)]
    assert not any(isinstance(node.func, ast.Attribute) and node.func.attr == "copytree" for node in calls)
    assert "fixture_mount.samefile('/evidence/disk-fixtures')" in runner.CONTAINER_TEST
    assert "retain_fixture_storage(fixtures" in runner.CONTAINER_TEST
    assert runner.CONTAINER_TEST.index("retain_fixture_storage(fixtures") < runner.CONTAINER_TEST.index("pytest.main(")
    assert "confirm_fixture_storage(fixtures" in runner.CONTAINER_TEST
    assert "disk_fixtures=True" in Path(runner.__file__).read_text()


def fixture_disk(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir(mode=0o700)
    disk = evidence / "disk-fixtures"
    disk.mkdir(mode=0o700)
    fixtures = disk / "cutover-synthetic-exact"
    fixtures.mkdir(mode=0o700)
    return fixtures, evidence


def test_v2_storage_is_new_private_synced_and_keeps_full_nodeid_mapping(tmp_path, monkeypatch):
    from _pytest.tmpdir import TempPathFactory
    evidence = tmp_path / "evidence"
    evidence.mkdir(mode=0o700)
    mount = evidence / "disk-fixtures"
    mount.mkdir(mode=0o700)
    synced, actual = [], os.fsync
    def sync(fd):
        synced.append(os.fstat(fd).st_ino)
        actual(fd)
    monkeypatch.setattr(runner.os, "fsync", sync)
    fixtures = runner.create_fixture_storage(mount)
    assert fixtures.name == "s" and stat.S_IMODE(fixtures.stat().st_mode) == 0o700
    assert synced == [fixtures.stat().st_ino, mount.stat().st_ino]
    value, digest = runner.retain_fixture_storage(fixtures, evidence)
    assert value["layout_version"] == 2 and value["evidence_relative_path"] == "disk-fixtures/s"
    summary = runner.NativeDiagnostics()
    nodeid = "tests/test_original.py::TestOriginal::test_long_original[参数]"
    summary.collection_verified, summary.collection_sha256 = True, hashlib.sha256(nodeid.encode()).hexdigest()
    owner = runner.NativeShortPaths(fixtures, summary)
    owner.bind_collection(SimpleNamespace(items=[SimpleNamespace(nodeid=nodeid)]))
    try:
        factory = TempPathFactory(fixtures / "p", 3, "all", lambda *args: None, _ispytest=True)
        path = owner.allocate(nodeid, factory)
        original = path / "original"
        original.write_bytes(b"full original")
        before = original.stat()
        owner.confirm()
        assert mapping_rows(owner)[1]["nodeid"] == nodeid and original.stat() == before
        runner.confirm_fixture_storage(fixtures, evidence, value, digest)
        assert original.read_bytes() == b"full original"
    finally:
        owner.close()
    assert "fixtures = create_fixture_storage(fixture_mount)" in runner.CONTAINER_TEST


@pytest.mark.parametrize("existing", ["directory", "file", "symlink", "dangling"])
def test_v2_creation_refuses_existing_objects_without_reuse_or_cleanup(tmp_path, existing):
    mount = tmp_path / "mount"
    mount.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    original = outside / "original"
    original.write_bytes(b"retain old evidence")
    child = mount / "s"
    if existing == "directory":
        child.mkdir(mode=0o700)
        (child / "original").write_bytes(b"retained directory")
    elif existing == "file":
        child.write_bytes(b"retained file")
    else:
        child.symlink_to(outside if existing == "symlink" else outside / "missing")
    before, outside_before = child.lstat(), original.stat()
    with pytest.raises(FileExistsError):
        runner.create_fixture_storage(mount)
    assert child.lstat() == before and original.stat() == outside_before
    assert original.read_bytes() == b"retain old evidence"


@pytest.mark.parametrize("phase", ["child", "parent"])
def test_v2_creation_sync_failure_preserves_new_root_and_refuses_retry(tmp_path, monkeypatch, phase):
    mount = tmp_path / "mount"
    mount.mkdir(mode=0o700)
    real_sync = os.fsync
    def fail(fd):
        is_parent = os.fstat(fd).st_ino == mount.stat().st_ino
        if is_parent == (phase == "parent"):
            raise OSError("synthetic storage sync failure")
        real_sync(fd)
    monkeypatch.setattr(runner.os, "fsync", fail)
    with pytest.raises(OSError, match="sync failure"):
        runner.create_fixture_storage(mount)
    before = (mount / "s").stat()
    with pytest.raises(FileExistsError):
        runner.create_fixture_storage(mount)
    assert (mount / "s").stat() == before


def test_v2_mount_replacement_does_not_create_in_foreign_directory(tmp_path, monkeypatch):
    mount, retained = tmp_path / "mount", tmp_path / "retained"
    mount.mkdir(mode=0o700)
    actual = os.mkdir
    def replace(name, mode=0o777, *, dir_fd=None):
        if name == "s" and dir_fd is not None:
            mount.rename(retained)
            actual(mount, mode=0o700)
            (mount / "foreign").write_bytes(b"unchanged")
        return actual(name, mode, dir_fd=dir_fd)
    monkeypatch.setattr(runner.os, "mkdir", replace)
    with pytest.raises(ValueError, match="changed"):
        runner.create_fixture_storage(mount)
    assert (retained / "s").is_dir() and sorted(p.name for p in mount.iterdir()) == ["foreign"]
    assert (mount / "foreign").read_bytes() == b"unchanged"


def test_mapping_is_durable_before_tests_and_final_is_separate(tmp_path, monkeypatch):
    fixtures, evidence = fixture_disk(tmp_path)
    original, synced = os.fsync, []
    def sync(fd):
        synced.append(os.fstat(fd).st_ino)
        original(fd)
    monkeypatch.setattr(runner.os, "fsync", sync)
    value, digest = runner.retain_fixture_storage(fixtures, evidence)
    raw = (evidence / "FIXTURE_STORAGE.json").read_bytes()
    assert len(synced) == 4  # both original records and their containing directory
    assert set(value) == {"container_path", "evidence_relative_path", "device", "inode", "retained_in_place", "root_tmpfs_bytes"}
    assert json.loads((evidence / "FIXTURE_STORAGE_INITIAL.json").read_bytes()) == {
        "phase": "initial", "mapping_sha256": digest, "test_completion_confirmed": False}
    assert not (evidence / "FIXTURE_STORAGE_FINAL.json").exists()
    runner.confirm_fixture_storage(fixtures, evidence, value, digest)
    assert (evidence / "FIXTURE_STORAGE.json").read_bytes() == raw
    final = json.loads((evidence / "FIXTURE_STORAGE_FINAL.json").read_bytes())
    assert final["identity_reconfirmed"] is True and final["test_completion_confirmed"] is False
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in evidence.glob("*.json"))
    with pytest.raises(FileExistsError):
        runner.retain_fixture_storage(fixtures, evidence)


@pytest.mark.parametrize("drift", ["mode", "directory", "mapping", "mapping_link"])
def test_mapping_drift_never_creates_final_confirmation(tmp_path, drift):
    fixtures, evidence = fixture_disk(tmp_path)
    value, digest = runner.retain_fixture_storage(fixtures, evidence)
    mapping = evidence / "FIXTURE_STORAGE.json"
    if drift == "mode":
        fixtures.chmod(0o755)
    elif drift == "directory":
        fixtures.rename(fixtures.with_name("retained-old"))
        fixtures.mkdir(mode=0o700)
    elif drift == "mapping":
        mapping.write_bytes(b"changed")
    else:
        mapping.rename(mapping.with_name("retained-mapping.json"))
        mapping.symlink_to(evidence / "retained-mapping.json")
    with pytest.raises((AssertionError, OSError)):
        runner.confirm_fixture_storage(fixtures, evidence, value, digest)
    assert not (evidence / "FIXTURE_STORAGE_FINAL.json").exists()


def test_initial_mapping_sync_failure_is_not_confirmed(tmp_path, monkeypatch):
    fixtures, evidence = fixture_disk(tmp_path)
    monkeypatch.setattr(runner.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("synthetic sync failure")))
    with pytest.raises(OSError, match="synthetic sync failure"):
        runner.retain_fixture_storage(fixtures, evidence)
    assert not (evidence / "FIXTURE_STORAGE_INITIAL.json").exists()
    assert not (evidence / "FIXTURE_STORAGE_FINAL.json").exists()


@pytest.mark.parametrize("unsafe", ["mode", "symlink", "wrong_mount"])
def test_initial_mapping_refuses_unverified_fixture_identity(tmp_path, unsafe):
    fixtures, evidence = fixture_disk(tmp_path)
    if unsafe == "mode":
        fixtures.chmod(0o755)
    elif unsafe == "symlink":
        old = fixtures.with_name("retained-original")
        fixtures.rename(old)
        fixtures.symlink_to(old, target_is_directory=True)
    else:
        other = tmp_path / fixtures.name
        other.mkdir(mode=0o700)
        fixtures = other
    with pytest.raises(AssertionError):
        runner.retain_fixture_storage(fixtures, evidence)
    assert not (evidence / "FIXTURE_STORAGE.json").exists()


def test_diagnostics_bound_phase_times_without_parameter_values(capsys):
    summary = runner.NativeDiagnostics()
    nodeid = "tests/test_synthetic.py::test_original[DO_NOT_PRINT_BODY_OR_TOKEN]"
    summary.pytest_runtest_logstart(nodeid, ())
    for phase in ("setup", "call", "teardown"):
        summary.pytest_runtest_logreport(SimpleNamespace(nodeid=nodeid, when=phase, duration=0.25,
                                                       passed=True, failed=False, skipped=False, outcome="passed"))
    summary.pytest_runtest_logfinish(nodeid, ())
    output = capsys.readouterr().out
    assert "DO_NOT_PRINT" not in output
    rows = [json.loads(line) for line in output.splitlines()]
    assert [row["native_test"] for row in rows] == ["start", "setup", "call", "teardown", "end"]
    assert all(row["function"] == "test_original" and row["file"] == "test_synthetic.py" for row in rows)
    assert [row["outcome"] for row in rows if "outcome" in row] == ["passed"] * 3
    assert summary.passed == 1 and summary.failed == summary.skipped == 0
    summary.started = 2000
    summary.pytest_runtest_logstart(nodeid, ())
    summary.pytest_runtest_logreport(SimpleNamespace(nodeid=nodeid, when="call", duration=0.25,
                                                   passed=True, failed=False, skipped=False, outcome="passed"))
    assert capsys.readouterr().out == "" and summary.passed == 2
    assert "'faulthandler_timeout=30'" in runner.CONTAINER_TEST
    assert 'command(DOCKER + ["start", "-a", name], output / "tests", 180)' in Path(runner.base_runner().__file__).read_text()


def test_real_nested_pytest_diagnostics_preserve_capture_and_json_stdout(tmp_path):
    path = tmp_path / "test_native_capture.py"
    path.write_text('''import json, os, pytest
@pytest.mark.parametrize("value", [1], ids=["DO_NOT_LOG_PRIVATE_PARAMETER"])
def test_capsys_json(capsys, value):
    assert capsys.readouterr().out == ""
    print(json.dumps({"value": value}))
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"value": 1}
    assert captured.err == ""

def test_capfd_stdout(capfd):
    assert capfd.readouterr().out == ""
    os.write(1, b"exact stdout\\n")
    assert capfd.readouterr().out == "exact stdout\\n"

@pytest.fixture
def setup_output(capsys):
    print("actual fixture setup")

def test_setup_capture(capsys, setup_output):
    assert capsys.readouterr().out == "actual fixture setup\\n"
''')
    code = ("import pytest,sys; from scripts.verify_cutover_completion_native import NativeDiagnostics; "
            "sys.exit(pytest.main(['-q','-o','addopts=','-p','no:cacheprovider',sys.argv[1]], plugins=[NativeDiagnostics()]))")
    result = subprocess.run([sys.executable, "-B", "-c", code, str(path)], cwd=ROOT,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 passed" in result.stdout
    assert "DO_NOT_LOG_PRIVATE_PARAMETER" not in result.stdout + result.stderr
    phases = [json.loads(line[line.index("{"):])["native_test"] for line in result.stdout.splitlines()
              if '"native_test":' in line]
    assert phases == ["start", "setup", "call", "teardown", "end"] * 3


@pytest.mark.parametrize("outcome", ["passed", "failed", "setup_failed"])
def test_real_nested_pytest_clock_patches_do_not_break_or_hide_reports(tmp_path, outcome):
    path = tmp_path / "test_native_clock.py"
    path.write_text("""import time, pytest
@pytest.fixture
def exhausted_clock(monkeypatch):
    values = iter([0, 0, 2])
    monkeypatch.setattr(time, 'monotonic', lambda: next(values))
    assert [time.monotonic() for _ in range(3)] == [0, 0, 2]
    if OUTCOME == 'setup_failed':
        raise RuntimeError('synthetic setup failure')
def test_original(exhausted_clock):
    assert OUTCOME != 'failed', 'synthetic assertion failure'
""".replace("OUTCOME", repr(outcome)))
    code = ("import pytest,sys,json; from scripts.verify_cutover_completion_native import NativeDiagnostics; "
            "s=NativeDiagnostics(); r=pytest.main(['-q','-o','addopts=','-p','no:cacheprovider',sys.argv[1]],plugins=[s]); "
            "print(json.dumps({'complete':s.complete(),'passed':s.passed,'failed':s.failed,'finished':s.finished}));sys.exit(r)")
    result = subprocess.run([sys.executable, "-B", "-c", code, str(path)], cwd=ROOT,
                            capture_output=True, text=True, timeout=20)
    assert "INTERNALERROR" not in result.stdout + result.stderr
    assert "StopIteration" not in result.stdout + result.stderr
    value = json.loads(result.stdout.splitlines()[-1])
    assert value == {"complete": outcome == "passed", "passed": int(outcome == "passed"),
                     "failed": int(outcome != "passed"), "finished": 1}
    assert result.returncode == int(outcome != "passed")
    reports = [json.loads(line[line.index("{"):]) for line in result.stdout.splitlines() if '"native_test":' in line]
    assert all(row["elapsed"] >= 0 for row in reports)
    phase = "setup" if outcome == "setup_failed" else "call"
    assert [row["outcome"] for row in reports if row["native_test"] == phase] == ["passed" if outcome == "passed" else "failed"]


def native_mount_projection(root, mounts):
    """Only the explicit read-only mount view, without the caller's Git tree."""
    root.mkdir(mode=0o700)
    for name in mounts:
        source, target = ROOT / name, root / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(source, target)
    assert not (root / ".git").exists()
    return root


@pytest.mark.parametrize("missing", [None, "Dockerfile", "requirements-prod.txt", "start.sh"])
def test_image_source_test_works_in_only_native_mounts_and_each_root_input_is_required(tmp_path, monkeypatch, missing):
    import test_production_admission_image_sources as image_sources
    mounts = tuple(name for name in runner.MOUNTS if name != missing)
    projection = native_mount_projection(tmp_path / "projected", mounts)
    monkeypatch.setattr(image_sources, "ROOT", projection)
    image = tmp_path / "image"
    image.mkdir(mode=0o700)
    if missing is None:
        image_sources.test_runtime_controller_hash_matches_from_docker_copy_layout(image)
    else:
        with pytest.raises(FileNotFoundError) as error:
            image_sources.test_runtime_controller_hash_matches_from_docker_copy_layout(image)
        assert Path(error.value.filename) == projection / missing


def check_dependency_image_git(source):
    assert re.findall(r"\b(git(?:-man)?)=([^\s\\]+)", source) == [
        ("git", "1:2.47.3-0+deb13u1"), ("git-man", "1:2.47.3-0+deb13u1")]
    assert 'test "$(git --version)" = "git version 2.47.3"' in source
    assert "--no-install-recommends" in source


def check_dependency_image_postgres(source, probe):
    assert "COPY requirements-prod.txt requirements.txt requirements-ops.txt /dependencies/" in source
    assert "-r /dependencies/requirements.txt -r /dependencies/requirements-ops.txt" in source
    tree = ast.parse(probe)
    imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert "psycopg" in imports
    assert "psycopg.__version__ == '3.3.11' and psycopg.pq.__impl__ == 'binary'" in probe
    assert probe.index("psycopg.__version__") < probe.index("pytest.main(")


@pytest.mark.parametrize("drift", [None, "copy", "install", "import", "version", "implementation"])
def test_disposable_native_image_installs_and_checks_actual_pinned_postgres_driver(drift):
    source = (ROOT / "ops/isolation/Dockerfile.cutover-completion").read_text()
    probe = runner.CONTAINER_TEST
    if drift == "copy":
        source = source.replace("requirements.txt requirements-ops.txt /dependencies/", "requirements.txt /dependencies/")
    elif drift == "install":
        source = source.replace(" -r /dependencies/requirements-ops.txt", "")
    elif drift == "import":
        probe = probe.replace(", pytest, psycopg", ", pytest")
    elif drift == "version":
        probe = probe.replace("psycopg.__version__ == '3.3.11'", "True")
    elif drift == "implementation":
        probe = probe.replace("psycopg.pq.__impl__ == 'binary'", "True")
    if drift is None:
        check_dependency_image_postgres(source, probe)
    else:
        with pytest.raises(AssertionError):
            check_dependency_image_postgres(source, probe)


@pytest.mark.parametrize("drift", [None, "git", "git-man", "version_check"])
def test_dependency_image_requires_exact_git_pins_and_native_smoke_before_pytest(drift):
    source = (ROOT / "ops/isolation/Dockerfile.cutover-completion").read_text()
    if drift is None:
        check_dependency_image_git(source)
    else:
        changed = (source.replace('test "$(git --version)" = "git version 2.47.3"', "true")
                   if drift == "version_check" else source.replace(drift + "=1:2.47.3-0+deb13u1", drift))
        with pytest.raises(AssertionError):
            check_dependency_image_git(changed)
    assert runner.CONTAINER_TEST.index("verify_git_fixture(fixtures") < runner.CONTAINER_TEST.index("pytest.main(")


def test_git_dependency_smoke_makes_real_private_commit_without_user_config(tmp_path, monkeypatch):
    fixtures, evidence = fixture_disk(tmp_path)
    invoke, calls = subprocess.run, []
    def command(arguments, **options):
        calls.append((arguments, options))
        # Only the version transport differs on the developer host. The actual
        # native helper runs the pinned binary; init/add/commit/status are real.
        if arguments[-1] == "--version":
            return SimpleNamespace(stdout="git version 2.47.3\n")
        return invoke(arguments, **options)
    monkeypatch.setattr(runner.subprocess, "run", command)
    runner.verify_git_fixture(fixtures, evidence)
    record = json.loads((evidence / "GIT_DEPENDENCY.json").read_text())
    assert record["init_add_commit_status_passed"] and record["remote_operations"] is False
    assert (fixtures / "git-dependency-smoke/.git/HEAD").is_file()
    assert len(calls) == 5
    for arguments, options in calls:
        assert arguments[:3] == ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
        assert options["check"] is True and options["timeout"] == 3
        assert options["env"] == {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(fixtures / "git-dependency-smoke"),
                                  "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


@pytest.mark.parametrize("failure", ["missing", "version", "commit", "dirty"])
def test_git_dependency_failure_has_no_success_record(tmp_path, monkeypatch, failure):
    fixtures, evidence = fixture_disk(tmp_path)
    def command(arguments, **options):
        if failure == "missing":
            raise FileNotFoundError("synthetic git absent")
        if arguments[-1] == "--version":
            return SimpleNamespace(stdout="git version " + ("other" if failure == "version" else "2.47.3"))
        if "commit" in arguments and failure == "commit":
            raise subprocess.CalledProcessError(1, arguments)
        return SimpleNamespace(stdout=" M fixture.txt" if "status" in arguments and failure == "dirty" else "")
    monkeypatch.setattr(runner.subprocess, "run", command)
    with pytest.raises((FileNotFoundError, ValueError, subprocess.CalledProcessError)):
        runner.verify_git_fixture(fixtures, evidence)
    assert not (evidence / "GIT_DEPENDENCY.json").exists()


def test_fixed_partition_keeps_every_file_once_and_programs_bind_collection():
    from collections import Counter
    runner.validate_groups()
    assert [(name, len(files)) for name, files in runner.TEST_GROUPS] == [
        ("foundation", 22), ("activation", 18), ("adapters", 34)]
    assert "tests/test_production_sender_bootstrap_direct131.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_production_sender_bootstrap_direct131.py" not in dict(runner.TEST_GROUPS)["adapters"]
    assert "tests/test_production_legacy_takeover.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_production_legacy_takeover.py" not in dict(runner.TEST_GROUPS)["adapters"]
    assert "tests/test_release_gate_node.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_release_gate_node.py" not in dict(runner.TEST_GROUPS)["adapters"]
    assert "tests/test_retained_gateway_socket_diagnostics.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_retained_gateway_socket_diagnostics.py" not in dict(runner.TEST_GROUPS)["adapters"]
    assert "tests/test_retained_gateway_configuration.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_retained_gateway_configuration.py" not in dict(runner.TEST_GROUPS)["adapters"]
    assert "tests/test_production_sender_bootstrap_host_native.py" in dict(runner.TEST_GROUPS)["activation"]
    assert "tests/test_production_sender_bootstrap_host_native.py" not in dict(runner.TEST_GROUPS)["adapters"]
    selected = []
    for name, files in runner.TEST_GROUPS:
        program = runner.native_test_program(name)
        actual = [node.value for node in ast.walk(ast.parse(program)) if isinstance(node, ast.Constant)
                  and isinstance(node.value, str) and node.value.startswith("tests/")]
        assert Counter(actual) == Counter(files)
        assert "collection_verified" in program and "collection_sha256" in program
        assert "NativeDiagnostics(frozen_test_files)" in program
        assert "not summary.skipped" in program
        selected.extend(actual)
    assert Counter(selected) == Counter(runner.TESTS)
    with pytest.raises(ValueError, match="unknown"):
        runner.native_test_program("custom")


EVIDENCE_ROOTS = ("cutover-completion", "production-startup", "production-startup-source")


def workflow_parent(tmp_path):
    root = tmp_path / "runner-temp"
    root.mkdir(mode=0o700)
    return root


def test_only_explicitly_skipped_sources_receive_non_success_context(tmp_path):
    root = workflow_parent(tmp_path)
    original = root / "cutover-completion"
    original.mkdir(mode=0o700)
    failure = original / "FAILURE.json"
    failure.write_bytes(b'{"status":"failed","original":true}')
    before = failure.stat(), failure.read_bytes()
    result = runner.prepare_unstarted_evidence_roots(root, {
        "storage": "failure", "startup": "skipped", "activation": "skipped"})
    assert result["status"] == "skipped_stage_context_only"
    assert result["execution_proof"] is False and result["stage_passed"] is False
    assert (failure.stat(), failure.read_bytes()) == before
    assert not (original / "NOT_STARTED.json").exists()
    for name in EVIDENCE_ROOTS[1:]:
        path = root / name / "NOT_STARTED.json"
        marker = json.loads(path.read_bytes())
        assert marker["status"] == "not_started" and marker["source"] == name
        assert marker["execution_proof"] is False and marker["stage_passed"] is False
        assert set(marker["step_outcomes"].values()) == {"skipped"}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_all_skipped_missing_sources_are_context_only_and_existing_sources_never_change(tmp_path):
    root = workflow_parent(tmp_path)
    outcomes = dict.fromkeys(("storage", "startup", "activation"), "skipped")
    first = runner.prepare_unstarted_evidence_roots(root, outcomes)
    assert set(first["sources"].values()) == {"not_started_recorded"}
    before = {name: ((root / name / "NOT_STARTED.json").stat(),
                     (root / name / "NOT_STARTED.json").read_bytes()) for name in EVIDENCE_ROOTS}
    second = runner.prepare_unstarted_evidence_roots(root, outcomes)
    assert set(second["sources"].values()) == {"existing_originals_unmodified"}
    assert {name: ((root / name / "NOT_STARTED.json").stat(),
                   (root / name / "NOT_STARTED.json").read_bytes()) for name in EVIDENCE_ROOTS} == before
    assert sorted(path.name for path in root.iterdir()) == sorted(EVIDENCE_ROOTS)


@pytest.mark.parametrize("stage", ["storage", "startup", "activation"])
@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled"])
def test_missing_source_after_non_skipped_stage_blocks_before_any_creation(tmp_path, stage, outcome):
    root = workflow_parent(tmp_path)
    outcomes = dict.fromkeys(("storage", "startup", "activation"), "skipped")
    outcomes[stage] = outcome
    with pytest.raises(ValueError, match="missing after non-skipped"):
        runner.prepare_unstarted_evidence_roots(root, outcomes)
    assert not list(root.iterdir())


@pytest.mark.parametrize("outcomes", [
    {"storage": "unknown", "startup": "skipped", "activation": "skipped"},
    {"storage": "skipped", "startup": "skipped"},
    {"storage": "skipped", "startup": "skipped", "activation": "skipped", "extra": "skipped"},
    {"storage": False, "startup": "skipped", "activation": "skipped"}, [],
])
def test_missing_or_unknown_step_outcomes_never_create_context(tmp_path, outcomes):
    root = workflow_parent(tmp_path)
    with pytest.raises(ValueError, match="exact known"):
        runner.prepare_unstarted_evidence_roots(root, outcomes)
    assert not list(root.iterdir())


@pytest.mark.parametrize("unsafe", ["symlink", "file", "public-directory"])
def test_existing_unsafe_root_is_not_replaced_or_followed(tmp_path, unsafe):
    root = workflow_parent(tmp_path)
    path = root / "production-startup"
    if unsafe == "symlink":
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        path.symlink_to(target, target_is_directory=True)
    elif unsafe == "file":
        path.write_bytes(b"original")
    else:
        path.mkdir(mode=0o755)
        path.chmod(0o755)
        assert stat.S_IMODE(path.stat().st_mode) == 0o755
    before = path.lstat()
    with pytest.raises(ValueError, match="existing workflow evidence source is unsafe"):
        runner.prepare_unstarted_evidence_roots(root, dict.fromkeys(("storage", "startup", "activation"), "skipped"))
    assert path.lstat() == before
    assert not (root / "cutover-completion").exists()


def test_evidence_parent_symlink_and_writable_mode_are_refused(tmp_path):
    root = workflow_parent(tmp_path)
    link = tmp_path / "alias"
    link.symlink_to(root, target_is_directory=True)
    outcomes = dict.fromkeys(("storage", "startup", "activation"), "skipped")
    with pytest.raises(ValueError, match="exact workflow evidence parent"):
        runner.prepare_unstarted_evidence_roots(link, outcomes)
    root.chmod(0o777)
    with pytest.raises(ValueError, match="private workflow evidence parent"):
        runner.prepare_unstarted_evidence_roots(root, outcomes)
    assert not list(root.iterdir())


def test_archive_can_preserve_not_started_context_without_marking_native_stage_passed(tmp_path):
    from scripts import prepare_synthetic_evidence as evidence
    root = workflow_parent(tmp_path)
    failed = root / "cutover-completion"
    failed.mkdir(mode=0o700)
    (failed / "FAILURE.json").write_bytes(b'{"status":"failed"}')
    runner.prepare_unstarted_evidence_roots(root, {
        "storage": "failure", "startup": "skipped", "activation": "skipped"})
    (root / "production-startup-postgres").mkdir(mode=0o700)
    sources = {name: root / name for name in (*EVIDENCE_ROOTS, "production-startup-postgres")}
    report = evidence.prepare(sources, root / "upload")
    assert report["complete"] is True and not report["errors"]
    assert json.loads((root / "upload/files/cutover-completion/FAILURE.json").read_bytes())["status"] == "failed"
    marker = json.loads((root / "upload/files/production-startup/NOT_STARTED.json").read_bytes())
    assert marker["status"] == "not_started" and marker["stage_passed"] is False
    assert not (root / "upload/files/production-startup/RESULT.json").exists()
    # A separate missing source remains a collector STOP; no directory inference.
    report = evidence.prepare({"production-startup": root / "missing"}, root / "stop-upload")
    assert report["complete"] is False and (root / "stop-upload/STOP.json").is_file()
    assert not (root / "stop-upload/COMPLETE.json").exists()
    assert evidence.MAX_METADATA == 8 * 1024**2
    assert evidence.NATIVE_GROUPS == ("native", "native-foundation", "native-activation", "native-adapters")


def test_actual_collection_fits_three_original_case_budgets_without_nodeid_loss(tmp_path):
    """Collect the same fixed files; do not execute their cases or any native work."""
    report = tmp_path / "collection.json"
    code = '''
import collections,json,sys
from pathlib import Path
sys.path[:0]=[sys.argv[1],sys.argv[1]+'/scripts']
import pytest
from scripts import verify_cutover_completion_native as runner
class Collector:
 def pytest_collection_finish(self,session):
  original=[item.nodeid for item in session.items]
  grouped={name:[item.nodeid for item in session.items if item.nodeid.split('::')[0] in files]
           for name,files in runner.TEST_GROUPS}
  actual=[nodeid for group in grouped.values() for nodeid in group]
  value={'original_count':len(original),'unique_count':len(set(original)),
         'same_nodeid_counter':collections.Counter(original)==collections.Counter(actual),
         'files':sorted({item.nodeid.split('::')[0] for item in session.items}),
         'groups':{name:len(items) for name,items in grouped.items()}}
  target=Path(sys.argv[2]);target.write_text(json.dumps(value));target.chmod(0o600)
raise SystemExit(pytest.main(['--collect-only','-q','-o','addopts=','-p','no:cacheprovider',
                            *runner.TESTS],plugins=[Collector()]))
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(ROOT), str(report)],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    actual = json.loads(report.read_bytes())
    assert actual["original_count"] == actual["unique_count"] > 0
    assert actual["same_nodeid_counter"] is True and actual["files"] == sorted(runner.TESTS)
    assert set(actual["groups"]) == {"foundation", "activation", "adapters"}
    assert all(0 < count <= runner.NativeShortPaths.MAX_CASES == 2000 for count in actual["groups"].values())
    assert sum(actual["groups"].values()) == actual["original_count"]
    assert runner.NativeShortPaths.MAX_BYTES == 1024 * 1024


@pytest.mark.parametrize("drift", ["missing", "duplicate", "name", "empty"])
def test_partition_drift_stops_before_any_docker_or_build(monkeypatch, tmp_path, drift):
    groups = list(runner.TEST_GROUPS)
    name, files = groups[0]
    if drift == "missing":
        groups[0] = name, files[1:]
    elif drift == "duplicate":
        groups[0] = name, files + (files[0],)
    elif drift == "name":
        groups[0] = "custom", files
    else:
        groups[0] = name, ()
    monkeypatch.setattr(runner, "TEST_GROUPS", tuple(groups))
    with patch.object(runner, "base_runner") as docker:
        with pytest.raises(ValueError, match="fixed native groups"):
            runner.run(ROOT, tmp_path / "evidence")
        docker.assert_not_called()


def test_actual_collection_is_hashed_without_parameter_disclosure(monkeypatch, tmp_path, capsys):
    import hashlib
    monkeypatch.chdir(tmp_path)
    item = SimpleNamespace(path=tmp_path / "tests/test_fixed.py", nodeid="tests/test_fixed.py::test_one[PRIVATE_BODY]")
    summary = runner.NativeDiagnostics(("tests/test_fixed.py",))
    summary.pytest_collection_finish(SimpleNamespace(items=[item]))
    assert summary.collection_verified and summary.collected == 1
    assert summary.collection_sha256 == hashlib.sha256(item.nodeid.encode()).hexdigest()
    assert capsys.readouterr().out == ""
    with pytest.raises(ValueError, match="actual native collection"):
        runner.NativeDiagnostics(("tests/test_other.py",)).pytest_collection_finish(SimpleNamespace(items=[item]))
    summary = runner.NativeDiagnostics(("tests/test_fixed.py",))
    with pytest.raises(ValueError, match="actual native collection"):
        summary.pytest_collection_finish(SimpleNamespace(items=[]))
    assert not summary.collection_verified


@pytest.mark.parametrize("drift", [None, "collection_verified", "collected", "passed", "started", "finished", "failed", "skipped"])
def test_native_success_requires_every_collected_case_to_finish(drift):
    summary = runner.NativeDiagnostics()
    summary.collection_verified = True
    summary.collected = summary.passed = summary.started = summary.finished = 30
    if drift == "collection_verified":
        summary.collection_verified = False
    elif drift in {"failed", "skipped"}:
        setattr(summary, drift, 1)
    elif drift:
        setattr(summary, drift, 29)
    assert summary.complete() is (drift is None)
    assert "summary.complete()" in runner.CONTAINER_TEST


@pytest.mark.parametrize("outcome", ["passed", "failed", "skipped"])
@pytest.mark.parametrize("family", ["fixture", "unittest"])
def test_real_subtests_are_counted_separately_and_never_hide_failure(tmp_path, outcome, family):
    path = tmp_path / "test_native_subtests.py"
    action = {"passed": "assert True", "failed": "assert False", "skipped": "pytest.skip('synthetic skip')"}[outcome]
    if family == "fixture":
        source = ("import pytest\ndef test_two_subtests(subtests):\n"
                  "    with subtests.test(case=1):\n        assert True\n"
                  "    with subtests.test(case=2):\n        " + action + "\n")
    else:
        action = action.replace("pytest.skip", "self.skipTest")
        source = ("import unittest\nclass TestNative(unittest.TestCase):\n"
                  "    def test_two_subtests(self):\n"
                  "        with self.subTest(case=1):\n            assert True\n"
                  "        with self.subTest(case=2):\n            " + action + "\n")
    path.write_text(source)
    code = ("import pytest,sys,json; from scripts.verify_cutover_completion_native import NativeDiagnostics; "
            "s=NativeDiagnostics(); r=pytest.main(['-q','-o','addopts=','-p','no:cacheprovider',sys.argv[1]], plugins=[s]); "
            "print(json.dumps({'complete':s.complete(),'collected':s.collected,'started':s.started,'finished':s.finished,"
            "'passed':s.passed,'subtests_passed':s.subtests_passed,'failed':s.failed,'skipped':s.skipped,"
            "'subtests_failed':s.subtests_failed,'subtests_skipped':s.subtests_skipped})); sys.exit(r)")
    result = subprocess.run([sys.executable, "-B", "-c", code, str(path)], cwd=ROOT,
                            capture_output=True, text=True, timeout=20)
    value = json.loads(result.stdout.splitlines()[-1])
    assert value["collected"] == value["started"] == value["finished"] == 1
    assert value["passed"] in ({0, 1} if outcome == "failed" else {1})
    assert value["subtests_passed"] == (2 if outcome == "passed" else 1)
    assert value["subtests_failed"] == int(outcome == "failed")
    assert value["failed"] >= int(outcome == "failed")
    assert value["subtests_skipped"] == value["skipped"] == int(outcome == "skipped")
    assert value["complete"] is (outcome == "passed")
    assert result.returncode == int(outcome == "failed")


@pytest.mark.parametrize("failed_group", [None, "foundation", "activation", "adapters"])
def test_all_groups_required_and_first_failure_stops_later_stages(monkeypatch, tmp_path, failed_group):
    calls, saved = [], []
    def invoke(_repo, output, **kwargs):
        name = output.name.removeprefix("native-")
        calls.append(name)
        assert kwargs["prepared_image"] == "sha256:synthetic" and kwargs["disk_fixtures"] is True
        assert kwargs["container_test"] == runner.native_test_program(name)
        if name == failed_group:
            raise ValueError("original synthetic group failure")
    base = SimpleNamespace(DOCKER=["docker"], MEMORY=768 * 1024**2, PIDS=256, run=invoke,
        save=lambda path, value: saved.append((path.name, value)),
        checked=lambda *_args, **_kwargs: '[{"Id":"sha256:synthetic"}]')
    monkeypatch.setattr(runner.platform, "system", lambda: "Linux")
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runner, "base_runner", lambda: base)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *_args, **_kwargs: b"")
    monkeypatch.setattr(runner, "inspect_actual_runtime", lambda *_args: calls.append("runtime"))
    if failed_group is None:
        runner.run(ROOT, tmp_path / "evidence")
        assert calls == ["foundation", "activation", "adapters", "runtime"]
        assert saved[-1][0] == "GROUPS_RESULT.json"
    else:
        with pytest.raises(ValueError, match="original synthetic group failure"):
            runner.run(ROOT, tmp_path / "evidence")
        names = [name for name, _files in runner.TEST_GROUPS]
        assert calls == names[:names.index(failed_group) + 1]
        assert not any(name == "GROUPS_RESULT.json" for name, _value in saved)
    policy = next(value for name, value in saved if name == "TEST_GROUPS.json")
    assert policy["per_group_seconds"] == 180 and policy["memory"] == 768 * 1024**2 and policy["pids"] == 256
    source = next(value for name, value in saved if name == "SOURCE.json")
    required = ("scripts/run-release-gate.sh", "scripts/check-shell-syntax.sh", "pytest.ini")
    assert runner.SOURCE_SUPPORT_FILES == required
    for path in required:
        assert source["source_sha256"][path] == hashlib.sha256((ROOT / path).read_bytes()).hexdigest()


def short_path_case(tmp_path, nodeids):
    from _pytest.tmpdir import TempPathFactory
    fixtures = tmp_path / "retained"
    fixtures.mkdir(mode=0o700)
    summary = runner.NativeDiagnostics()
    summary.collection_verified = True
    summary.collection_sha256 = hashlib.sha256("\n".join(nodeids).encode()).hexdigest()
    owner = runner.NativeShortPaths(fixtures, summary)
    owner.bind_collection(SimpleNamespace(items=[SimpleNamespace(nodeid=name) for name in nodeids]))
    factory = TempPathFactory(fixtures / "p", 3, "all", lambda *args: None, _ispytest=True)
    return owner, factory


def mapping_rows(owner):
    raw = owner.path.read_bytes()
    previous, rows = b"", []
    for line in raw.splitlines(keepends=True):
        row = json.loads(line)
        assert line.endswith(b"\n") and row["previous_sha256"] == hashlib.sha256(previous).hexdigest()
        rows.append(row)
        previous += line
    assert previous == raw
    return rows


def test_short_paths_concurrent_cases_are_private_and_keep_full_nodeids(tmp_path):
    names = [f"nested/test_same.py::Class{i}::test_same[参数{i}]" for i in range(12)]
    owner, factory = short_path_case(tmp_path, names)
    try:
        with ThreadPoolExecutor(max_workers=6) as workers:
            paths = list(workers.map(lambda name: owner.allocate(name, factory), names))
        assert len(set(paths)) == len(names)
        assert len({path.stat().st_ino for path in paths}) == len(names)
        for index, path in enumerate(paths):
            assert re.fullmatch(r"t[0-9]+", path.name) and stat.S_IMODE(path.stat().st_mode) == 0o700
            (path / "original.txt").write_text(str(index))
        rows = mapping_rows(owner)
        assert set(row["nodeid"] for row in rows[1:]) == set(names)
        assert [row["sequence"] for row in rows[1:]] == list(range(len(names)))
        assert owner.path.stat().st_nlink == 1 and stat.S_IMODE(owner.path.stat().st_mode) == 0o600
        links = [path for path in owner.base.iterdir() if path.is_symlink()]
        assert len(links) == 1 and links[0].name == "tcurrent"
        assert os.readlink(links[0]) in {str(path) for path in paths}
        digest = owner.confirm()
        assert digest == hashlib.sha256(owner.path.read_bytes()).hexdigest()
        assert [int((path / "original.txt").read_text()) for path in paths] == list(range(len(names)))
    finally:
        owner.close()


@pytest.mark.parametrize("phase", ["short_write", "file_sync", "base_sync", "parent_sync"])
def test_mapping_failure_preserves_partial_and_never_reuses_or_cleans(tmp_path, monkeypatch, phase):
    owner, factory = short_path_case(tmp_path, ["first", "second"])
    try:
        first = owner.allocate("first", factory)
        original = first / "original.bin"
        original.write_bytes(b"retained original")
        old_mapping = owner.path.read_bytes()
        real_write, real_sync = os.write, os.fsync

        def write(fd, data):
            if phase == "short_write" and fd == owner.fd:
                return real_write(fd, data[:-1])
            return real_write(fd, data)

        def sync(fd):
            info = os.fstat(fd)
            target = {"file_sync": owner.map_identity, "base_sync": owner.base_identity,
                      "parent_sync": owner.root_identity}.get(phase)
            if target and (info.st_dev, info.st_ino) == (target["dev"], target["ino"]):
                raise OSError("injected mapping sync failure")
            return real_sync(fd)

        monkeypatch.setattr(runner.os, "write", write)
        monkeypatch.setattr(runner.os, "fsync", sync)
        with pytest.raises(OSError):
            owner.allocate("second", factory)
        assert owner.failed and original.read_bytes() == b"retained original"
        assert owner.path.read_bytes().startswith(old_mapping)
        assert len([p for p in owner.base.iterdir() if p.is_dir() and not p.is_symlink()]) == 2
        with pytest.raises(ValueError, match="stopped"):
            owner.allocate("second", factory)
        with pytest.raises(ValueError, match="incomplete or stopped"):
            owner.confirm()
        assert not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
    finally:
        owner.close()


@pytest.mark.parametrize("drift", ["tail", "replace", "symlink", "hardlink", "case_symlink", "base_symlink"])
def test_short_mapping_drift_is_rejected_without_following_or_removing_originals(tmp_path, drift):
    owner, factory = short_path_case(tmp_path, ["first", "second"])
    try:
        path = owner.allocate("first", factory)
        (path / "original").write_bytes(b"unchanged")
        outside = tmp_path / "outside"
        outside.mkdir(mode=0o700)
        (outside / "sentinel").write_bytes(b"outside")
        if drift == "tail":
            with owner.path.open("ab") as stream:
                stream.write(b'{"broken"')
        elif drift in {"replace", "symlink"}:
            retained = owner.path.with_suffix(".original")
            owner.path.rename(retained)
            if drift == "replace":
                owner.path.write_bytes(retained.read_bytes())
                owner.path.chmod(0o600)
            else:
                owner.path.symlink_to(outside / "sentinel")
        elif drift == "hardlink":
            os.link(owner.path, owner.path.with_suffix(".second-link"))
        elif drift == "case_symlink":
            path.rename(path.with_name("retained-original"))
            path.symlink_to(outside, target_is_directory=True)
        else:
            owner.base.rename(owner.base.with_name("retained-base"))
            owner.base.symlink_to(outside, target_is_directory=True)
        if drift == "case_symlink":
            owner.allocate("second", factory)
            with pytest.raises(ValueError, match="unsafe"):
                owner.confirm()
        else:
            with pytest.raises(ValueError):
                owner.allocate("second", factory)
        assert (outside / "sentinel").read_bytes() == b"outside"
        assert sorted(p.name for p in outside.iterdir()) == ["sentinel"]
        assert not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
    finally:
        owner.close()


def test_short_paths_reject_reinitialization_and_initial_symlink_without_cleanup(tmp_path):
    owner, factory = short_path_case(tmp_path, ["first"])
    try:
        path = owner.allocate("first", factory)
        (path / "original").write_text("kept")
        with pytest.raises(ValueError, match="new retained base"):
            runner.NativeShortPaths(owner.fixtures, owner.summary)
        link = tmp_path / "link"
        link.symlink_to(owner.fixtures, target_is_directory=True)
        with pytest.raises(ValueError, match="unsafe"):
            runner.NativeShortPaths(link, owner.summary)
        assert (path / "original").read_text() == "kept"
    finally:
        owner.close()


def test_short_mapping_budgets_fail_without_granting_a_case(tmp_path):
    owner, factory = short_path_case(tmp_path, ["first"])
    try:
        owner.MAX_BYTES = 1
        with pytest.raises(ValueError, match="byte bound"):
            owner.allocate("first", factory)
        assert not owner.used and owner.path.read_bytes() == b""
        assert not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
        with pytest.raises(ValueError, match="collection is invalid"):
            owner.bind_collection(SimpleNamespace(items=[SimpleNamespace(nodeid=str(i)) for i in range(2001)]))
    finally:
        owner.close()


def short_plugin_subprocess(tmp_path, *, fail_mapping=False, failing_test=False, source=None):
    test = tmp_path / "test_same.py"
    test.write_text(source or "import pytest\nclass TestOne:\n"
                    " @pytest.mark.parametrize('value', [1, 2])\n"
                    " def test_same(self, tmp_path, value):\n"
                    "  (tmp_path / 'original').write_text(str(value))\n"
                    f"  assert {not failing_test!r}\n"
                    "class TestTwo:\n def test_same(self, tmp_path):\n"
                    "  (tmp_path / 'original').write_text('third')\n")
    fixtures = tmp_path / "retained"
    fixtures.mkdir(mode=0o700)
    code = """import json,os,pathlib,sys,pytest
sys.path.insert(0,sys.argv[1])
from scripts.verify_cutover_completion_native import NativeDiagnostics, NativeShortPaths, native_short_path_plugin
root=pathlib.Path(sys.argv[2]); os.chdir(root.parent)
s=NativeDiagnostics(('test_same.py',)); owner=NativeShortPaths(root,s)
if sys.argv[3]=='fail': owner.MAX_BYTES=1
try:
 result=pytest.main(['-q','-o','addopts=','-p','no:cacheprovider','--rootdir='+str(root.parent),
                    '--basetemp='+str(root/'p'),'test_same.py'],
                   plugins=[s,native_short_path_plugin(owner)])
 if result == 0: owner.confirm()
 print(json.dumps({'result':result,'allocated':len(owner.used),'complete':s.complete()}))
finally: owner.close()
sys.exit(result)
"""
    return subprocess.run([sys.executable, "-I", "-B", "-c", code, str(ROOT), str(fixtures),
                           "fail" if fail_mapping else "pass"], cwd=tmp_path, text=True,
                          capture_output=True, timeout=15), fixtures


@pytest.mark.parametrize("failure", [None, "mapping", "test"])
def test_real_nested_pytest_short_path_plugin_keeps_originals_and_stops_on_mapping_failure(tmp_path, failure):
    result, fixtures = short_plugin_subprocess(tmp_path, fail_mapping=failure == "mapping", failing_test=failure == "test")
    assert result.returncode == (0 if failure is None else 1), result.stdout + result.stderr
    rows = [json.loads(line) for line in (fixtures / "TMP_PATH_MAP.jsonl").read_bytes().splitlines()]
    if failure == "mapping":
        assert "native temporary mapping STOP" in result.stdout + result.stderr
        assert not rows and not list((fixtures / "p").rglob("original"))
        assert not (fixtures / "TMP_PATH_MAP_FINAL.json").exists()
    else:
        assert len(rows) == 4 and len({row["relative_path"] for row in rows[1:]}) == 3
        assert {row["nodeid"] for row in rows[1:]} == {
            "test_same.py::TestOne::test_same[1]", "test_same.py::TestOne::test_same[2]", "test_same.py::TestTwo::test_same"}
        assert sorted(p.read_text() for p in (fixtures / "p").rglob("original")) == ["1", "2", "third"]
        assert (fixtures / "TMP_PATH_MAP_FINAL.json").exists() == (failure is None)


def test_short_plugin_is_native_only_and_preserves_standard_factory_and_fixed_suite():
    source = Path(runner.__file__).read_text()
    assert 'path = factory.mktemp("t")' in source
    assert 'plugins=[summary, native_short_path_plugin(short_paths)]' in runner.CONTAINER_TEST
    assert len(runner.TESTS) == 74 and sum(len(files) for _, files in runner.TEST_GROUPS) == 74
    assert '--basetemp=' in runner.CONTAINER_TEST and 'short_paths.confirm()' in runner.CONTAINER_TEST
    assert 'native_short_path_plugin' not in (ROOT / "tests/conftest.py").read_text()
    assert 'mktemp("runtime-image-input")' in (ROOT / "tests/test_production_admission_image_sources.py").read_text()


def test_real_mixed_pytest_collection_does_not_create_unrequested_or_skipped_directories(tmp_path):
    source = """import unittest,pytest
def test_plain(): pass
class TestUnit(unittest.TestCase):
 def test_unit(self): self.assertTrue(True)
def test_dynamic(request):
 path=request.getfixturevalue('tmp_path'); (path/'original').write_text('dynamic')
@pytest.mark.skip(reason='synthetic skip is still not native success')
def test_skipped(tmp_path): assert False
"""
    result, fixtures = short_plugin_subprocess(tmp_path, source=source)
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [json.loads(line) for line in (fixtures / "TMP_PATH_MAP.jsonl").read_bytes().splitlines()]
    assert len(rows) == 2 and rows[0]["collection_count"] == 4
    assert rows[1]["nodeid"] == "test_same.py::test_dynamic"
    final = json.loads((fixtures / "TMP_PATH_MAP_FINAL.json").read_text())
    assert final["collection_count"] == 4 and final["allocated_case_count"] == 1
    assert '"complete": false' in result.stdout
    assert "not summary.skipped" in runner.CONTAINER_TEST and "summary.complete()" in runner.CONTAINER_TEST
    assert len([p for p in (fixtures / "p").iterdir() if p.is_dir() and not p.is_symlink()]) == 1


def test_real_collection_without_tmp_path_has_zero_allocations_and_no_data_directory(tmp_path):
    result, fixtures = short_plugin_subprocess(tmp_path, source="def test_plain(): pass\n")
    assert result.returncode == 0, result.stdout + result.stderr
    final = json.loads((fixtures / "TMP_PATH_MAP_FINAL.json").read_text())
    assert final["collection_count"] == 1 and final["allocated_case_count"] == 0
    assert not (fixtures / "p").exists()


def test_second_mapping_owner_and_external_lock_refuse_before_new_directory(tmp_path):
    import fcntl
    owner, factory = short_path_case(tmp_path, ["first", "second"])
    try:
        # Even before the first case, another factory cannot reset the original base.
        with pytest.raises(ValueError, match="new retained base"):
            runner.NativeShortPaths(owner.fixtures, owner.summary)
        first = owner.allocate("first", factory)
        original = owner.path.read_bytes()
        fd = os.open(owner.path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                owner.allocate("second", factory)
            assert owner.path.read_bytes() == original and first.exists()
            assert not (owner.base / "t1").exists()
        finally:
            os.close(fd)
    finally:
        owner.close()


def test_mapping_parent_rename_race_never_creates_or_changes_foreign_files(tmp_path, monkeypatch):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir(mode=0o700)
    original = tmp_path / "retained-original"
    real_open = os.open

    def replace_parent(path, flags, mode=0o777, *, dir_fd=None):
        if path == "TMP_PATH_MAP.jsonl" and dir_fd is not None:
            fixtures.rename(original)
            fixtures.mkdir(mode=0o700)
            (fixtures / "foreign").write_bytes(b"never touched")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(runner.os, "open", replace_parent)
    with pytest.raises(ValueError, match="root changed"):
        runner.NativeShortPaths(fixtures, runner.NativeDiagnostics())
    assert sorted(p.name for p in fixtures.iterdir()) == ["foreign"]
    assert (fixtures / "foreign").read_bytes() == b"never touched"
    assert stat.S_IMODE(fixtures.stat().st_mode) == 0o700
    assert (original / "TMP_PATH_MAP.jsonl").read_bytes() == b""


def test_actual_short_mapping_and_originals_are_included_in_unchanged_collector_budget(tmp_path, monkeypatch):
    from scripts import prepare_synthetic_evidence as evidence
    owner, factory = short_path_case(tmp_path, ["nested::same[one]", "nested::same[two]"])
    try:
        paths = [owner.allocate(name, factory) for name in owner.collection]
        for index, path in enumerate(paths):
            (path / "original").write_bytes(bytes([index]))
        owner.confirm()
        before = {str(p.relative_to(owner.fixtures)): (p.lstat().st_ino, p.lstat().st_mode, p.lstat().st_size)
                  for p in owner.fixtures.rglob("*")}
        actual_open = os.open

        def no_link_open(path, flags, *args, **kwargs):
            assert Path(path).name != "tcurrent", "internal alias is metadata only"
            return actual_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(evidence.os, "open", no_link_open)
        result = evidence.prepare({"synthetic": owner.fixtures}, tmp_path / "upload")
        assert result["complete"] and not result["errors"]
        assert len(result["files"]) == 4 and len(result["links"]) == 1
        assert result["links"][0]["target_read"] is False
        copied = tmp_path / "upload/files/synthetic"
        assert (copied / "TMP_PATH_MAP.jsonl").read_bytes() == owner.path.read_bytes()
        assert (copied / "TMP_PATH_MAP_FINAL.json").is_file()
        assert before == {str(p.relative_to(owner.fixtures)): (p.lstat().st_ino, p.lstat().st_mode, p.lstat().st_size)
                          for p in owner.fixtures.rglob("*")}
    finally:
        owner.close()


def test_final_mapping_rejects_an_actual_allocation_missing_from_memory(tmp_path):
    owner, factory = short_path_case(tmp_path, ["first"])
    try:
        path = owner.allocate("first", factory)
        owner.used.clear()
        with pytest.raises(ValueError, match="allocation count differs"):
            owner.confirm()
        assert path.is_dir() and not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
    finally:
        owner.close()


@pytest.mark.parametrize("existing", ["directory", "file", "symlink", "dangling"])
def test_unbound_factory_never_deletes_a_base_created_after_owner_constructor(tmp_path, monkeypatch, existing):
    owner, factory = short_path_case(tmp_path, ["first"])
    target = tmp_path / "outside-original"
    target.mkdir(mode=0o700)
    original = target / "original.bin"
    original.write_bytes(b"preserve exact original")
    if existing == "directory":
        owner.base.mkdir(mode=0o700)
        original = owner.base / "original.bin"
        original.write_bytes(b"preserve exact original")
    elif existing == "file":
        owner.base.write_bytes(b"preserve exact base file")
    else:
        owner.base.symlink_to(target if existing == "symlink" else target / "absent", target_is_directory=True)
    before = owner.base.lstat()
    original_before = original.stat()

    def forbidden_getbasetemp():
        pytest.fail("unbound factory must not enter pytest's deleting getbasetemp")

    monkeypatch.setattr(factory, "getbasetemp", forbidden_getbasetemp)
    try:
        assert factory._basetemp is None
        with pytest.raises(ValueError, match="unbound native factory"):
            owner.allocate("first", factory)
        assert owner.failed and factory._basetemp is None and not owner.used
        assert owner.base.lstat() == before and original.stat() == original_before
        assert original.read_bytes() == b"preserve exact original"
        assert owner.path.read_bytes() == b"" and not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
        with pytest.raises(ValueError, match="stopped"):
            owner.allocate("first", factory)
    finally:
        owner.close()


@pytest.mark.parametrize("change", ["reset", "uncached_replacement", "cached_replacement"])
def test_bound_factory_reset_or_replacement_cannot_delete_already_used_originals(tmp_path, monkeypatch, change):
    from _pytest.tmpdir import TempPathFactory
    owner, factory = short_path_case(tmp_path, ["first", "second"])
    try:
        first = owner.allocate("first", factory)
        original = first / "original.bin"
        original.write_bytes(b"retained original")
        before, mapping = original.stat(), owner.path.read_bytes()
        if change == "reset":
            factory._basetemp = None
            expected = "unbound native factory"
        else:
            factory = TempPathFactory(owner.base, 3, "all", lambda *args: None,
                                      basetemp=owner.base if change == "cached_replacement" else None, _ispytest=True)
            expected = "factory instance changed"

        def forbidden_getbasetemp():
            pytest.fail("reset/replacement factory must never remove the existing base")

        monkeypatch.setattr(factory, "getbasetemp", forbidden_getbasetemp)
        with pytest.raises(ValueError, match=expected):
            owner.allocate("second", factory)
        assert owner.failed and original.stat() == before and original.read_bytes() == b"retained original"
        assert owner.path.read_bytes() == mapping and not (owner.base / "t1").exists()
    finally:
        owner.close()


@pytest.mark.parametrize("alias_kind", ["given", "cached", "missing_cached"])
def test_actual_factory_alias_or_missing_cache_refuses_before_any_original_mutation(tmp_path, alias_kind):
    from _pytest.tmpdir import TempPathFactory
    owner, factory = short_path_case(tmp_path, ["first"])
    try:
        factory.getbasetemp()
        original = owner.base / "original.bin"
        original.write_bytes(b"retained original")
        alias = tmp_path / "base-alias"
        alias.symlink_to(owner.base, target_is_directory=True)
        if alias_kind == "given":
            factory = TempPathFactory(alias, 3, "all", lambda *args: None, _ispytest=True)
        elif alias_kind == "cached":
            factory = TempPathFactory(owner.base, 3, "all", lambda *args: None, basetemp=alias, _ispytest=True)
        else:
            retained = owner.base.with_name("retained-original-base")
            owner.base.rename(retained)
            original = retained / "original.bin"
        before = original.stat()
        with pytest.raises(ValueError, match="factory base or type|cached base"):
            owner.allocate("first", factory)
        assert owner.failed and original.stat() == before and original.read_bytes() == b"retained original"
        assert owner.path.read_bytes() == b"" and not owner.used
        if alias_kind == "missing_cached":
            assert not owner.base.exists()
    finally:
        owner.close()


def test_real_module_fixture_cached_factory_keeps_its_originals_and_standard_paths(tmp_path):
    source = """import pytest
@pytest.fixture(scope='module')
def module_original(tmp_path_factory):
 root=tmp_path_factory.mktemp('module-original')
 (root/'original').write_text('module original')
 return root
def test_first(module_original, tmp_path):
 assert (module_original/'original').read_text()=='module original'
 (tmp_path/'original').write_text('first')
def test_second(module_original, tmp_path):
 assert (module_original/'original').read_text()=='module original'
 (tmp_path/'original').write_text('second')
"""
    result, fixtures = short_plugin_subprocess(tmp_path, source=source)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (fixtures / "p/module-original0/original").read_text() == "module original"
    assert (fixtures / "p/t0/original").read_text() == "first"
    assert (fixtures / "p/t1/original").read_text() == "second"
    final = json.loads((fixtures / "TMP_PATH_MAP_FINAL.json").read_text())
    assert final["collection_count"] == final["allocated_case_count"] == 2


def test_real_constructor_to_unbound_fixture_gap_stops_pytest_without_deleting_original(tmp_path):
    source = """import pathlib,pytest
@pytest.fixture(scope='session',autouse=True)
def late_original(request):
 root=request.config._tmp_path_factory._given_basetemp
 root.mkdir(mode=0o700)
 (root/'original.bin').write_bytes(b'late original retained')
def test_first(tmp_path):
 raise AssertionError('must stop before this body')
def test_second():
 pathlib.Path('should-not-run').write_text('unexpected')
"""
    result, fixtures = short_plugin_subprocess(tmp_path, source=source)
    assert result.returncode == 1 and "native temporary mapping STOP" in result.stdout + result.stderr
    assert (fixtures / "p/original.bin").read_bytes() == b"late original retained"
    assert not (fixtures / "p/t0").exists() and not (tmp_path / "should-not-run").exists()
    assert (fixtures / "TMP_PATH_MAP.jsonl").read_bytes() == b""
    assert not (fixtures / "TMP_PATH_MAP_FINAL.json").exists()


@pytest.mark.parametrize("missing", ["scripts/run-release-gate.sh", "scripts/check-shell-syntax.sh", "pytest.ini"])
def test_node_gate_support_hashing_refuses_missing_file_before_native_build(monkeypatch, tmp_path, missing):
    repo = tmp_path / "small-repo"
    repo.mkdir()
    fixed = {"Dockerfile", "requirements.txt", "requirements-prod.txt", "requirements-ops.txt",
             "ops/isolation/Dockerfile.cutover-completion", ".github/workflows/cutover-completion.yml",
             *runner.TESTS, *runner.SOURCE_SUPPORT_FILES}
    for name in fixed - {missing}:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic-source-binding")
    (repo / "ops/miniflux").mkdir(parents=True)
    calls = []
    base = SimpleNamespace(DOCKER=["docker"], checked=lambda *_args: calls.append("build"))
    monkeypatch.setattr(runner.platform, "system", lambda: "Linux")
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runner, "base_runner", lambda: base)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *_args, **_kwargs: b"")
    with pytest.raises(FileNotFoundError) as error:
        runner.run(repo, tmp_path / "evidence")
    assert Path(error.value.filename) == repo / missing
    assert calls == []


def test_node_gate_required_ini_is_a_single_readonly_root_mount():
    assert runner.MOUNTS.count("pytest.ini") == 1
    assert runner.MOUNTS.count("scripts") == 1
    assert not any(path in runner.MOUNTS for path in runner.SOURCE_SUPPORT_FILES[:2])
    assert runner.SOURCE_SUPPORT_FILES == ("scripts/run-release-gate.sh", "scripts/check-shell-syntax.sh", "pytest.ini")


def test_gate_node_partition_cannot_omit_or_duplicate_the_new_whole_file(monkeypatch):
    groups = dict(runner.TEST_GROUPS)
    node = "tests/test_release_gate_node.py"
    without = groups["activation"][:-1]
    assert groups["activation"][-1] == node
    for activation, adapters in [(without, groups["adapters"]),
                                 (groups["activation"], groups["adapters"] + (node,))]:
        monkeypatch.setattr(runner, "TEST_GROUPS", (("foundation", groups["foundation"]),
                            ("activation", activation), ("adapters", adapters)))
        with pytest.raises(ValueError, match="omit or duplicate"):
            runner.validate_groups()


@pytest.mark.parametrize("drift", ["missing", "duplicate"])
def test_gateway_configuration_repartition_cannot_omit_or_duplicate_whole_file(monkeypatch, drift):
    groups = dict(runner.TEST_GROUPS)
    moved = "tests/test_retained_gateway_configuration.py"
    if drift == "missing":
        groups["activation"] = tuple(path for path in groups["activation"] if path != moved)
    else:
        groups["adapters"] += (moved,)
    monkeypatch.setattr(runner, "TEST_GROUPS", tuple(groups.items()))
    with pytest.raises(ValueError, match="omit or duplicate"):
        runner.validate_groups()


@pytest.mark.parametrize("count,accepted", [(0, False), (2000, True), (2001, False)])
def test_repartition_keeps_original_case_budget_boundary(tmp_path, count, accepted):
    owner, _factory = short_path_case(tmp_path, ["initial"])
    try:
        assert owner.MAX_CASES == 2000
        collection = SimpleNamespace(items=[SimpleNamespace(nodeid=f"case-{i}") for i in range(count)])
        if accepted:
            owner.bind_collection(collection)
            assert len(owner.collection) == count
        else:
            with pytest.raises(ValueError, match="collection is invalid"):
                owner.bind_collection(collection)
        assert not owner.used and owner.path.read_bytes() == b""
        assert not (owner.fixtures / "TMP_PATH_MAP_FINAL.json").exists()
    finally:
        owner.close()
