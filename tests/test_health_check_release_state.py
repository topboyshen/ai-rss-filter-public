import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
HEALTH_SCRIPT = PROJECT_ROOT / "deploy" / "health_check.sh"
DIGEST = "sha256:" + "a" * 64
OLD_SERVICES = "redis rsshub ai-filter-web webhook-worker"


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def _health_fixture_files(tmp_path):
    project = tmp_path / "ai-rss-filter"
    registry = project / "data" / "releases"
    manifests = registry / "manifests"
    manifests.mkdir(parents=True)
    manifest = manifests / "placeholder.compose.yml"
    manifest.write_text(
        """services:
  redis: {image: redis:7}
  rsshub: {image: rsshub:1}
  ai-filter-web: {image: ${IMAGE_REF:?}}
  webhook-worker: {image: ${IMAGE_REF:?}}
""",
        encoding="utf-8",
    )
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    archived = manifests / f"{manifest_hash}.compose.yml"
    manifest.rename(archived)
    (registry / "current.state").write_text(
        f"my-ai-filter:2026.07.11.2\n{DIGEST}\n{manifest_hash}\n{OLD_SERVICES}\n",
        encoding="utf-8",
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_log = tmp_path / "docker.log"
    restart_marker = tmp_path / "restarted"
    post_recovery_probe_counter = tmp_path / "post-recovery-probes"

    _write_executable(
        fake_bin / "timeout",
        """#!/bin/sh
set -eu
while [ "$#" -gt 0 ]; do
  case "$1" in
    --signal=*|--kill-after=*) shift ;;
    [0-9]*s|[0-9]*.[0-9]*s) shift; break ;;
    *) break ;;
  esac
done
exec "$@"
""",
    )
    _write_executable(
        fake_bin / "flock",
        """#!/bin/sh
set -eu
if [ "$*" = "-w 1 8" ]; then
  if [ "${FAKE_RECOVERY_LOCK_BUSY:-0}" = 1 ]; then exit 1; fi
  if [ -n "${FAKE_BUSY_ONCE_MARKER:-}" ] && [ ! -f "$FAKE_BUSY_ONCE_MARKER" ]; then
    : > "$FAKE_BUSY_ONCE_MARKER"
    exit 1
  fi
  if [ -n "${FAKE_CHANGED_STATE:-}" ]; then
    cp "$FAKE_CHANGED_STATE" "$HEALTH_RELEASE_REGISTRY_DIR/current.state"
  fi
  if [ -n "${FAKE_MAINTENANCE_AT_LOCK:-}" ]; then
    : > "$FAKE_MAINTENANCE_AT_LOCK"
  fi
fi
if [ "$*" = "-n -E 75 9" ] && [ "${FAKE_HEALTH_LOCK_BUSY:-0}" = 1 ]; then
  exit 75
fi
exit 0
""",
    )
    _write_executable(fake_bin / "sleep", "#!/bin/sh\nexit 0\n")
    _write_executable(fake_bin / "systemctl", "#!/bin/sh\nexit 0\n")
    _write_executable(fake_bin / "curl", "#!/bin/sh\nprintf '200'\n")
    return (
        project, registry, archived, fake_bin, docker_log, restart_marker,
        post_recovery_probe_counter,
    )


_FAKE_DOCKER_SCRIPT = """#!/bin/sh
set -eu
printf '%s|%s\n' "${IMAGE_REF:-}" "$*" >> "$FAKE_DOCKER_LOG"

if [ "$1" = "inspect" ]; then
  container=""
  format=""
  previous=""
  for argument in "$@"; do
    if [ "$previous" = "--format" ]; then format="$argument"; fi
    previous="$argument"
    container="$argument"
  done
  service="${container#cid-}"
  if [ "${format#*Mounts}" != "$format" ]; then
    if [ "$service" = "ai-filter-web" ]; then
      state="${FAKE_WEB_MOUNT_STATE:-ok}"
      if [ "$state" = "badjson" ]; then
        printf 'not-json\n'
        exit 0
      fi
      printf '['
      separator=''
      if [ -n "${FAKE_WEB_CONFIG_MOUNT:-}" ]; then
        source="$FAKE_WEB_CONFIG_FILE"
        read_only=false
        case "$state" in
          missing) source="" ;;
          rw) read_only=true ;;
          source) source="/tmp/other/nginx.conf" ;;
        esac
        if [ -n "$source" ]; then
          printf '%s{"Type":"bind","Source":"%s","Destination":"/etc/nginx/nginx.conf","RW":%s}' \
            "$separator" "$source" "$read_only"
          separator=','
        fi
      fi
      if [ -n "${FAKE_WEB_VOLUMES:-}" ]; then
        volume_read_only=false
        bind_source="$FAKE_PROJECT_ROOT/data"
        case "$state" in
          volume_rw) volume_read_only=true ;;
          bind_source) bind_source="/tmp/other/data" ;;
        esac
        printf '%s{"Type":"volume","Source":"/var/lib/docker/volumes/fake/_data","Destination":"/app/data/releases","RW":%s}' \
          "$separator" "$volume_read_only"
        separator=','
        printf '%s{"Type":"bind","Source":"%s","Destination":"/app/data","RW":true}' \
          "$separator" "$bind_source"
      fi
      printf ']\n'
    else
      printf '[]\n'
    fi
    exit 0
  fi
  unhealthy=0
  case " ${FAKE_UNHEALTHY_SERVICES:-${FAKE_UNHEALTHY_SERVICE:-}} " in
    *" $service "*) unhealthy=1 ;;
  esac
  if [ "$unhealthy" = 1 ] && \
     [ ! -f "$FAKE_RESTART_MARKER" ]; then
    status='unhealthy'
  elif [ -n "${FAKE_POST_RECOVERY_FAILS:-}" ] && \
     [ "$service" = "${FAKE_UNHEALTHY_SERVICE:-}" ] && \
     [ -f "$FAKE_RESTART_MARKER" ]; then
    count=0
    if [ -f "$FAKE_POST_RECOVERY_PROBE_COUNTER" ]; then
      count=$(cat "$FAKE_POST_RECOVERY_PROBE_COUNTER")
    fi
    count=$((count + 1))
    printf '%s\n' "$count" > "$FAKE_POST_RECOVERY_PROBE_COUNTER"
    if [ "$count" -le "$FAKE_POST_RECOVERY_FAILS" ]; then
      status='unhealthy'
    else
      status='healthy'
    fi
  elif [ -n "${FAKE_RUNNING_SERVICE:-}" ] && [ "$service" = "$FAKE_RUNNING_SERVICE" ]; then
    status='running'
  else
    status='healthy'
  fi
  image_id="$FAKE_EXPECTED_IMAGE_ID"
  if [ -n "${FAKE_DRIFT_SERVICE:-}" ] && [ "$service" = "$FAKE_DRIFT_SERVICE" ] && \
     [ ! -f "$FAKE_RESTART_MARKER" ]; then
    image_id="$FAKE_DRIFT_IMAGE_ID"
  fi
  printf '%s|%s\n' "$status" "$image_id"
  exit 0
fi

if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then
  printf '%s\n' "$FAKE_EXPECTED_IMAGE_ID"
  exit 0
fi

[ "$1" = "compose" ] || exit 90
shift
project=""
manifest=""
override=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --project-directory) project="$2"; shift 2 ;;
    -f)
      if [ -z "$manifest" ]; then manifest="$2"; else override="$2"; fi
      shift 2 ;;
    *) break ;;
  esac
done
[ "$project" = "$FAKE_PROJECT_ROOT" ] || exit 91
[ "$manifest" = "$FAKE_MANIFEST" ] || exit 92
[ "$override" = "${FAKE_OVERRIDE:-}" ] || exit 101
subcommand="$1"
shift
case "$subcommand" in
  config)
    if [ "${1:-}" = "--services" ]; then
      for service in $FAKE_CONFIGURED_SERVICES; do printf '%s\n' "$service"; done
    elif [ "${1:-}" = "--format" ] && [ "${2:-}" = "json" ]; then
      printf '{"services":{'
      separator=''
      for service in $FAKE_CONFIGURED_SERVICES; do
        extra=''
        if [ "$service" = "ai-filter-web" ]; then
          if [ -n "${FAKE_WEB_CONFIG_MOUNT:-}" ]; then
            extra="$extra"',"configs":[{"source":"ai-filter-gateway-nginx","target":"/etc/nginx/nginx.conf","mode":288}]'
          fi
          if [ -n "${FAKE_WEB_VOLUMES:-}" ]; then
            extra="$extra"',"volumes":[{"type":"volume","source":"releases","target":"/app/data/releases","read_only":true},{"type":"bind","source":"data","target":"/app/data"}]'
          fi
        fi
        printf '%s"%s":{"image":"fake:release"%s}' "$separator" "$service" "$extra"
        separator=','
      done
      if [ -n "${FAKE_WEB_CONFIG_MOUNT:-}" ]; then
        if [ -n "${FAKE_WEB_CONFIG_CONTENT:-}" ]; then
          printf '},"configs":{"ai-filter-gateway-nginx":{"content":"events {}","name":"ai-filter-gateway-nginx"}}}\n'
        else
          printf '},"configs":{"ai-filter-gateway-nginx":{"file":"%s","name":"ai-filter-gateway-nginx"}}}\n' "$FAKE_WEB_CONFIG_FILE"
        fi
      else
        printf '}}\n'
      fi
    else
      exit 93
    fi
    ;;
  ps)
    [ "${1:-}" = "-q" ] || exit 94
    printf 'cid-%s\n' "$2"
    ;;
  up)
    [ "${1:-}" = "-d" ] || exit 95
    [ "${2:-}" = "--no-deps" ] || exit 96
    [ "${3:-}" = "--force-recreate" ] || exit 97
    [ "${4:-}" = "--pull" ] || exit 98
    [ "${5:-}" = "never" ] || exit 99
    [ "$#" -eq 6 ] || exit 100
    if [ -n "${FAKE_NATIVE_FLOCK:-}" ] && \
       "$FAKE_NATIVE_FLOCK" -n "$HEALTH_RELEASE_REGISTRY_DIR/release.lock" true; then
      exit 102
    fi
    if [ "${FAKE_RECOVERY_EXIT:-0}" != 0 ]; then exit "$FAKE_RECOVERY_EXIT"; fi
    : > "$FAKE_RESTART_MARKER"
    ;;
  *) exit 96 ;;
esac
"""


def _write_fake_docker(fake_bin):
    _write_executable(fake_bin / "docker", _FAKE_DOCKER_SCRIPT)


@pytest.fixture
def health_env(tmp_path):
    (
        project, registry, archived, fake_bin, docker_log, restart_marker,
        post_recovery_probe_counter,
    ) = _health_fixture_files(tmp_path)
    _write_fake_docker(fake_bin)
    log = tmp_path / "health.log"
    state_dir = tmp_path / "health-state"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}:{env['PATH']}",
            "HEALTH_CHECK_TIMEOUT_CHILD": "1",
            "HEALTH_LOG": str(log),
            "HEALTH_LOCK": str(tmp_path / "health.lock"),
            "HEALTH_STATE_DIR": str(state_dir),
            "HEALTH_MAINTENANCE_FILE": str(tmp_path / "no-maintenance"),
            "HEALTH_ENV_FILE": str(tmp_path / "no-health-env"),
            "AI_FILTER_ROOT": str(project),
            "HEALTH_RELEASE_REGISTRY_DIR": str(registry),
            "HEALTH_FAILURE_THRESHOLD": "3",
            "HEALTH_RECOVERY_COOLDOWN_SECONDS": "1",
            "FAKE_DOCKER_LOG": str(docker_log),
            "FAKE_PROJECT_ROOT": str(project),
            "FAKE_MANIFEST": str(archived),
            "FAKE_CONFIGURED_SERVICES": OLD_SERVICES,
            "FAKE_EXPECTED_IMAGE_ID": DIGEST,
            "FAKE_DRIFT_IMAGE_ID": "sha256:" + "b" * 64,
            "FAKE_RESTART_MARKER": str(restart_marker),
            "FAKE_POST_RECOVERY_PROBE_COUNTER": str(post_recovery_probe_counter),
        }
    )
    return env, registry, archived, docker_log, restart_marker, log


