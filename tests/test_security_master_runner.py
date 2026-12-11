from pathlib import Path

import pytest

from collector_runner_support import IMAGE_ID, SECURITY, make_runner_env


@pytest.fixture
def runner_env(tmp_path):
    return make_runner_env(tmp_path, SECURITY)


def _docker_lines(docker_log):
    if not docker_log.exists():
        return []
    return docker_log.read_text(encoding="utf-8").splitlines()


def test_dry_run_uses_only_the_recorded_digest_and_archived_manifest(runner_env):
    env, _registry, manifest, docker_log = runner_env

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "mode=dry-run" in result.stdout
    assert f"release={SECURITY.image_ref}" in result.stdout
    assert f"digest={IMAGE_ID}" in result.stdout
    lines = _docker_lines(docker_log)
    assert len(lines) == 5
    compose_lines = [line for line in lines if "|compose " in line]
    assert len(compose_lines) == 3
    assert all(line.startswith(f"{IMAGE_ID}|") for line in compose_lines)
    assert all(f"-f {manifest} " in line for line in compose_lines)
    run_line = next(line for line in compose_lines if " run " in line)
    assert run_line.endswith(
        "--entrypoint python security-master-sync "
        "workers/security_master_collector.py"
    )
    assert " --apply" not in run_line


def test_apply_is_the_only_mode_that_passes_apply_to_the_worker(runner_env):
    env, _registry, _manifest, docker_log = runner_env

    result = SECURITY.run(env, "--apply")

    assert result.returncode == 0, result.stderr
    assert "mode=apply" in result.stdout
    run_line = next(line for line in _docker_lines(docker_log) if " run " in line)
    assert run_line.endswith(
        "--entrypoint python security-master-sync "
        "workers/security_master_collector.py --apply"
    )


@pytest.mark.parametrize(
    "args",
    [(), ("--unknown",), ("--dry-run", "--apply"), ("--apply", "extra")],
)
def test_runner_rejects_all_other_argument_shapes_before_docker(runner_env, args):
    env, _registry, _manifest, docker_log = runner_env

    result = SECURITY.run(env, *args)

    assert result.returncode == 1
    assert "Usage:" in result.stderr
    assert not docker_log.exists()


@pytest.mark.parametrize("broken_symlink", [False, True])
def test_maintenance_refuses_before_state_locks_or_docker(
    runner_env, broken_symlink
):
    env, registry, _manifest, docker_log = runner_env
    sentinel = Path(env["HEALTH_MAINTENANCE_FILE"])
    if broken_symlink:
        sentinel.symlink_to("missing-target")
    else:
        sentinel.write_text("maintenance\n", encoding="utf-8")
    (registry / "current.state").write_text("invalid\n", encoding="utf-8")

    result = SECURITY.run(env, "--apply")

    assert result.returncode == 75
    assert "maintenance active" in result.stderr
    assert not (registry / "security-master-sync.lock").exists()
    assert not docker_log.exists()


def test_runner_rejects_a_symlink_release_state(runner_env):
    env, registry, _manifest, docker_log = runner_env
    state = registry / "current.state"
    target = registry / "state-target"
    target.write_bytes(state.read_bytes())
    state.unlink()
    state.symlink_to(target)

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 3
    assert "missing or unsafe" in result.stderr
    assert not docker_log.exists()


def test_runner_rejects_a_symlink_archived_manifest(runner_env):
    env, registry, manifest, docker_log = runner_env
    target = registry / "manifest-target"
    target.write_bytes(manifest.read_bytes())
    manifest.unlink()
    manifest.symlink_to(target)

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 3
    assert "missing or unsafe" in result.stderr
    assert not docker_log.exists()


def test_runner_rejects_a_service_image_other_than_recorded_digest(runner_env):
    env, _registry, _manifest, docker_log = runner_env
    env["FAKE_SERVICE_IMAGE"] = "sha256:" + "b" * 64

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 3
    assert "does not resolve to the recorded" in result.stderr
    assert not any(" run " in line for line in _docker_lines(docker_log))


def test_runner_rejects_an_unparseable_rendered_manifest(runner_env):
    env, _registry, _manifest, docker_log = runner_env
    env["FAKE_CONFIG_INVALID"] = "1"

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 3
    assert "Unable to verify" in result.stderr
    assert not any(" run " in line for line in _docker_lines(docker_log))


@pytest.mark.parametrize("value", ["", "-1", "1.5", "invalid"])
def test_runner_rejects_invalid_release_lock_timeout(runner_env, value):
    env, _registry, _manifest, docker_log = runner_env
    env["SECURITY_MASTER_RELEASE_LOCK_TIMEOUT_SECONDS"] = value

    result = SECURITY.run(env, "--dry-run")

    assert result.returncode == 2
    assert "non-negative integer" in result.stderr
    assert not docker_log.exists()
