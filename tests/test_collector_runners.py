"""Shared release, lock and failure contracts of the two host collectors."""

import fcntl
import shutil
from pathlib import Path

import pytest

from collector_runner_support import IMAGE_ID, MARKET, SECURITY, make_runner_env


@pytest.fixture(params=[MARKET, SECURITY], ids=["market-close", "security-master"])
def collector(request):
    return request.param


@pytest.fixture
def runner_env(tmp_path, collector):
    return make_runner_env(tmp_path, collector)


def test_loads_shared_helpers_from_any_cwd_and_can_repeat(collector, runner_env):
    env, registry, _, _ = runner_env
    for _ in range(2):
        result = collector.run(env, *collector.args, cwd=registry.parent)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("missing", ["validate_lock_path.py", "collector_release.sh"])
@pytest.mark.parametrize("maintenance", [False, True])
def test_missing_dependency_before_locks_or_docker(collector, runner_env, missing, maintenance):
    env, registry, _, docker_log = runner_env
    scripts = registry.parent / "isolated" / "scripts"
    scripts.mkdir(parents=True)
    copied = shutil.copy2(collector.script, scripts)
    for name in ("collector_release.sh", "validate_lock_path.py"):
        if name != missing:
            shutil.copy2(collector.script.with_name(name), scripts)
    if maintenance:
        Path(env["HEALTH_MAINTENANCE_FILE"]).touch()

    result = collector.run(env, *collector.args, runner=copied)
    assert result.returncode == (75 if maintenance else 78)
    assert ("maintenance active" if maintenance else missing) in result.stderr
    assert not (registry / collector.lock).exists()
    assert not (registry / "release.lock").exists()
    assert not docker_log.exists()


@pytest.mark.parametrize("state,message", [
    ("truncated\nstate\n", "expected exactly four lines"),
    ("{ref}\n{digest}\n{sha}\nredis", "expected exactly four lines"),
    ("{ref}\n{digest}\n{sha}\nredis\nextra\n", "expected exactly four lines"),
    ("{ref}\n{digest}\n{sha}\nredis\nextra", "expected exactly four lines"),
    ("{ref}\n{digest}\n{sha}\n\n", "empty or malformed field"),
    ("my-ai-filter:latest\n{digest}\n{sha}\nredis\n", "Refusing floating latest"),
    ("my-ai-filter:main\n{digest}\n{sha}\nredis\n", "Invalid immutable image ref"),
    ("{ref}\nsha256:not-a-digest\n{sha}\nredis\n", "Invalid image digest"),
    ("{ref}\n{digest}\nNOT-A-HASH\nredis\n", "Invalid manifest hash"),
    ("{ref}\r\n{digest}\n{sha}\nredis\n", "empty or malformed field"),
])
def test_invalid_release_state(collector, runner_env, state, message):
    env, registry, manifest, docker_log = runner_env
    (registry / "current.state").write_text(
        state.format(ref=collector.image_ref, digest=IMAGE_ID, sha=manifest.name.split(".")[0]), encoding="utf-8",
    )
    result = collector.run(env, *collector.args)
    assert result.returncode == 3
    assert message in result.stderr
    assert not docker_log.exists()


def test_tampered_manifest(collector, runner_env):
    env, _, manifest, docker_log = runner_env
    manifest.write_text(manifest.read_text() + "# tampered\n", encoding="utf-8")
    result = collector.run(env, *collector.args)
    assert result.returncode == 3
    assert "manifest hash mismatch" in result.stderr
    assert not docker_log.exists()


@pytest.mark.parametrize("key,value,message", [
    ("FAKE_IMAGE_ID", "sha256:" + "b" * 64, "image digest mismatch"),
    ("FAKE_IMAGE_MISSING", "1", "not available locally"),
    ("FAKE_SERVICE_MISSING", "1", "does not define {service}"),
])
def test_unavailable_release(collector, runner_env, key, value, message):
    env, _, _, docker_log = runner_env
    env[key] = value
    result = collector.run(env, *collector.args)
    assert result.returncode == 3
    assert message.format(service=collector.service) in result.stderr
    forbidden = " run " if key == "FAKE_SERVICE_MISSING" else "|compose "
    assert not any(forbidden in line for line in docker_log.read_text().splitlines())


@pytest.mark.parametrize("release", [False, True], ids=["task", "release"])
def test_lock_contention(collector, runner_env, release):
    env, registry, _, docker_log = runner_env
    if release:
        env[collector.timeout_key] = "0"
    with (registry / ("release.lock" if release else collector.lock)).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = collector.run(env, *collector.args)

    assert result.returncode == (6 if release else 7)
    assert ("release lock" if release else "already running") in result.stderr
    assert not docker_log.exists()


@pytest.mark.parametrize("release", [False, True], ids=["task", "release"])
def test_symlink_lock_preserves_target(collector, runner_env, release):
    env, registry, _, docker_log = runner_env
    target = registry / "target"
    target.write_text("unchanged\n", encoding="utf-8")
    (registry / ("release.lock" if release else collector.lock)).symlink_to(target)

    result = collector.run(env, *collector.args)
    assert result.returncode == 78
    assert "regular non-symlink" in result.stderr
    assert target.read_text(encoding="utf-8") == "unchanged\n"
    assert not docker_log.exists()


def test_world_writable_lock_before_docker(collector, runner_env):
    env, registry, _, docker_log = runner_env
    lock = registry / collector.lock
    lock.write_text("", encoding="utf-8")
    lock.chmod(0o666)
    result = collector.run(env, *collector.args)
    assert result.returncode == 78
    assert "group/world-writable" in result.stderr
    assert not docker_log.exists()


def test_propagates_worker_failure(collector, runner_env):
    env, _, _, _ = runner_env
    env["FAKE_RUN_EXIT"] = "42"
    args = ("--apply",) if collector == SECURITY else ()
    assert collector.run(env, *args).returncode == 42