def _run_health(env):
    return subprocess.run(
        [str(HEALTH_SCRIPT)],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def test_health_uses_recorded_old_manifest_and_health_service_set(health_env):
    env, _registry, archived, docker_log, _marker, _log = health_env
    env["FAKE_RUNNING_SERVICE"] = "webhook-worker"

    result = _run_health(env)

    assert result.returncode == 0, result.stderr
    calls = docker_log.read_text(encoding="utf-8")
    assert f"-f {archived} config --services" in calls
    for service in OLD_SERVICES.split():
        assert f"-f {archived} ps -q {service}" in calls
    assert "ps -q ai-filter-api" not in calls
    assert "docker-compose.yml" not in calls
    compose_calls = [line for line in calls.splitlines() if "|compose " in line]
    assert compose_calls
    assert all(line.startswith(f"{DIGEST}|") for line in compose_calls)
    # This archived manifest declares no mounts or configs, so the probe keeps
    # its old image-plus-health behavior and never asks Docker for mounts.
    assert "Mounts" not in calls


def test_tampered_archived_manifest_fails_closed_without_restart(health_env):
    env, _registry, archived, docker_log, _marker, log = health_env
    archived.write_text(archived.read_text(encoding="utf-8") + "# tampered\n")

    result = _run_health(env)

    assert result.returncode == 1
    assert not docker_log.exists()
    assert "current.state or archived release manifest is invalid" in log.read_text()


def test_health_reconciles_failed_old_service_with_recorded_manifest(health_env):
    env, _registry, archived, docker_log, restart_marker, _log = health_env
    env["HEALTH_FAILURE_THRESHOLD"] = "1"
    env["FAKE_UNHEALTHY_SERVICE"] = "webhook-worker"

    result = _run_health(env)

    # A run that had to recover remains non-zero so cron still records the
    # incident, even though the post-restart probe succeeds.
    assert result.returncode == 1
    assert restart_marker.exists()
    calls = docker_log.read_text(encoding="utf-8")
    assert f"{DIGEST}|compose --project-directory" in calls
    assert f"-f {archived} up -d --no-deps --force-recreate --pull never webhook-worker" in calls
    assert "--pull never ai-filter-worker" not in calls


def _recovery_path(env, key="ai-release-webhook-worker"):
    return Path(env["HEALTH_STATE_DIR"]) / f"{key}.last-recovery"


def _enable_recovery(env):
    env["HEALTH_FAILURE_THRESHOLD"] = "1"
    env["HEALTH_RECOVERY_COOLDOWN_SECONDS"] = "1800"
    env["FAKE_UNHEALTHY_SERVICE"] = "webhook-worker"


def test_busy_recovery_does_not_consume_cooldown_and_next_run_recovers(health_env):
    env, _registry, _archived, docker_log, marker, _log = health_env
    _enable_recovery(env)
    env["FAKE_RECOVERY_LOCK_BUSY"] = "1"
    assert _run_health(env).returncode == 1
    assert not marker.exists()
    assert not _recovery_path(env).exists()
    assert " up -d " not in docker_log.read_text()

    env.pop("FAKE_RECOVERY_LOCK_BUSY")
    assert _run_health(env).returncode == 1
    assert marker.exists()
    assert int(_recovery_path(env).read_text()) > 0


def test_changed_release_does_not_consume_cooldown(health_env, tmp_path):
    env, registry, _archived, docker_log, marker, _log = health_env
    _enable_recovery(env)
    old_state = (registry / "current.state").read_text()
    changed = tmp_path / "changed.state"
    changed.write_text(old_state.replace(DIGEST, "sha256:" + "b" * 64))
    env["FAKE_CHANGED_STATE"] = str(changed)
    assert _run_health(env).returncode == 1
    assert not marker.exists()
    assert not _recovery_path(env).exists()
    assert " up -d " not in docker_log.read_text()


@pytest.mark.parametrize("kind", ["global", "service"])
def test_maintenance_rechecked_under_recovery_lock(health_env, kind):
    env, _registry, _archived, docker_log, marker, _log = health_env
    _enable_recovery(env)
    sentinel = Path(env["HEALTH_MAINTENANCE_FILE"])
    if kind == "service":
        sentinel = Path(env["HEALTH_STATE_DIR"]) / "ai-release-webhook-worker.maintenance"
    env["FAKE_MAINTENANCE_AT_LOCK"] = str(sentinel)
    assert _run_health(env).returncode == 1
    assert sentinel.exists()
    assert not marker.exists()
    assert not _recovery_path(env).exists()
    assert " up -d " not in docker_log.read_text()


@pytest.mark.parametrize("failure", ["1", "75", "124"])
def test_executed_failure_or_timeout_keeps_cooldown(health_env, failure):
    env, _registry, _archived, docker_log, marker, log = health_env
    _enable_recovery(env)
    env["FAKE_RECOVERY_EXIT"] = failure
    assert _run_health(env).returncode == 1
    assert not marker.exists()
    recorded = _recovery_path(env).read_text()
    assert int(recorded) > 0
    assert _run_health(env).returncode == 1
    assert _recovery_path(env).read_text() == recorded
    assert docker_log.read_text().count(" up -d ") == 1
    assert "suppressed by 1800s cooldown" in log.read_text()
    assert "targeted recovery command failed" in log.read_text()


def test_busy_first_service_leaves_budget_for_second_service(health_env, tmp_path):
    env, _registry, _archived, docker_log, marker, _log = health_env
    _enable_recovery(env)
    env["FAKE_UNHEALTHY_SERVICES"] = "redis webhook-worker"
    env["FAKE_BUSY_ONCE_MARKER"] = str(tmp_path / "first-lock-refused")
    assert _run_health(env).returncode == 1
    assert marker.exists()
    assert not _recovery_path(env, "ai-redis").exists()
    assert _recovery_path(env).exists()
    assert docker_log.read_text().count(" up -d ") == 1


def test_attempted_first_recovery_keeps_one_attempt_per_run(health_env):
    env, _registry, _archived, docker_log, _marker, log = health_env
    _enable_recovery(env)
    env["FAKE_UNHEALTHY_SERVICES"] = "redis webhook-worker"
    env["FAKE_RECOVERY_EXIT"] = "1"
    assert _run_health(env).returncode == 1
    assert _recovery_path(env, "ai-redis").exists()
    assert not _recovery_path(env).exists()
    assert docker_log.read_text().count(" up -d ") == 1
    assert "already attempted one recovery" in log.read_text()


def test_concurrent_health_run_still_exits_without_probes(health_env):
    env, _registry, _archived, docker_log, marker, _log = health_env
    env["FAKE_HEALTH_LOCK_BUSY"] = "1"
    assert _run_health(env).returncode == 0
    assert not docker_log.exists()
    assert not marker.exists()


@pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("flock") is None,
    reason="native release-lock integration requires Linux util-linux flock",
)
def test_native_release_lock_held_through_docker_then_released(health_env):
    env, registry, _archived, _docker_log, marker, _log = health_env
    _enable_recovery(env)
    native_flock = shutil.which("flock")
    fake_flock = Path(env["PATH"].split(os.pathsep)[0]) / "flock"
    fake_flock.unlink()
    fake_flock.symlink_to(native_flock)
    env["FAKE_NATIVE_FLOCK"] = native_flock

    assert _run_health(env).returncode == 1
    assert marker.exists(), "Docker must run while release.lock is held exclusively"
    result = subprocess.run(
        [native_flock, "-n", str(registry / "release.lock"), "true"],
        check=False,
    )
    assert result.returncode == 0


