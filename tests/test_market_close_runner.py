import json
from pathlib import Path

import pytest

from collector_runner_support import IMAGE_ID, MARKET, make_runner_env


@pytest.fixture
def runner_env(tmp_path):
    return make_runner_env(tmp_path, MARKET)


def test_runner_uses_atomic_current_release_state(runner_env):
    env, _registry, manifest, docker_log = runner_env

    result = MARKET.run(env)

    assert result.returncode == 0, result.stderr
    artifact = Path(env["MARKET_CLOSE_RESULT_DIR"]) / "collector_last.json"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["status"] == "success"
    assert payload["detail"] == "host-fallback"
    assert len(payload["run_id"]) == 32
    assert f"release={MARKET.image_ref}" in result.stdout
    assert f"digest={IMAGE_ID}" in result.stdout
    lines = docker_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert all(line.startswith(f"{IMAGE_ID}|") for line in lines[2:])
    assert not any(
        line.startswith(f"{MARKET.image_ref}|") and "|compose " in line for line in lines
    )
    assert any(f"-f {manifest} --profile cron config --services" in line for line in lines)
    assert any(
        f"-f {manifest} --profile cron run --pull never --rm --no-deps "
        f"-e MARKET_CLOSE_RUN_ID={payload['run_id']} market-close-collector"
        in line
        for line in lines
    )


def test_runner_new_failure_replaces_previous_recent_receipt(runner_env):
    env, _registry, _manifest, _docker_log = runner_env
    artifact = Path(env["MARKET_CLOSE_RESULT_DIR"]) / "collector_last.json"
    artifact.parent.mkdir()
    artifact.write_text(json.dumps({
        "version": 1, "kind": "collector", "status": "success", "run_id": "a" * 32,
    }))
    env["FAKE_RUN_EXIT"] = "1"
    result = MARKET.run(env)
    assert result.returncode == 1
    payload = json.loads(artifact.read_text())
    assert payload["status"] == "error"
    assert payload["run_id"] != "a" * 32


def test_runner_nontrading_skip_restores_prior_receipt(runner_env):
    env, _registry, _manifest, _docker_log = runner_env
    artifact = Path(env["MARKET_CLOSE_RESULT_DIR"]) / "collector_last.json"
    artifact.parent.mkdir()
    previous = {"version": 1, "kind": "collector", "status": "success",
                "run_id": "a" * 32, "trade_date": "2026-09-11"}
    artifact.write_text(json.dumps(previous))
    env["FAKE_RUN_OUTPUT"] = "[MarketClose] 非交易日，跳过采集"
    result = MARKET.run(env)
    assert result.returncode == 0, result.stderr
    assert json.loads(artifact.read_text()) == previous


def test_runner_skips_all_docker_work_during_global_maintenance(runner_env):
    env, registry, _manifest, docker_log = runner_env
    sentinel = Path(env["HEALTH_MAINTENANCE_FILE"])
    sentinel.write_text("event-core maintenance\n", encoding="utf-8")
    # Even an invalid release state must not be read once maintenance is live.
    (registry / "current.state").write_text("incomplete\n", encoding="utf-8")

    result = MARKET.run(env)

    assert result.returncode == 75
    assert "maintenance active; collection skipped" in result.stderr
    assert not docker_log.exists()
    artifact = Path(env["MARKET_CLOSE_RESULT_DIR"]) / "collector_last.json"
    payload = json.loads(artifact.read_text(encoding="ascii"))
    assert payload["status"] == "skipped_maintenance"
    assert payload["exit_code"] == 75


def test_runner_treats_broken_maintenance_symlink_as_active(runner_env):
    env, _registry, _manifest, docker_log = runner_env
    Path(env["HEALTH_MAINTENANCE_FILE"]).symlink_to("missing-sentinel-target")

    result = MARKET.run(env)

    assert result.returncode == 75
    assert "maintenance active; collection skipped" in result.stderr
    assert not docker_log.exists()


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "invalid"])
def test_runner_rejects_invalid_collection_timeout(runner_env, value):
    env, _registry, _manifest, docker_log = runner_env
    env["MARKET_CLOSE_RUN_TIMEOUT_SECONDS"] = value

    result = MARKET.run(env)

    assert result.returncode == 2
    assert "positive integer" in result.stderr
    assert not docker_log.exists()
