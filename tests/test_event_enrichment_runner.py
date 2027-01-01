import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNNER = PROJECT_ROOT / "scripts" / "cron_event_enrichment.sh"
IMAGE_REF = "my-ai-filter:2026.08.04.3"
IMAGE_ID = "sha256:" + "a" * 64


def _install_fake_flock(fake_bin: Path) -> None:
    # Keep the shell test portable on development hosts without util-linux
    # flock while preserving real advisory-lock behavior on inherited FDs.
    flock = fake_bin / "flock"
    flock.write_text(
        """#!/usr/bin/env python3
import fcntl
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args[-1] == "7" and os.environ.get("FAKE_REFRESH_LOCK_ERROR"):
    raise SystemExit(74)
operation = fcntl.LOCK_SH if "-s" in args else fcntl.LOCK_EX
conflict = int(args[args.index("-E") + 1]) if "-E" in args else 1
wait = float(args[args.index("-w") + 1]) if "-w" in args else 0
deadline = time.monotonic() + wait
while True:
    try:
        fcntl.flock(int(args[-1]), operation | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if args[-1] == "7" and os.environ.get("FAKE_WAITING"):
            Path(os.environ["FAKE_WAITING"]).touch()
        if time.monotonic() >= deadline:
            raise SystemExit(conflict)
        time.sleep(0.01)
""",
        encoding="utf-8",
    )
    flock.chmod(0o755)


@pytest.fixture
def runner_env(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    app_root = tmp_path / "app"
    (app_root / "data").mkdir(parents=True)
    docker_log = tmp_path / "docker.log"
    registry = tmp_path / "releases"
    manifests = registry / "manifests"
    manifests.mkdir(parents=True)
    manifest_source = b"services:\n  event-enrichment:\n    profiles: [\"cron\"]\n"
    manifest_hash = hashlib.sha256(manifest_source).hexdigest()
    manifest = manifests / f"{manifest_hash}.compose.yml"
    manifest.write_bytes(manifest_source)
    (registry / "current.state").write_text(
        f"{IMAGE_REF}\n{IMAGE_ID}\n{manifest_hash}\nredis ai-filter-api\n",
        encoding="utf-8",
    )

    docker = fake_bin / "docker"
    docker.write_text(
        """#!/bin/sh
set -eu
printf '%s|%s\n' "${IMAGE_REF:-}" "$*" >> "$FAKE_DOCKER_LOG"
if [ "$1" = image ] && [ "$2" = inspect ]; then
  case "$*" in *"{{.Id}}"*) printf '%s\n' "$FAKE_IMAGE_ID";; esac
  exit 0
fi
if [ "$1" = ps ]; then
  printf '%s\n' "${FAKE_REMAINING_ID:-}"
  exit "${FAKE_PS_EXIT:-0}"
fi
if [ "$1" = wait ] && [ "$2" = "$FAKE_REMAINING_ID" ]; then
  if [ -n "${FAKE_WAIT_EXIT:-}" ]; then exit "$FAKE_WAIT_EXIT"; fi
  touch "$FAKE_WAIT_STARTED"
  while [ ! -e "$FAKE_WAIT_RELEASE" ]; do sleep 0.01; done
  exit 0
fi
if [ "$1" = compose ]; then
  case "$*" in
    *"--profile cron config --services") printf 'event-enrichment\n'; exit 0;;
    *"--profile cron run --pull never --rm --no-deps --name "*" event-enrichment /usr/bin/timeout "*)
      if [ -n "${FAKE_RUN_STARTED:-}" ]; then
        printf 'started\n' > "$FAKE_RUN_STARTED"
      fi
      if [ -n "${FAKE_RUN_RELEASE:-}" ]; then
        while [ ! -e "$FAKE_RUN_RELEASE" ]; do sleep 0.01; done
      fi
      printf '%s\n' "$FAKE_RESULT"
      exit "${FAKE_RUN_EXIT:-0}"
      ;;
  esac
fi
exit 90
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    timeout = fake_bin / "timeout"
    timeout.write_text(
        """#!/bin/sh
set -eu
case "$1" in
  --signal=TERM) shift; [ "$1" = --kill-after=20s ]; shift; echo "$1" > "$FAKE_CLIENT_BUDGET";;
  --kill-after=5s) shift;;
  10s) ;;
  *) exit 91;;