def test_health_rejects_service_not_present_in_archived_manifest(health_env):
    env, registry, archived, docker_log, _marker, log = health_env
    state = (registry / "current.state").read_text(encoding="utf-8")
    (registry / "current.state").write_text(
        state.replace(OLD_SERVICES, f"{OLD_SERVICES} invented-worker"),
        encoding="utf-8",
    )

    result = _run_health(env)

    assert result.returncode == 1
    calls = docker_log.read_text(encoding="utf-8")
    assert f"-f {archived} config --services" in calls
    assert " ps -q " not in calls
    assert " restart " not in calls
    assert "current.state or archived release manifest is invalid" in log.read_text()


def test_health_rejects_container_running_wrong_image(health_env):
    env, _registry, _archived, docker_log, restart_marker, log = health_env
    env["FAKE_DRIFT_SERVICE"] = "webhook-worker"

    result = _run_health(env)

    assert result.returncode == 1
    assert not restart_marker.exists()
    assert "AI-Filter webhook-worker health probe failed (1/3)" in log.read_text()
    assert "inspect --format" in docker_log.read_text()


def _enable_declared_web_config(env):
    config_file = Path(env["AI_FILTER_ROOT"]) / "deploy" / "nginx.conf"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("events {}\n", encoding="utf-8")
    env["FAKE_WEB_CONFIG_MOUNT"] = "1"
    env["FAKE_WEB_CONFIG_FILE"] = str(config_file)
    return config_file


