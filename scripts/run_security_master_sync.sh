#!/usr/bin/env bash
# Run the security-master synchronizer against the exact release currently
# serving production.  This maintenance entrypoint never reads the worktree
# Compose file and never executes a floating image reference.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

REGISTRY_DIR="${RELEASE_REGISTRY_DIR:-${ROOT}/data/releases}"
STATE_FILE="${REGISTRY_DIR}/current.state"
MANIFEST_DIR="${REGISTRY_DIR}/manifests"
TASK_LOCK_FILE="${SECURITY_MASTER_LOCK_FILE:-${REGISTRY_DIR}/security-master-sync.lock}"
LOCK_TIMEOUT="${SECURITY_MASTER_RELEASE_LOCK_TIMEOUT_SECONDS-300}"
MAINTENANCE_FILE="${AI_FILTER_MAINTENANCE_FILE:-${HEALTH_MAINTENANCE_FILE:-/var/lib/ai-filter-health/maintenance}}"
RUN_TIMEOUT=900

if [[ "$MAINTENANCE_FILE" != /* ]]; then
  echo "Maintenance sentinel path must be absolute" >&2
  exit 78
fi
# Refuse both a regular sentinel and a broken sentinel symlink.  This check is
# intentionally before argument handling, release-state reads, lock creation,
# and Docker inspection so a published maintenance boundary wins every race
# with a newly triggered job.
if [[ -e "$MAINTENANCE_FILE" || -L "$MAINTENANCE_FILE" ]]; then
  echo "[SecurityMaster] maintenance active; synchronization refused ($MAINTENANCE_FILE)" >&2
  exit 75
fi

if [[ "$#" -ne 1 ]]; then
  echo "Usage: $0 --dry-run|--apply" >&2
  exit 1
fi
if [[ "$1" != "--dry-run" && "$1" != "--apply" ]]; then
  echo "Usage: $0 --dry-run|--apply" >&2
  exit 1
fi
MODE="$1"

if [[ ! "$LOCK_TIMEOUT" =~ ^[0-9]+$ ]]; then
  echo "SECURITY_MASTER_RELEASE_LOCK_TIMEOUT_SECONDS must be a non-negative integer" >&2
  exit 2
fi
for command_name in docker flock python3 sha256sum timeout; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Required command is unavailable: $command_name" >&2
    exit 69
  fi
done

source "$ROOT/scripts/collector_release.sh" || exit 78
lock_collector "$TASK_LOCK_FILE" security-master synchronizer

# Hold the release registry stable from state read through container exit.
lock_collector_release

if [[ -L "$STATE_FILE" || ! -f "$STATE_FILE" || ! -r "$STATE_FILE" || ! -s "$STATE_FILE" ]]; then
  echo "Current release state is missing or unsafe: $STATE_FILE" >&2
  exit 3
fi

read_collector_release
if [[ -L "$MANIFEST_FILE" || ! -f "$MANIFEST_FILE" || ! -r "$MANIFEST_FILE" ]]; then
  echo "Archived Compose manifest is missing or unsafe: $MANIFEST_FILE" >&2
  exit 3
fi
verify_collector_image

if ! CONFIGURED_SERVICES="$(
  IMAGE_REF="$RECORDED_DIGEST" docker compose --project-directory "$ROOT" \
    -f "$MANIFEST_FILE" --profile security-master config --services
)"; then
  echo "Unable to validate the archived Compose manifest" >&2
  exit 3
fi
SERVICE_FOUND=0
while IFS= read -r service_name; do
  if [[ "$service_name" == "security-master-sync" ]]; then
    SERVICE_FOUND=1
  fi
done <<< "$CONFIGURED_SERVICES"
if [[ "$SERVICE_FOUND" -ne 1 ]]; then
  echo "Current release manifest does not define security-master-sync" >&2
  exit 3
fi

if ! CONFIG_JSON="$(
  IMAGE_REF="$RECORDED_DIGEST" docker compose --project-directory "$ROOT" \
    -f "$MANIFEST_FILE" --profile security-master config --format json
)"; then
  echo "Unable to render the archived Compose manifest" >&2
  exit 3
fi
if ! CONFIGURED_IMAGE="$(
  printf '%s' "$CONFIG_JSON" | python3 -c '
import json
import sys

try:
    config = json.load(sys.stdin)
    image = config["services"]["security-master-sync"]["image"]
except (KeyError, TypeError, ValueError):
    raise SystemExit(1)
if not isinstance(image, str):
    raise SystemExit(1)
print(image)
'
)"; then
  echo "Unable to verify the security-master-sync image" >&2
  exit 3
fi
if [[ "$CONFIGURED_IMAGE" != "$RECORDED_DIGEST" ]]; then
  echo "security-master-sync does not resolve to the recorded production digest" >&2
  exit 3
fi

echo "[SecurityMaster] mode=${MODE#--} release=$IMAGE_REF digest=$RECORDED_DIGEST manifest=$MANIFEST_HASH"
run_worker() {
  IMAGE_REF="$RECORDED_DIGEST" timeout --signal=TERM --kill-after=30s \
    "${RUN_TIMEOUT}s" docker compose --project-directory "$ROOT" \
      -f "$MANIFEST_FILE" --profile security-master run --pull never --rm \
      --no-deps --entrypoint python security-master-sync \
      workers/security_master_collector.py "$@"
}
if [[ "$MODE" == "--apply" ]]; then
  run_worker --apply
else
  run_worker
fi
