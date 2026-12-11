"""Isolated release registry and command doubles for both host collectors."""

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
IMAGE_ID = "sha256:" + "a" * 64


@dataclass(frozen=True)
class Collector:
    script: Path
    image_ref: str
    service: str
    profile: str
    lock: str
    timeout_key: str
    args: tuple[str, ...]

    def run(self, env, *args, cwd=PROJECT_ROOT, runner=None):
        return subprocess.run(
            [str(runner or self.script), *args], cwd=cwd, env=env,
            text=True, capture_output=True, timeout=5, check=False,
        )


MARKET = Collector(
    PROJECT_ROOT / "scripts/run_market_close.sh", "my-ai-filter:2026.07.13.2",
    "market-close-collector", "cron", "market-close.lock",
    "MARKET_CLOSE_RELEASE_LOCK_TIMEOUT_SECONDS", (),
)
SECURITY = Collector(
    PROJECT_ROOT / "scripts/run_security_master_sync.sh", "my-ai-filter:2026.07.22.1",
    "security-master-sync", "security-master", "security-master-sync.lock",
    "SECURITY_MASTER_RELEASE_LOCK_TIMEOUT_SECONDS", ("--dry-run",),
)


_DOCKER = r"""#!/bin/sh
set -eu
printf '%s|%s\n' "${IMAGE_REF:-}" "$*" >> "$FAKE_DOCKER_LOG"
if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then
  [ "${FAKE_IMAGE_MISSING:-0}" != "1" ] || exit 1
  case "$*" in
    *"{{.Id}}"*) printf '%s\n' "$FAKE_IMAGE_ID" ;;
  esac
  exit 0
fi
if [ "$1" = "compose" ]; then
  case "$*" in
    *"--profile @profile@ config --services")
      [ "${FAKE_SERVICE_MISSING:-0}" = "1" ] || printf '@service@\n'
      exit 0
      ;;
@commands@  esac
fi
exit 90
"""

_MARKET_COMMANDS = r"""    *"--profile cron run --pull never --rm --no-deps -e MARKET_CLOSE_RUN_ID="*" market-close-collector")
      printf '%s\n' "${FAKE_RUN_OUTPUT:-}"
      exit "${FAKE_RUN_EXIT:-0}"
      ;;
"""
_SECURITY_COMMANDS = r"""    *"--profile security-master config --format json")
      if [ "${FAKE_CONFIG_INVALID:-0}" = "1" ]; then
        printf 'not-json\n'
      elif [ "${FAKE_SERVICE_MISSING:-0}" = "1" ]; then
        printf '{"services":{}}\n'
      else
        printf '{"services":{"security-master-sync":{"image":"%s"}}}\n' \
          "${FAKE_SERVICE_IMAGE:-$IMAGE_REF}"
      fi
      exit 0
      ;;
    *"--profile security-master run --pull never --rm --no-deps --entrypoint python security-master-sync workers/security_master_collector.py")
      exit "${FAKE_RUN_EXIT:-0}"
      ;;
    *"--profile security-master run --pull never --rm --no-deps --entrypoint python security-master-sync workers/security_master_collector.py --apply")
      exit "${FAKE_RUN_EXIT:-0}"
      ;;
"""
_FLOCK = """#!/usr/bin/env python3
import fcntl
import sys
import time

args = sys.argv[1:]
shared = False
nonblocking = False
wait_seconds = None
index = 0
while index < len(args) - 1:
    arg = args[index]
    if arg == "-s":
        shared = True
    elif arg == "-n":
        nonblocking = True
    elif arg == "-w":
        index += 1
        wait_seconds = float(args[index])
    else:
        raise SystemExit(64)
    index += 1
try:
    fd = int(args[-1])
except (IndexError, ValueError):
    raise SystemExit(64)

operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
deadline = None if wait_seconds is None else time.monotonic() + wait_seconds
while True:
    try:
        if nonblocking or wait_seconds is not None:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
        else:
            fcntl.flock(fd, operation)
        raise SystemExit(0)
    except BlockingIOError:
        if nonblocking or (deadline is not None and time.monotonic() >= deadline):
            raise SystemExit(1)
        time.sleep(0.01)
"""


def _executable(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def make_runner_env(tmp_path, collector):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_log = tmp_path / "docker.log"
    registry = tmp_path / "releases"
    manifests = registry / "manifests"
    manifests.mkdir(parents=True)
    manifest_source = (
        f'services:\n  {collector.service}:\n    profiles: ["{collector.profile}"]\n'
        '    image: ${IMAGE_REF:?}\n'
    ).encode()
    manifest_hash = hashlib.sha256(manifest_source).hexdigest()
    manifest = manifests / f"{manifest_hash}.compose.yml"
    manifest.write_bytes(manifest_source)
    (registry / "current.state").write_text(
        f"{collector.image_ref}\n{IMAGE_ID}\n{manifest_hash}\nredis ai-filter-api\n",
        encoding="utf-8",
    )
    market = collector == MARKET
    commands = _MARKET_COMMANDS if market else _SECURITY_COMMANDS
    _executable(
        fake_bin / "docker",
        _DOCKER.replace("@profile@", collector.profile)
        .replace("@service@", collector.service).replace("@commands@", commands),
    )
    check = 'case "$1" in *s) ;; *) exit 91 ;; esac' if market else '[ "$1" = "900s" ]'
    _executable(fake_bin / "timeout", f"""#!/bin/sh
set -eu
[ "$1" = "--signal=TERM" ]
[ "$2" = "--kill-after=30s" ]
shift 2
{check}
shift
exec "$@"
""")
    env = os.environ.copy()
    env.pop("AI_FILTER_MAINTENANCE_FILE", None)
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        "FAKE_DOCKER_LOG": str(docker_log),
        "FAKE_IMAGE_ID": IMAGE_ID,
        "RELEASE_REGISTRY_DIR": str(registry),
        collector.timeout_key: "1",
        "HEALTH_MAINTENANCE_FILE": str(tmp_path / "maintenance"),
    })
    if market:
        env["MARKET_CLOSE_RUN_TIMEOUT_SECONDS"] = "30"
        env["MARKET_CLOSE_RESULT_DIR"] = str(tmp_path / "market_close")
    else:
        _executable(fake_bin / "flock", _FLOCK)
        env.pop("IMAGE_REF", None)
        env.pop("SECURITY_MASTER_LOCK_FILE", None)
    return env, registry, manifest, docker_log