def test_declared_read_only_config_mount_matches_recorded_manifest(health_env):
    env, _registry, _archived, docker_log, _marker, _log = health_env
    _enable_declared_web_config(env)

    result = _run_health(env)

    assert result.returncode == 0, result.stderr
    calls = docker_log.read_text(encoding="utf-8")
    assert "inspect --format {{json .Mounts}}" in calls


def test_content_based_config_requires_target_and_read_only(health_env):
    env, _registry, _archived, _docker_log, _marker, log = health_env
    env["FAKE_WEB_CONFIG_MOUNT"] = "1"
    env["FAKE_WEB_CONFIG_CONTENT"] = "1"
    env["FAKE_WEB_CONFIG_FILE"] = "/var/lib/docker/tmp/nginx.conf"

    result = _run_health(env)

    assert result.returncode == 0, result.stderr

    env["FAKE_WEB_MOUNT_STATE"] = "rw"
    result = _run_health(env)

    assert result.returncode == 1
    assert "mount /etc/nginx/nginx.conf is not read-only" in log.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("missing", "missing mount /etc/nginx/nginx.conf"),
        ("rw", "mount /etc/nginx/nginx.conf is not read-only"),
        ("source", "mount /etc/nginx/nginx.conf source does not match"),
        ("badjson", "mount evidence is not valid JSON"),
    ],
)
def test_declared_config_mount_mismatch_fails_the_probe(health_env, state, reason):
    env, _registry, _archived, _docker_log, restart_marker, log = health_env
    _enable_declared_web_config(env)
    env["FAKE_WEB_MOUNT_STATE"] = state

    result = _run_health(env)

    assert result.returncode == 1
    assert not restart_marker.exists()
    text = log.read_text(encoding="utf-8")
    assert "AI-Filter ai-filter-web health probe failed (1/3)" in text
    assert "runtime mount does not match the recorded manifest" in text
    assert reason in text


