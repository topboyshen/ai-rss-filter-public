#!/usr/bin/env bash
# Sourced by the two one-shot collectors after their own maintenance checks.
# Keep both file descriptors open until the calling script exits.
validate_lock_path() {
  python3 "$ROOT/scripts/validate_lock_path.py" "$1" "${2:-}"
}

lock_collector() {
  local path="$1" name="$2" task="$3"
  if [[ ! -d "$REGISTRY_DIR" ]]; then
    echo "Release registry is missing: $REGISTRY_DIR" >&2
    exit 3
  fi
  if ! validate_lock_path "$path"; then
    echo "Unsafe $name lock path: $path" >&2
    exit 78
  fi
  exec 8>>"$path"
  if ! validate_lock_path "$path" 8; then
    echo "${name^} lock changed while opening: $path" >&2
    exit 78
  fi
  if ! flock -n 8; then
    echo "The $name $task is already running" >&2
    exit 7
  fi
}

lock_collector_release() {
  local RELEASE_LOCK_FILE="$REGISTRY_DIR/release.lock"
  if ! validate_lock_path "$RELEASE_LOCK_FILE"; then
    echo "Unsafe release lock path: $RELEASE_LOCK_FILE" >&2
    exit 78
  fi
  exec 9>>"$RELEASE_LOCK_FILE"
  if ! validate_lock_path "$RELEASE_LOCK_FILE" 9; then
    echo "Release lock changed while opening: $RELEASE_LOCK_FILE" >&2
    exit 78
  fi
  if ! flock -s -w "$LOCK_TIMEOUT" 9; then
    echo "Timed out waiting for the release lock" >&2
    exit 6
  fi
}

# Expose only the recorded image identity and manifest to the caller.
read_collector_release() {
  local -a state=()
  local value
  while IFS= read -r value; do
    state[${#state[@]}]="$value"
  done < "$STATE_FILE"
  # read leaves an unterminated tail in value when it reaches EOF.
  if [[ "${#state[@]}" -ne 4 || -n "$value" ]]; then
    echo "Invalid current release state: expected exactly four lines" >&2
    exit 3
  fi
  for value in "${state[@]}"; do
    if [[ -z "$value" || "$value" == *$'\r'* ]]; then
      echo "Invalid current release state: empty or malformed field" >&2
      exit 3
    fi
  done

  IMAGE_REF="${state[0]}"
  RECORDED_DIGEST="${state[1]}"
  MANIFEST_HASH="${state[2]}"

  if [[ "$IMAGE_REF" == *$'\n'* || "$IMAGE_REF" == *$'\r'* ]]; then
    echo "Invalid image ref in current release state" >&2
    exit 3
  fi
  if [[ "$IMAGE_REF" == "latest" || "$IMAGE_REF" == *":latest" ]]; then
    echo "Refusing floating latest image: $IMAGE_REF" >&2
    exit 3
  fi
  if [[ ! "$IMAGE_REF" =~ ^sha256:[0-9a-f]{64}$ ]] && \
     [[ ! "$IMAGE_REF" =~ ^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]] && \
     [[ ! "$IMAGE_REF" =~ ^[A-Za-z0-9._:/-]+:v?[0-9][A-Za-z0-9._-]*$ ]]; then
    echo "Invalid immutable image ref in current release state: $IMAGE_REF" >&2
    exit 3
  fi
  if [[ ! "$RECORDED_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Invalid image digest in current release state" >&2
    exit 3
  fi
  if [[ ! "$MANIFEST_HASH" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Invalid manifest hash in current release state" >&2
    exit 3
  fi

  MANIFEST_FILE="${MANIFEST_DIR}/${MANIFEST_HASH}.compose.yml"
}

verify_collector_image() {
  local actual_hash actual_digest
  actual_hash="$(sha256sum -- "$MANIFEST_FILE")"
  actual_hash="${actual_hash%% *}"
  if [[ "$actual_hash" != "$MANIFEST_HASH" ]]; then
    echo "Archived Compose manifest hash mismatch: $MANIFEST_FILE" >&2
    exit 3
  fi

  if ! docker image inspect "$IMAGE_REF" >/dev/null 2>&1; then
    echo "Recorded production image is not available locally: $IMAGE_REF" >&2
    exit 3
  fi
  actual_digest="$(docker image inspect "$IMAGE_REF" --format '{{.Id}}')"
  if [[ "$actual_digest" != "$RECORDED_DIGEST" ]]; then
    echo "Recorded production image digest mismatch for $IMAGE_REF" >&2
    exit 3
  fi
}