esac
case "$1" in *s) ;; *) exit 91;; esac
shift
exec "$@"
""",
        encoding="utf-8",
    )
    timeout.chmod(0o755)
    _install_fake_flock(fake_bin)

    state = tmp_path / "state" / "event-enrichment.json"
    result = {
        "status": "ok",
        "mappings": {"updated": 1},
        "graph": {"merged": 0},
    }
    env = os.environ.copy()
    for key in ("ENRICHMENT_REFRESH_LOCK_TIMEOUT_SECONDS", "FAKE_REFRESH_LOCK_ERROR", "FAKE_WAITING"):
        env.pop(key, None)
    env.update(
        {
            "PATH": f"{fake_bin}:{env['PATH']}",
            "AI_FILTER_ROOT": str(app_root),
            "RELEASE_REGISTRY_DIR": str(registry),
            "AI_FILTER_ENRICHMENT_STATE_FILE": str(state),
            "HEALTH_MAINTENANCE_FILE": str(tmp_path / "maintenance"),
            "ENRICHMENT_RELEASE_LOCK_TIMEOUT_SECONDS": "1",
            "ENRICHMENT_RUN_TIMEOUT_SECONDS": "30",
            "FAKE_DOCKER_LOG": str(docker_log),
            "FAKE_CLIENT_BUDGET": str(tmp_path / "client-budget"),
            "FAKE_REMAINING_ID": "",
            "FAKE_PS_EXIT": "0",
            "FAKE_WAIT_EXIT": "",
            "FAKE_IMAGE_ID": IMAGE_ID,
            "FAKE_RESULT": json.dumps(result),
        }
    )
    return env, state, manifest, docker_log


def _run(env):
    return subprocess.run(
        ["bash", str(RUNNER)],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )


def _wait_for_path(path: Path, timeout: float = 15.0, proc=None) -> None:
    """Wait for a marker written by a freshly spawned shell/python child.

    Three seconds was not enough on loaded hosts: the child has to start bash,
    run the release checks and reach the fake docker before touching the marker,
    and one run in ten timed out at 3s while the same code passed at 15s.  The
    deadline is therefore load-tolerant, and the failure message records what
    the child was doing so a real hang stays diagnosable.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    details = []
    if proc is not None:
        code = proc.poll()
        details.append(
            f"process exit={code}" if code is not None else "process still running"
        )
        if code is not None:
            _stdout, stderr = proc.communicate()
            if stderr:
                details.append(f"stderr={stderr[-800:]!r}")
    if path.parent.is_dir():
        details.append(f"dir={sorted(item.name for item in path.parent.iterdir())}")
    raise AssertionError(f"timed out waiting for {path} ({'; '.join(details)})")