def test_declared_volume_and_writable_bind_mounts_match(health_env):
    env, _registry, _archived, _docker_log, _marker, _log = health_env
    _enable_declared_web_config(env)
    env["FAKE_WEB_VOLUMES"] = "1"

    result = _run_health(env)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("volume_rw", "mount /app/data/releases is not read-only"),
        ("bind_source", "mount /app/data source does not match"),
    ],
)
def test_declared_volume_and_bind_mismatch_fails_the_probe(health_env, state, reason):
    env, _registry, _archived, _docker_log, _marker, log = health_env
    _enable_declared_web_config(env)
    env["FAKE_WEB_VOLUMES"] = "1"
    env["FAKE_WEB_MOUNT_STATE"] = state

    result = _run_health(env)

    assert result.returncode == 1
    assert reason in log.read_text(encoding="utf-8")


def test_health_reconciles_drifted_image_to_recorded_manifest(health_env):
    env, _registry, archived, docker_log, restart_marker, log = health_env
    env["HEALTH_FAILURE_THRESHOLD"] = "1"
    env["FAKE_DRIFT_SERVICE"] = "webhook-worker"

    result = _run_health(env)

    assert result.returncode == 1
    assert restart_marker.exists()
    calls = docker_log.read_text()
    assert f"-f {archived} up -d --no-deps --force-recreate --pull never webhook-worker" in calls
    assert "recovered after targeted reconciliation" in log.read_text()


def test_api_recovery_waits_beyond_the_old_six_second_window(health_env):
    env, registry, archived, _docker_log, restart_marker, log = health_env
    replacement = archived.read_text(encoding="utf-8").replace(
        "webhook-worker", "ai-filter-api"
    )
    replacement_hash = hashlib.sha256(replacement.encode("utf-8")).hexdigest()
    replacement_manifest = archived.with_name(f"{replacement_hash}.compose.yml")
    replacement_manifest.write_text(replacement, encoding="utf-8")
    archived.unlink()
    (registry / "current.state").write_text(
        f"my-ai-filter:2026.07.11.2\n{DIGEST}\n{replacement_hash}\n"
        "redis rsshub ai-filter-web ai-filter-api\n",
        encoding="utf-8",
    )
    env.update(
        {
            "FAKE_MANIFEST": str(replacement_manifest),
            "FAKE_CONFIGURED_SERVICES": "redis rsshub ai-filter-web ai-filter-api",
            "FAKE_UNHEALTHY_SERVICE": "ai-filter-api",
            "FAKE_POST_RECOVERY_FAILS": "5",
            "HEALTH_FAILURE_THRESHOLD": "1",
        }
    )

    result = _run_health(env)

    assert result.returncode == 1
    assert restart_marker.exists()
    assert "recovered after targeted reconciliation" in log.read_text()


def test_api_recovery_has_a_wall_clock_window_inside_the_total_deadline():
    source = HEALTH_SCRIPT.read_text(encoding="utf-8")

    assert 'HEALTH_TOTAL_TIMEOUT_SECONDS:-360' in source
    assert 'post_restart_deadline=$(($(date +%s) + 90))' in source
    assert '$(date +%s) < post_restart_deadline' in source
    assert 'command_timeout_seconds=55' in source


def _record_forced_override(health_env):
    env, registry, archived, _docker_log, _marker, _log = health_env
    override = registry / "force-no-migration-fence.compose.yml"
    override.write_text(
        'services:\n  webhook-worker:\n    environment:\n'
        '      AI_FILTER_MAPPING_MIGRATION_ENFORCE_GATE: "0"\n',
        encoding="utf-8",
    )
    override_hash = hashlib.sha256(override.read_bytes()).hexdigest()
    (registry / "current.override").write_text(f"{override}\n", encoding="utf-8")
    (registry / "current.override-sha256").write_text(
        f"{override_hash}\n", encoding="utf-8"
    )
    ref = (registry / "current.state").read_text().splitlines()[0]
    receipt = registry / "force-no-migration-fence.receipt"
    receipt.write_text(
        "status=forced_gate_bypass_healthy\n"
        f"ref={ref}\ndigest={DIGEST}\n"
        f"base_manifest_sha256={archived.name.removesuffix('.compose.yml')}\n"
        f"override_path={override}\noverride_sha256={override_hash}\n"
        "migration_gate_enforced=false\n"
        "AI_FILTER_MAPPING_MIGRATION_ENFORCE_GATE=0\n",
        encoding="utf-8",
    )
    env["FAKE_OVERRIDE"] = str(override)
    return override, receipt


def test_health_preserves_active_forced_override_in_probes_and_recovery(health_env):
    env, _registry, archived, docker_log, marker, log = health_env
    override, _receipt = _record_forced_override(health_env)
    env["HEALTH_FAILURE_THRESHOLD"] = "1"
    env["FAKE_UNHEALTHY_SERVICE"] = "webhook-worker"

    result = _run_health(env)

    assert result.returncode == 1
    assert marker.exists()
    calls = docker_log.read_text()
    compose_calls = [line for line in calls.splitlines() if "|compose " in line]
    assert compose_calls
    assert all(f"-f {archived} -f {override}" in line for line in compose_calls)
    assert "up -d --no-deps --force-recreate --pull never webhook-worker" in calls
    assert "recovered after targeted reconciliation" in log.read_text()


def test_healthy_forced_release_does_not_trigger_recovery_or_false_alarm(health_env):
    env, _registry, _archived, _docker_log, marker, log = health_env
    _record_forced_override(health_env)

    result = _run_health(env)

    assert result.returncode == 0
    assert not marker.exists()
    assert "health probe failed" not in log.read_text()


@pytest.mark.parametrize("damage", ["override", "missing_receipt", "ref", "digest", "manifest"])
def test_invalid_forced_override_cannot_recreate_a_service(health_env, damage):
    env, registry, _archived, docker_log, marker, log = health_env
    override, receipt = _record_forced_override(health_env)
    env["HEALTH_FAILURE_THRESHOLD"] = "1"
    env["FAKE_UNHEALTHY_SERVICE"] = "webhook-worker"
    if damage == "override":
        override.write_text(override.read_text() + "# changed\n")
    elif damage == "missing_receipt":
        receipt.unlink()
    else:
        state = (registry / "current.state").read_text().splitlines()
        index = {"ref": 0, "digest": 1, "manifest": 2}[damage]
        old = state[index]
        replacement = "my-ai-filter:2026.09.06.20" if index == 0 else "c" * 64
        if index == 1:
            replacement = "sha256:" + replacement
        receipt.write_text(receipt.read_text().replace(old, replacement))

    result = _run_health(env)

    assert result.returncode == 1
    assert not marker.exists()
    assert not docker_log.exists()
    assert "forced release override invalid; automatic recovery disabled" in log.read_text()


_READING_PAGE = (
    '<!doctype html><html><head><base href="/reading/">'
    '<script src="/reading/config.js"></script>'
    '<link rel="stylesheet" href="/reading/assets/index.css"></head>'
    '<body><div id="app"></div></body></html>'
)