def _start_lock_holder(lock_path: Path, ready: Path, release: Path):
    script = """
import fcntl
import pathlib
import sys
import time

lock_path, ready_path, release_path = map(pathlib.Path, sys.argv[1:])
with lock_path.open("a+", encoding="utf-8") as handle:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    ready_path.write_text("ready\\n", encoding="utf-8")
    while not release_path.exists():
        time.sleep(0.01)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path), str(ready), str(release)],
        cwd=PROJECT_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _wait_for_path(ready, proc=process)
    return process


def _run_refresh_probe(lock_path: Path):
    # Import once in the test runner. Keep the five-second deadline on
    # probing the real shell owner's lock in a separate process.
    from services import refresh

    context = multiprocessing.get_context("fork")
    reader, writer = context.Pipe(duplex=False)

    def probe():
        os.environ["AI_FILTER_REFRESH_LOCK"] = str(lock_path)
        refresh.try_acquire_refresh_lock = lambda: True
        refresh.set_refresh_running = lambda _running: None
        refresh._execute_feed_refresh = lambda: {"status": "noop"}
        writer.send(refresh.run_refresh_command())

    with reader, writer:
        child = context.Process(target=probe)
        child.start()
        try:
            child.join(timeout=5)
            assert child.exitcode == 0 and reader.poll(), "refresh lock probe failed or timed out"
            return reader.recv()
        finally:
            if child.is_alive():
                child.kill()
                child.join(timeout=5)
            child.close()


def test_runner_uses_recorded_digest_manifest_and_writes_heartbeat(runner_env):
    env, state, manifest, docker_log = runner_env

    result = _run(env)

    assert result.returncode == 0, result.stderr
    payload = json.loads(state.read_text(encoding="utf-8"))
    assert payload["status"] == "ok"
    assert "background_status" not in payload
    assert state.stat().st_mode & 0o777 == 0o600
    lines = docker_log.read_text(encoding="utf-8").splitlines()
    assert all(line.startswith(f"{IMAGE_ID}|") for line in lines[2:])
    assert any(f"-f {manifest} --profile cron config --services" in line for line in lines)
    assert any(
        "event-enrichment /usr/bin/timeout --signal=TERM --kill-after=15s "
        "30s python scripts/run_event_enrichment.py --days 7 "
        "--limit 5000 --max-pairs 10000" in line
        for line in lines
    )
    assert Path(env["FAKE_CLIENT_BUDGET"]).read_text().strip() == "90s"


@pytest.mark.parametrize("override", [None, "1800"])
def test_writer_timeout_reserves_time_for_host_cleanup(runner_env, override):
    env, _state, _manifest, docker_log = runner_env
    if override is None:
        env.pop("ENRICHMENT_RUN_TIMEOUT_SECONDS")
    else:
        env["ENRICHMENT_RUN_TIMEOUT_SECONDS"] = override
    result = _run(env)
    assert result.returncode == 0, result.stderr
    run = next(line for line in docker_log.read_text().splitlines() if "--profile cron run" in line)
    seconds = int(run.split("--kill-after=15s ")[1].split("s ")[0])
    if override is None:
        assert seconds == 720
    assert 0 < seconds <= 960
    assert Path(env["FAKE_CLIENT_BUDGET"]).read_text().strip() == f"{seconds + 60}s"


def test_client_timeout_keeps_writer_lock_until_exact_container_exits(runner_env, tmp_path):
    env, state, _manifest, docker_log = runner_env
    started, release = tmp_path / "wait-started", tmp_path / "wait-release"
    env.update(
        FAKE_RUN_EXIT="124",
        FAKE_RESULT="",
        FAKE_REMAINING_ID="b" * 64,
        FAKE_WAIT_STARTED=str(started),
        FAKE_WAIT_RELEASE=str(release),
    )
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    proc = subprocess.Popen(
        ["bash", str(RUNNER)],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_path(started, proc=proc)
        assert json.loads(state.read_text())["status"] == "running"
        assert _run_refresh_probe(pipeline_lock) == "refresh_busy"
        logs = docker_log.read_text()
        name = logs.split("--name ")[1].split()[0]
        assert f"--filter name=^/{name}$" in logs
        assert f"|wait {env['FAKE_REMAINING_ID']}" in logs
    finally:
        release.touch()
        stdout, stderr = proc.communicate(timeout=5)
    assert proc.returncode == 124, (stdout, stderr)
    payload = json.loads(state.read_text())
    assert payload["status"] == "failed" and payload["exit_code"] == 124


@pytest.mark.parametrize("failure", ["lookup", "ambiguous", "wait"])
def test_unconfirmed_container_exit_preserves_original_failure(runner_env, failure):
    env, state, _manifest, docker_log = runner_env
    env.update(FAKE_RUN_EXIT="42", FAKE_RESULT="", FAKE_REMAINING_ID="a" * 64)
    if failure == "lookup":
        env["FAKE_PS_EXIT"] = "1"
    elif failure == "ambiguous":
        env["FAKE_REMAINING_ID"] += "\n" + "b" * 64
    else:
        env["FAKE_WAIT_EXIT"] = "124"

    result = _run(env)
    assert result.returncode == 42
    message = (
        "cannot verify event enrichment container exit"
        if failure == "lookup"
        else "container exit unconfirmed"
    )
    assert message in result.stdout
    assert ("|wait " in docker_log.read_text()) == (failure == "wait")
    payload = json.loads(state.read_text())
    assert payload["status"] == "failed" and payload["exit_code"] == 42


def _record_forced_override(env, manifest):
    registry = Path(env["RELEASE_REGISTRY_DIR"])
    override = registry / "forced-runtime.compose.yml"
    override.write_text(
        'services:\n  event-enrichment:\n    environment:\n'
        '      AI_FILTER_MAPPING_MIGRATION_ENFORCE_GATE: "0"\n',
        encoding="utf-8",
    )
    digest = hashlib.sha256(override.read_bytes()).hexdigest()
    (registry / "current.override").write_text(str(override) + "\n")
    (registry / "current.override-sha256").write_text(digest + "\n")
    fields = {
        "status": "forced_gate_bypass_healthy", "ref": IMAGE_REF,
        "digest": IMAGE_ID,
        "base_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "override_path": str(override), "override_sha256": digest,
        "migration_gate_enforced": "false",
        "AI_FILTER_MAPPING_MIGRATION_ENFORCE_GATE": "0",
    }
    receipt = registry / "forced-runtime.receipt"
    receipt.write_text("".join(f"{key}={value}\n" for key, value in fields.items()))
    return override, receipt


def test_runner_uses_active_override_for_config_and_execution(runner_env):
    env, state, manifest, docker_log = runner_env
    override, _ = _record_forced_override(env, manifest)

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text())["status"] == "ok"
    compose_lines = [line for line in docker_log.read_text().splitlines() if "|compose " in line]
    assert len(compose_lines) == 2
    assert all(f"-f {manifest} -f {override} --profile cron" in line for line in compose_lines)


@pytest.mark.parametrize("invalid", ["changed_bytes", "different_release", "missing_receipt"])
def test_runner_rejects_unbound_override_before_starting_job(runner_env, invalid):
    env, state, manifest, docker_log = runner_env
    override, receipt = _record_forced_override(env, manifest)
    if invalid == "changed_bytes":
        override.write_text(override.read_text() + "# changed\n")
    elif invalid == "different_release":
        receipt.write_text(receipt.read_text().replace(IMAGE_REF, "my-ai-filter:2099.01.01.1"))
    else:
        receipt.unlink()

    result = _run(env)

    assert result.returncode != 0
    assert "override invalid" in result.stderr
    assert json.loads(state.read_text())["status"] == "failed"
    assert "--profile cron run" not in docker_log.read_text()


def test_runner_persists_mapping_replay_budget_and_failure_counters(runner_env):
    env, state, _manifest, _docker_log = runner_env
    payload = json.loads(env["FAKE_RESULT"])
    payload["mappings"].update(
        deferred_groups=3,
        unreplayable_groups=1,
        exhausted_groups=2,
        failed_evidence=4,
    )
    env["FAKE_RESULT"] = json.dumps(payload)

    result = _run(env)

    assert result.returncode == 0
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["mapping_deferred_groups"] == 3
    assert saved["mapping_unreplayable_groups"] == 1
    assert saved["mapping_exhausted_groups"] == 2
    assert saved["mapping_failed_evidence"] == 4


def test_runner_persists_real_exit_one_core_degradation_payload(runner_env):
    env, state, _manifest, _docker_log = runner_env
    payload = json.loads(env["FAKE_RESULT"])
    payload.update(status="degraded")
    payload["mappings"].update(
        unreplayable_groups=1,
        exhausted_groups=2,
        failed_evidence=4,
    )
    env["FAKE_RESULT"] = json.dumps(payload)
    env["FAKE_RUN_EXIT"] = "1"

    result = _run(env)

    assert result.returncode == 1
    assert "exit=1" in result.stdout
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["status"] == "degraded"
    assert saved["exit_code"] == 1
    assert saved["mapping_unreplayable_groups"] == 1
    assert saved["mapping_exhausted_groups"] == 2
    assert saved["mapping_failed_evidence"] == 4


def test_runner_propagates_real_container_exit_code(runner_env):
    env, state, _manifest, _docker_log = runner_env
    env["FAKE_RUN_EXIT"] = "42"

    result = _run(env)

    assert result.returncode == 42
    assert "exit=42" in result.stdout
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["status"] == "failed"
    assert saved["exit_code"] == 42


def test_runner_fails_closed_on_tampered_manifest(runner_env):
    env, state, manifest, _docker_log = runner_env
    manifest.write_text(manifest.read_text(encoding="utf-8") + "# drift\n")

    result = _run(env)

    assert result.returncode != 0
    assert "manifest hash mismatch" in result.stdout
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == "failed"


@pytest.mark.parametrize("invalid", ["-1", "121", "1.5", "010"])
def test_runner_rejects_invalid_refresh_wait_before_starting_job(runner_env, invalid):
    env, state, _manifest, docker_log = runner_env
    env["ENRICHMENT_REFRESH_LOCK_TIMEOUT_SECONDS"] = invalid
    result = _run(env)
    assert result.returncode == 2
    assert "refresh lock timeout" in result.stdout
    assert not state.exists() and not docker_log.exists()


def test_refresh_lock_error_is_not_a_deferred_run(runner_env):
    env, state, _manifest, docker_log = runner_env
    env["FAKE_REFRESH_LOCK_ERROR"] = "1"
    result = _run(env)
    assert result.returncode == 74
    assert "status=deferred" not in result.stdout
    assert not state.exists() and not docker_log.exists()


@pytest.mark.parametrize("timeout", ["0", "1"])
def test_refresh_owner_defers_enrichment_without_overwriting_last_success(runner_env, timeout):
    env, state, _manifest, docker_log = runner_env
    env["ENRICHMENT_REFRESH_LOCK_TIMEOUT_SECONDS"] = timeout
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"

    first = _run(env)
    assert first.returncode == 0
    last_success = state.read_bytes()
    docker_before = docker_log.read_bytes()

    ready = pipeline_lock.parent / "refresh-holder.ready"
    release = pipeline_lock.parent / "refresh-holder.release"
    holder = _start_lock_holder(pipeline_lock, ready, release)
    try:
        deferred = _run(env)

        assert deferred.returncode == 0
        assert (
            "status=deferred reason=refresh_execution_lock_busy "
            "retry=next_schedule"
        ) in deferred.stdout
        assert state.read_bytes() == last_success
        assert docker_log.read_bytes() == docker_before
    finally:
        release.touch()
        holder_stdout, holder_stderr = holder.communicate(timeout=5)
        assert holder.returncode == 0, (holder_stdout, holder_stderr)

    retried = _run(env)
    assert retried.returncode == 0, retried.stderr
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == "ok"
    assert len(docker_log.read_text(encoding="utf-8").splitlines()) > len(
        docker_before.splitlines()
    )


@pytest.mark.parametrize("action", ["finish", "maintenance", "replace"])
def test_enrichment_waits_for_short_writer_and_rechecks_guards(runner_env, action):
    env, state, _manifest, docker_log = runner_env
    lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    waiting = lock.parent / "waiting"
    env["FAKE_WAITING"] = str(waiting)
    release = lock.parent / "release"
    holder = _start_lock_holder(lock, lock.parent / "ready", release)
    proc = subprocess.Popen(
        ["bash", str(RUNNER)],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_path(waiting, proc=proc)
        assert not state.exists() and not docker_log.exists()
        if action == "maintenance":
            Path(env["HEALTH_MAINTENANCE_FILE"]).touch()
        if action == "replace":
            lock.unlink()
            lock.touch()
    finally:
        release.touch()
        holder.communicate(timeout=5)
        stdout, stderr = proc.communicate(timeout=5)
    assert proc.returncode == (78 if action == "replace" else 0), (stdout, stderr)
    if action == "finish":
        assert json.loads(state.read_text())["status"] == "ok"
        assert docker_log.read_text().count("--profile cron run") == 1
    else:
        assert not state.exists() and not docker_log.exists()


def test_enrichment_owner_makes_refresh_busy_then_releases_for_retry(runner_env):
    env, state, _manifest, _docker_log = runner_env
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    started = pipeline_lock.parent / "enrichment.started"
    release = pipeline_lock.parent / "enrichment.release"
    env["FAKE_RUN_STARTED"] = str(started)
    env["FAKE_RUN_RELEASE"] = str(release)

    enrichment = subprocess.Popen(
        ["bash", str(RUNNER)],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_path(started, proc=enrichment)

        assert _run_refresh_probe(pipeline_lock) == "refresh_busy"
    finally:
        release.touch()
        enrichment_stdout, enrichment_stderr = enrichment.communicate(timeout=5)

    assert enrichment.returncode == 0, (enrichment_stdout, enrichment_stderr)
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == "ok"

    assert _run_refresh_probe(pipeline_lock) is True


def test_refresh_execution_symlink_is_rejected_before_docker(runner_env, tmp_path):
    env, state, _manifest, docker_log = runner_env
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    target = tmp_path / "unrelated-target"
    target.write_text("unchanged\n", encoding="utf-8")
    pipeline_lock.symlink_to(target)

    result = _run(env)

    assert result.returncode == 78
    assert "regular non-symlink" in result.stderr
    assert "refusing unsafe refresh execution lock path" in result.stdout
    assert target.read_text(encoding="utf-8") == "unchanged\n"
    assert not state.exists()
    assert not docker_log.exists()


def test_existing_worker_created_readable_lock_is_accepted(runner_env):
    env, state, _manifest, _docker_log = runner_env
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    pipeline_lock.touch(mode=0o644)
    pipeline_lock.chmod(0o644)

    result = _run(env)

    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == "ok"


def test_group_writable_refresh_execution_lock_is_rejected(runner_env):
    env, state, _manifest, docker_log = runner_env
    pipeline_lock = Path(env["AI_FILTER_ROOT"]) / "data" / ".refresh-execution.lock"
    pipeline_lock.touch()
    pipeline_lock.chmod(0o620)

    result = _run(env)

    assert result.returncode == 78
    assert "lock must not be group/world-writable" in result.stderr
    assert "refusing unsafe refresh execution lock path" in result.stdout
    assert not state.exists()
    assert not docker_log.exists()