def _home_api_body(states):
    data_by_module = {
        "news": {"fresh_count": 0, "fallback_count": 0, "items": []},
        "briefing": {"period_hours": 24, "themes": []},
        "event_changes": {
            "report_date": "2026-12-23",
            "week": "2026-12-22",
            "cutoff": "2026-12-23T00:00:00Z",
            "data_state": "ready",
            "highlights": [],
            "corrections": [],
        },
    }
    modules = {}
    for module, state in states.items():
        unavailable = state == "unavailable"
        modules[module] = {
            "state": state,
            "generated_at": None if unavailable else "2026-12-23T00:00:00Z",
            "ingestion_state": None if unavailable else (
                "complete" if state == "ready" else "incomplete"
            ),
            "data": None if unavailable else data_by_module[module],
        }
    return json.dumps({
        "schema_version": 1,
        "as_of": None if all(state == "unavailable" for state in states.values()) else "2026-12-23T00:00:00Z",
        "modules": modules,
    }, ensure_ascii=False)


def _configure_reading_surface(env, tmp_path, *, page_status="200", page_body=_READING_PAGE,
                               api_status="200", api_body=None):
    fake_bin = Path(env["PATH"].split(os.pathsep)[0])
    page_file = tmp_path / "fake-reading-page"
    api_file = tmp_path / "fake-reading-api"
    page_file.write_text(page_body, encoding="utf-8")
    api_file.write_text(api_body if api_body is not None else "{}", encoding="utf-8")
    env.update({
        "HEALTH_READING_PAGE_URL": "https://reading.example.test/reading/",
        "HEALTH_READING_API_URL": "https://reading.example.test/api/v1/home",
        "FAKE_CURL_PAGE_FILE": str(page_file),
        "FAKE_CURL_API_FILE": str(api_file),
        "FAKE_CURL_PAGE_STATUS": page_status,
        "FAKE_CURL_API_STATUS": api_status,
    })
    _write_executable(fake_bin / "curl", """#!/bin/sh
set -eu
out=""
url=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "--output" ]; then out="$arg"; fi
  case "$arg" in http://*|https://*) url="$arg" ;; esac
  prev="$arg"
done
case "$url" in
  "$HEALTH_READING_PAGE_URL")
    if [ -n "$out" ] && [ "$out" != "/dev/null" ]; then cp "$FAKE_CURL_PAGE_FILE" "$out"; fi
    printf '%s' "$FAKE_CURL_PAGE_STATUS"
    ;;
  "$HEALTH_READING_API_URL")
    if [ -n "$out" ] && [ "$out" != "/dev/null" ]; then cp "$FAKE_CURL_API_FILE" "$out"; fi
    printf '%s' "$FAKE_CURL_API_STATUS"
    ;;
  *) printf '200' ;;
esac
""")
    return fake_bin


@pytest.mark.parametrize(
    "api_status, states, expected_text",
    [
        ("200", {"news": "ready", "briefing": "ready", "event_changes": "ready"}, "reading surface available (complete); news=ready/complete"),
        ("200", {"news": "ready", "briefing": "unavailable", "event_changes": "ready"}, "reading surface available (partial degraded; data state only; no restart); news=ready/complete,briefing=unavailable/-,event_changes=ready/complete"),
        ("200", {"news": "ready", "briefing": "stale", "event_changes": "ready"}, "reading surface available (stale; data state only; no restart); news=ready/complete,briefing=stale/incomplete,event_changes=ready/complete"),
        ("200", {"news": "unavailable", "briefing": "stale", "event_changes": "ready"}, "reading surface available (partial degraded; data state only; no restart); news=unavailable/-,briefing=stale/incomplete,event_changes=ready/complete"),
        ("503", {"news": "unavailable", "briefing": "unavailable", "event_changes": "unavailable"}, "home API contract all unavailable (data state only; no restart)"),
    ],
)
def test_health_reading_surface_accepts_contract_states_without_recovery(
    health_env, api_status, states, expected_text
):
    env, _registry, _archived, docker_log, restart_marker, log = health_env
    _configure_reading_surface(
        env, Path(env["HEALTH_LOG"]).parent,
        api_status=api_status, api_body=_home_api_body(states),
    )
    result = _run_health(env)
    assert result.returncode == 0, result.stderr
    text = log.read_text(encoding="utf-8")
    assert expected_text in text
    assert "reading API check failed" not in text
    assert not restart_marker.exists()
    assert "compose up" not in docker_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "api_status, api_body",
    [
        ("200", _home_api_body({"news": "unavailable", "briefing": "unavailable", "event_changes": "unavailable"})),
        ("503", _home_api_body({"news": "ready", "briefing": "ready", "event_changes": "ready"})),
        ("503", _home_api_body({"news": "ready", "briefing": "unavailable", "event_changes": "unavailable"})),
        ("200", "<html><body>login</body></html>"),
        ("200", "{broken"),
        ("200", json.dumps({"schema_version": 2, "as_of": None, "modules": {}})),
        ("200", json.dumps({"schema_version": True, "as_of": None, "modules": {}})),
        ("200", json.dumps({"schema_version": 1, "as_of": None, "modules": {"news": {}}})),
        ("200", json.dumps({"schema_version": 1, "as_of": None, "modules": {
            "news": {"state": "ready", "data": {}},
            "briefing": {"state": "ready", "data": {}},
            "event_changes": {"state": "ok", "data": {}},
        }})),
        ("200", json.dumps({"schema_version": 1, "as_of": None, "modules": {
            "news": {"state": "ready", "data": {}},
            "briefing": {"state": "ready", "data": {}},
            "event_changes": {"state": "unavailable", "ingestion_state": 4, "data": None},
        }})),
        ("200", json.dumps({"schema_version": 1, "as_of": None, "modules": {
            "news": {"state": "ready", "data": "bad"},
            "briefing": {"state": "ready", "data": {}},
            "event_changes": {"state": "unavailable", "data": None},
        }})),
        ("404", _home_api_body({"news": "ready", "briefing": "ready", "event_changes": "ready"})),
        ("503", "<html>unavailable</html>"),
    ],
)
def test_health_reading_surface_rejects_ambiguity_or_spoofing_without_recovery(
    health_env, api_status, api_body
):
    env, _registry, _archived, docker_log, restart_marker, log = health_env
    _configure_reading_surface(env, Path(env["HEALTH_LOG"]).parent,
                               api_status=api_status, api_body=api_body)
    result = _run_health(env)
    assert result.returncode == 1, result.stderr
    text = log.read_text(encoding="utf-8")
    assert "reading API check failed" in text
    assert "reading surface available" not in text
    assert not restart_marker.exists()
    assert "compose up" not in docker_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("mutation", [
    "news_null_data", "news_empty_data", "stale_null_data", "unavailable_with_data",
    "missing_generated", "invalid_generated", "invalid_ingestion",
    "missing_ingestion", "unknown_key", "null_as_of", "invalid_as_of",
    "mismatch_as_of", "all_unavailable_as_of",
])
def test_health_reading_surface_rejects_frontend_invalid_shapes(health_env, mutation):
    env, _registry, _archived, docker_log, restart_marker, log = health_env
    body = json.loads(_home_api_body({
        "news": "ready", "briefing": "ready", "event_changes": "ready",
    }))
    if mutation == "news_null_data":
        body["modules"]["news"]["data"] = None
    elif mutation == "news_empty_data":
        body["modules"]["news"]["data"] = {}
    elif mutation == "stale_null_data":
        body["modules"]["news"].update(state="stale", data=None)
    elif mutation == "unavailable_with_data":
        body["modules"]["news"]["state"] = "unavailable"
    elif mutation == "missing_generated":
        del body["modules"]["news"]["generated_at"]
    elif mutation == "invalid_generated":
        body["modules"]["news"]["generated_at"] = "yesterday"
    elif mutation == "invalid_ingestion":
        body["modules"]["news"]["ingestion_state"] = "impossible"
    elif mutation == "missing_ingestion":
        del body["modules"]["news"]["ingestion_state"]
    elif mutation == "unknown_key":
        body["modules"]["news"]["new_key"] = "x"
    elif mutation == "null_as_of":
        body["as_of"] = None
    elif mutation == "invalid_as_of":
        body["as_of"] = "no"
    elif mutation == "mismatch_as_of":
        body["as_of"] = "2025-01-01T00:00:00Z"
    else:
        body = json.loads(_home_api_body({
            "news": "unavailable", "briefing": "unavailable", "event_changes": "unavailable",
        }))
        body["as_of"] = "2025-01-01T00:00:00Z"
    _configure_reading_surface(
        env, Path(env["HEALTH_LOG"]).parent,
        api_status="503" if mutation == "all_unavailable_as_of" else "200",
        api_body=json.dumps(body),
    )
    result = _run_health(env)
    assert result.returncode == 1
    assert not restart_marker.exists()
    assert "compose up" not in docker_log.read_text(encoding="utf-8")
    assert "reading API check failed" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(("address", "valid"), [
    ("https://news.example.org/story", True),
    ("https://news.example.org/story?article_id=42", True),
    ("https://news.example.org/section?ai_filter_item=h-a", True),
    ("https://news.example.org/story#details", True),
    ("https://fcast.example.org/story", True),
    ("https://news.example.org:invalid/story", False),
    ("https://news.example.org/story?api_key=synthetic", False),
])
def test_health_reader_links_match_frontend_unicode_and_host_rules(
    health_env, address, valid
):
    env, _registry, _archived, docker_log, restart_marker, log = health_env
    body = json.loads(_home_api_body({
        "news": "ready", "briefing": "ready", "event_changes": "ready",
    }))
    body["modules"]["news"]["data"]["items"].append({
        "event_id": "00000000-0000-4000-8000-000000000001",
        "title": "Synthetic policy meeting",
        "url": address,
        "source": "Example News",
        "first_seen_at": "2026-12-23T00:00:00Z",
        "importance_score": 8.0,
        "direction": "看多",
        "section": "市场",
    })
    _configure_reading_surface(
        env, Path(env["HEALTH_LOG"]).parent,
        api_status="200", api_body=json.dumps(body),
    )
    result = _run_health(env)
    assert result.returncode == (0 if valid else 1)
    assert "Traceback" not in result.stderr
    assert not restart_marker.exists()
    assert "compose up" not in docker_log.read_text(encoding="utf-8")
