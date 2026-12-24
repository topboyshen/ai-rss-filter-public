#!/usr/bin/env bash
# Core-service health monitor for cron. Recovery is deliberately conservative:
# three consecutive failures, a per-service cooldown, and one targeted
# manifest/digest reconciliation per run.

set -uo pipefail
umask 077

LOG="${HEALTH_LOG:-/var/log/ai-filter-health.log}"
LOCK="${HEALTH_LOCK:-/var/run/ai-filter-health.lock}"
STATE_DIR="${HEALTH_STATE_DIR:-/var/lib/ai-filter-health}"
TOTAL_TIMEOUT_SECONDS="${HEALTH_TOTAL_TIMEOUT_SECONDS:-360}"
FAILURE_THRESHOLD="${HEALTH_FAILURE_THRESHOLD:-3}"
RECOVERY_COOLDOWN_SECONDS="${HEALTH_RECOVERY_COOLDOWN_SECONDS:-1800}"
MIHOMO_ALERT_INTERVAL_SECONDS="${MIHOMO_ALERT_INTERVAL_SECONDS:-1800}"
AI_FILTER_ROOT="${AI_FILTER_ROOT:-/root/ai-rss-filter}"
HEALTH_ENV_FILE="${HEALTH_ENV_FILE:-/etc/ai-filter/health-check.env}"
if [[ -r "$HEALTH_ENV_FILE" && -f "$HEALTH_ENV_FILE" && ! -L "$HEALTH_ENV_FILE" ]]; then
    # Optional deployment-owned check targets (no secrets); never printed.
    # shellcheck disable=SC1090
    source "$HEALTH_ENV_FILE"
fi
RELEASE_REGISTRY_DIR="${HEALTH_RELEASE_REGISTRY_DIR:-${AI_FILTER_ROOT}/data/releases}"
RELEASE_LOCK="${RELEASE_REGISTRY_DIR}/release.lock"
RELEASE_STATE_FILE="${RELEASE_REGISTRY_DIR}/current.state"
RELEASE_MANIFEST_DIR="${RELEASE_REGISTRY_DIR}/manifests"
MAINTENANCE_FILE="${HEALTH_MAINTENANCE_FILE:-/var/lib/ai-filter-health/maintenance}"
declare -a RELEASE_STATE_OVERRIDE_ARGS=()
RELEASE_STATE_OVERRIDE_HASH=""

case "$TOTAL_TIMEOUT_SECONDS:$FAILURE_THRESHOLD:$RECOVERY_COOLDOWN_SECONDS:$MIHOMO_ALERT_INTERVAL_SECONDS" in
    *[!0-9:]*|:*|*::*|*:) exit 64 ;;
esac
if (( TOTAL_TIMEOUT_SECONDS == 0 || FAILURE_THRESHOLD == 0 || RECOVERY_COOLDOWN_SECONDS == 0 || MIHOMO_ALERT_INTERVAL_SECONDS == 0 )); then
    exit 64
fi

# Redirect before doing any work so a non-zero cron exit never mails command
# output (or an accidentally printed secret). The script writes only to LOG.
: >> "$LOG" || exit 73
chmod 600 "$LOG" || exit 73
exec </dev/null >> "$LOG" 2>&1

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

# GNU timeout bounds the complete run, including Docker/systemd commands. This
# wrapper is intentionally outside the flock so timeout can kill a wedged child.
if [[ "${HEALTH_CHECK_TIMEOUT_CHILD:-0}" != "1" ]]; then
    if ! command -v timeout >/dev/null 2>&1; then
        log "ERROR: timeout command is unavailable; refusing an unbounded health run"
        exit 69
    fi
    export HEALTH_CHECK_TIMEOUT_CHILD=1
    timeout --signal=TERM --kill-after=5s "${TOTAL_TIMEOUT_SECONDS}s" "$0" "$@"
    wrapper_status=$?
    if (( wrapper_status == 124 || wrapper_status == 137 )); then
        log "ERROR: health run exceeded the ${TOTAL_TIMEOUT_SECONDS}s total deadline"
    fi
    exit "$wrapper_status"
fi

if ! command -v flock >/dev/null 2>&1; then
    log "ERROR: required command is unavailable: flock"
    exit 69
fi

exec 9>"$LOCK" || {
    log "ERROR: cannot open health-check lock"
    exit 73
}
if flock -n -E 75 9; then
    :
else
    lock_status=$?
    if (( lock_status == 75 )); then
        exit 0
    fi
    log "ERROR: could not acquire health-check lock (exit ${lock_status})"
    exit "$lock_status"
fi

mkdir -p "$STATE_DIR" || {
    log "ERROR: cannot create health state directory"
    exit 73
}
chmod 700 "$STATE_DIR" || {
    log "ERROR: cannot secure health state directory"
    exit 73
}

for required_command in bash basename chmod curl date docker env flock mkdir mv python3 rm sha256sum sleep systemctl timeout; do
    if ! command -v "$required_command" >/dev/null 2>&1; then
        log "ERROR: required command is unavailable: ${required_command}"
        exit 69
    fi
done

overall_status=0
recovery_performed=0

read_uint() {
    local file=$1 value=""
    if [[ -r "$file" ]]; then
        IFS= read -r value < "$file" || value=""
    fi
    if [[ "$value" =~ ^[0-9]+$ ]]; then
        printf '%s\n' "$value"
    else
        printf '0\n'
    fi
}

write_uint() {
    local file=$1 value=$2 tmp
    tmp="${file}.tmp.$$"
    if ! printf '%s\n' "$value" > "$tmp" || ! chmod 600 "$tmp" || ! mv -f -- "$tmp" "$file"; then
        rm -f -- "$tmp"
        log "ERROR: cannot update health state for $(basename "$file")"
        overall_status=1
        return 1
    fi
}

throttled_log() {
    local key=$1 interval=$2
    shift 2
    local state_file="${STATE_DIR}/${key}.last-log" now last
    now=$(date +%s)
    last=$(read_uint "$state_file")
    if (( now - last >= interval )); then
        log "$*"
        write_uint "$state_file" "$now"
    fi
}

probe_http() {
    local port=$1 endpoint=$2 host=${3:-127.0.0.1} http_code=""
    http_code=$(timeout --signal=TERM --kill-after=1s 7s \
        curl --silent --show-error --noproxy '*' --output /dev/null \
        --write-out '%{http_code}' --connect-timeout 2 --max-time 5 \
        "http://${host}:${port}${endpoint}" 2>/dev/null) || return 1
    [[ "$http_code" =~ ^(200|301|302)$ ]]
}

probe_tcp() {
    local port=$1
    timeout --signal=TERM --kill-after=1s 4s \
        bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1"' _ "$port" \
        >/dev/null 2>&1
}

verify_runtime_mounts() {
    local expected=$1 actual=$2
    python3 - "$expected" "$actual" <<'PY'
import json
import os
import sys

try:
    expected = json.loads(sys.argv[1])
    actual = json.loads(sys.argv[2])
except (TypeError, ValueError):
    print("mount evidence is not valid JSON")
    raise SystemExit(2)

if not isinstance(expected, list) or not isinstance(actual, list):
    print("mount evidence has an unexpected shape")
    raise SystemExit(2)

by_target = {}
for mount in actual:
    if isinstance(mount, dict) and isinstance(mount.get("Destination"), str):
        by_target[mount["Destination"]] = mount

for want in expected:
    if not isinstance(want, dict):
        raise SystemExit(2)
    target = want.get("target")
    seen = by_target.get(target)
    if seen is None:
        print(f"missing mount {target}")
        raise SystemExit(1)
    if seen.get("Type") != want.get("type"):
        print(f"mount {target} type {seen.get('Type')} != {want.get('type')}")
        raise SystemExit(1)
    if want.get("readOnly") and seen.get("RW") is not False:
        print(f"mount {target} is not read-only")
        raise SystemExit(1)
    source = want.get("source")
    if source:
        current = seen.get("Source")
        if not isinstance(current, str) or os.path.realpath(current) != source:
            print(f"mount {target} source does not match the recorded manifest")
            raise SystemExit(1)
raise SystemExit(0)
PY
}

probe_compose_health() {
    local compose_dir=$1 service=$2 manifest=$3 image_ref=$4 expected_image_id=$5
    local expected_mounts="${6:-[]}"
    local container_ids="" container_id inspect_state state_status actual_image_id found=0
    local actual_mounts="" mount_reason=""

    [[ "$expected_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1

    container_ids=$(
        IMAGE_REF="$image_ref" timeout --signal=TERM --kill-after=1s 5s \
            docker compose --project-directory "$compose_dir" -f "$manifest" \
            ${RELEASE_STATE_OVERRIDE_ARGS[@]+"${RELEASE_STATE_OVERRIDE_ARGS[@]}"} \
            ps -q "$service"
    ) 2>/dev/null || return 1

    while IFS= read -r container_id; do
        [[ -n "$container_id" ]] || continue
        found=1
        inspect_state=$(timeout --signal=TERM --kill-after=1s 4s \
            docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}|{{.Image}}' \
            "$container_id" 2>/dev/null) || return 1
        state_status=${inspect_state%%|*}
        actual_image_id=${inspect_state#*|}
        [[ "$actual_image_id" == "$expected_image_id" ]] || return 1
        # Old archived releases did not give every process a Docker
        # HEALTHCHECK.  They remain valid rollback targets, so a service with
        # no Health object is accepted only when Docker reports it running.
        [[ "$state_status" == "healthy" || "$state_status" == "running" ]] || return 1
        # Only mounts that the recorded manifest declares are enforced. Old
        # releases without volume/config declarations keep their old behavior.
        if [[ "$expected_mounts" != "[]" ]]; then
            actual_mounts=$(timeout --signal=TERM --kill-after=1s 4s \
                docker inspect --format '{{json .Mounts}}' "$container_id" 2>/dev/null) || return 1
            if ! mount_reason=$(verify_runtime_mounts "$expected_mounts" "$actual_mounts" 2>&1); then
                log "WARN: ${service} runtime mount does not match the recorded manifest: ${mount_reason}"
                return 1
            fi
        fi
    done <<< "$container_ids"

    (( found == 1 ))
}

AI_RELEASE_EXPECTED_IMAGE_MAP=""
AI_RELEASE_EXPECTED_MOUNT_MAP=""

expected_release_image_id() {
    local wanted=$1 service image_id
    while IFS=$'\t' read -r service image_id; do
        if [[ "$service" == "$wanted" ]]; then
            printf '%s\n' "$image_id"
            return 0
        fi
    done <<< "$AI_RELEASE_EXPECTED_IMAGE_MAP"
    return 1
}

expected_release_mounts() {
    local wanted=$1 service mounts
    while IFS=$'\t' read -r service mounts; do
        if [[ "$service" == "$wanted" ]]; then
            printf '%s\n' "$mounts"
            return 0
        fi
    done <<< "$AI_RELEASE_EXPECTED_MOUNT_MAP"
    printf '[]\n'
}

resolve_release_image_ids() {
    local manifest=$1 image_ref=$2 services=$3 config_json mapping
    local service expected_ref expected_mounts expected_id count=0 expected_count=0

    config_json=$(
        IMAGE_REF="$image_ref" timeout --signal=TERM --kill-after=1s 7s \
            docker compose --project-directory "$AI_FILTER_ROOT" -f "$manifest" \
            ${RELEASE_STATE_OVERRIDE_ARGS[@]+"${RELEASE_STATE_OVERRIDE_ARGS[@]}"} \
            config --format json
    ) 2>/dev/null || return 1
    mapping=$(printf '%s' "$config_json" | python3 -c '
import json
import os
import sys

COMPACT = (",", ":")
project_dir = sys.argv[1]
config = json.load(sys.stdin)
declared = config.get("services")
declared_configs = config.get("configs") or {}
if not isinstance(declared, dict) or not isinstance(declared_configs, dict):
    raise SystemExit(1)


def clean(value):
    return (
        isinstance(value, str)
        and bool(value)
        and not any(character in value for character in "\t\n\r|")
    )


def absolute(path):
    if not os.path.isabs(path):
        path = os.path.join(project_dir, path)
    return os.path.realpath(path)


for service in sys.argv[2:]:
    item = declared.get(service)
    image = item.get("image") if isinstance(item, dict) else None
    if not clean(image):
        raise SystemExit(1)
    mounts = []
    for volume in item.get("volumes") or []:
        if not isinstance(volume, dict):
            raise SystemExit(1)
        kind = volume.get("type")
        target = volume.get("target")
        source = volume.get("source")
        if kind not in ("bind", "volume", "tmpfs"):
            continue
        if not clean(target) or not target.startswith("/"):
            raise SystemExit(1)
        expected = {"type": kind, "target": target,
                    "readOnly": volume.get("read_only") is True}
        if kind == "bind":
            if not clean(source):
                raise SystemExit(1)
            expected["source"] = absolute(source)
        mounts.append(expected)
    for entry in item.get("configs") or []:
        if not isinstance(entry, dict):
            raise SystemExit(1)
        name = entry.get("source")
        target = entry.get("target")
        if not clean(name) or not clean(target) or not target.startswith("/"):
            raise SystemExit(1)
        declared_config = declared_configs.get(name)
        if not isinstance(declared_config, dict):
            raise SystemExit(1)
        file_path = declared_config.get("file")
        content = declared_config.get("content")
        expected = {"type": "bind", "target": target, "readOnly": True}
        if clean(file_path):
            expected["source"] = absolute(file_path)
        elif isinstance(content, str) and content:
            # Old releases used inline config content. Compose materializes it
            # to a runtime file whose path is not stable, so only the target
            # and read-only flag are comparable.
            pass
        else:
            raise SystemExit(1)
        mounts.append(expected)
    print(f"{service}\t{image}\t{json.dumps(mounts, separators=COMPACT)}")
' "$AI_FILTER_ROOT" $services) || return 1

    AI_RELEASE_EXPECTED_IMAGE_MAP=""
    AI_RELEASE_EXPECTED_MOUNT_MAP=""
    for service in $services; do
        expected_count=$((expected_count + 1))
    done
    while IFS=$'\t' read -r service expected_ref expected_mounts; do
        [[ -n "$service" && -n "$expected_ref" && -n "$expected_mounts" ]] || return 1
        expected_id=$(timeout --signal=TERM --kill-after=1s 5s \
            docker image inspect "$expected_ref" --format '{{.Id}}' 2>/dev/null) || return 1
        [[ "$expected_id" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
        if [[ -n "$AI_RELEASE_EXPECTED_IMAGE_MAP" ]]; then
            AI_RELEASE_EXPECTED_IMAGE_MAP+=$'\n'
            AI_RELEASE_EXPECTED_MOUNT_MAP+=$'\n'
        fi
        AI_RELEASE_EXPECTED_IMAGE_MAP+="${service}"$'\t'"${expected_id}"
        AI_RELEASE_EXPECTED_MOUNT_MAP+="${service}"$'\t'"${expected_mounts}"
        count=$((count + 1))
    done <<< "$mapping"
    (( count == expected_count ))
}

load_release_override() {
    local binding override_path
    RELEASE_STATE_OVERRIDE_ARGS=()
    RELEASE_STATE_OVERRIDE_HASH=""
    # These sidecars belong to the explicitly forced active release only.
    # Never read an arbitrary Compose override from the working tree, and never
    # allow an old receipt to authorize recovery of a different release.
    binding=$(python3 - "$RELEASE_REGISTRY_DIR" "$RELEASE_STATE_REF" \
        "$RELEASE_STATE_DIGEST" "$RELEASE_STATE_MANIFEST_HASH" <<'PY'
import hashlib
import re
import sys
from pathlib import Path

registry = Path(sys.argv[1])
path_file = registry / "current.override"
hash_file = registry / "current.override-sha256"

def read_regular(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("override metadata is not a regular file")
    return path.read_text(encoding="utf-8").strip()

try:
    if not any(p.exists() or p.is_symlink() for p in (path_file, hash_file)):
        raise SystemExit(0)
    override_text = read_regular(path_file)
    override = Path(override_text)
    expected_hash = read_regular(hash_file)
    if (not override.is_absolute() or override.parent != registry
            or not override.name.endswith(".compose.yml")
            or any(c in override_text for c in "\r\n\t")
            or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)):
        raise ValueError("invalid override path or hash")
    read_regular(override)
    if hashlib.sha256(override.read_bytes()).hexdigest() != expected_hash:
        raise ValueError("override hash mismatch")
    receipt = override.with_name(override.name.removesuffix(".compose.yml") + ".receipt")
    fields = {}
    for line in read_regular(receipt).splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise ValueError("invalid forced release receipt")
        fields[key] = value
    expected = {
        "status": "forced_gate_bypass_healthy",
        "ref": sys.argv[2],
        "digest": sys.argv[3],
        "base_manifest_sha256": sys.argv[4],
        "override_path": override_text,
        "override_sha256": expected_hash,
        "migration_gate_enforced": "false",
        "AI_FILTER_MAPPING_MIGRATION_ENFORCE_GATE": "0",
    }
    if any(fields.get(key) != value for key, value in expected.items()):
        raise ValueError("forced receipt does not match the active release")
    print(override_text)
    print(expected_hash)
except (OSError, UnicodeError, ValueError) as exc:
    print(f"ERROR: forced release override invalid; automatic recovery disabled: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY
    ) || return 1
    if [[ -n "$binding" ]]; then
        override_path=${binding%%$'\n'*}
        RELEASE_STATE_OVERRIDE_HASH=${binding#*$'\n'}
        RELEASE_STATE_OVERRIDE_ARGS=(-f "$override_path")
    fi
}

load_release_state() {
    local validate_manifest_services=${1:-1}
    local value actual_hash configured service found
    local -a state=() configured_services=()

    if [[ -L "$RELEASE_STATE_FILE" || ! -f "$RELEASE_STATE_FILE" || ! -r "$RELEASE_STATE_FILE" || ! -s "$RELEASE_STATE_FILE" ]]; then
        return 1
    fi
    while IFS= read -r value; do
        state[${#state[@]}]="$value"
    done < "$RELEASE_STATE_FILE"
    if [[ "${#state[@]}" -ne 4 ]]; then
        return 1
    fi
    for value in "${state[@]}"; do
        [[ -n "$value" && "$value" != *$'\r'* ]] || return 1
    done

    RELEASE_STATE_REF="${state[0]}"
    RELEASE_STATE_DIGEST="${state[1]}"
    RELEASE_STATE_MANIFEST_HASH="${state[2]}"
    RELEASE_STATE_HEALTH_SERVICES="${state[3]}"
    if [[ "$RELEASE_STATE_REF" == "latest" || "$RELEASE_STATE_REF" == *":latest" ]]; then
        return 1
    fi
    if [[ ! "$RELEASE_STATE_REF" =~ ^sha256:[0-9a-f]{64}$ && \
          ! "$RELEASE_STATE_REF" =~ ^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$ && \
          ! "$RELEASE_STATE_REF" =~ ^[A-Za-z0-9._:/-]+:v?[0-9][A-Za-z0-9._-]*$ ]]; then
        return 1
    fi
    [[ "$RELEASE_STATE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    [[ "$RELEASE_STATE_MANIFEST_HASH" =~ ^[0-9a-f]{64}$ ]] || return 1

    RELEASE_STATE_MANIFEST_FILE="${RELEASE_MANIFEST_DIR}/${RELEASE_STATE_MANIFEST_HASH}.compose.yml"
    if [[ -L "$RELEASE_STATE_MANIFEST_FILE" || ! -f "$RELEASE_STATE_MANIFEST_FILE" || ! -r "$RELEASE_STATE_MANIFEST_FILE" ]]; then
        return 1
    fi
    actual_hash=$(sha256sum -- "$RELEASE_STATE_MANIFEST_FILE") || return 1
    actual_hash=${actual_hash%% *}
    [[ "$actual_hash" == "$RELEASE_STATE_MANIFEST_HASH" ]] || return 1
    load_release_override || return 1

    IFS=' ' read -r -a configured_services <<< "$RELEASE_STATE_HEALTH_SERVICES"
    for service in "${configured_services[@]}"; do
        [[ "$service" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || return 1
    done
    (( ${#configured_services[@]} > 0 )) || return 1

    if [[ "$validate_manifest_services" == "1" ]]; then
        configured=$(
            IMAGE_REF="$RELEASE_STATE_DIGEST" \
                timeout --signal=TERM --kill-after=1s 7s \
                docker compose --project-directory "$AI_FILTER_ROOT" \
                -f "$RELEASE_STATE_MANIFEST_FILE" \
                ${RELEASE_STATE_OVERRIDE_ARGS[@]+"${RELEASE_STATE_OVERRIDE_ARGS[@]}"} config --services
        ) 2>/dev/null || return 1
        for service in "${configured_services[@]}"; do
            found=0
            while IFS= read -r value; do
                if [[ "$value" == "$service" ]]; then
                    found=1
                    break
                fi
            done <<< "$configured"
            (( found == 1 )) || return 1
        done
    elif [[ "$validate_manifest_services" != "0" ]]; then
        return 1
    fi
}

release_state_matches_snapshot() {
    [[ "$RELEASE_STATE_DIGEST" == "$AI_RELEASE_DIGEST" && \
       "$RELEASE_STATE_MANIFEST_HASH" == "$AI_RELEASE_MANIFEST_HASH" && \
       "$RELEASE_STATE_OVERRIDE_HASH" == "$AI_RELEASE_OVERRIDE_HASH" && \
       "$RELEASE_STATE_HEALTH_SERVICES" == "$AI_RELEASE_HEALTH_SERVICES" ]]
}

prepare_release_snapshot() {
    local lock_status
    exec 6>"$RELEASE_LOCK" || return 1
    if flock -s -w 1 6; then
        :
    else
        lock_status=$?
        (( lock_status == 1 )) && return 75
        return "$lock_status"
    fi
    if ! load_release_state; then
        flock -u 6
        return 1
    fi
    AI_RELEASE_DIGEST="$RELEASE_STATE_DIGEST"
    AI_RELEASE_MANIFEST_HASH="$RELEASE_STATE_MANIFEST_HASH"
    AI_RELEASE_HEALTH_SERVICES="$RELEASE_STATE_HEALTH_SERVICES"
    AI_RELEASE_MANIFEST_FILE="$RELEASE_STATE_MANIFEST_FILE"
    AI_RELEASE_OVERRIDE_HASH="$RELEASE_STATE_OVERRIDE_HASH"
    if ! resolve_release_image_ids "$AI_RELEASE_MANIFEST_FILE" \
        "$AI_RELEASE_DIGEST" "$AI_RELEASE_HEALTH_SERVICES"; then
        flock -u 6
        return 1
    fi
    flock -u 6
}

perform_probe() {
    local probe_kind=$1 compose_dir=$2 target_service=$3
    shift 3
    case "$probe_kind" in
        http)
            probe_http "$@"
            ;;
        compose-health)
            # Release-managed Compose probes are dispatched by run_probe so
            # the archived manifest and recorded digest are always explicit.
            return 64
            ;;
        tcp)
            probe_tcp "$1"
            ;;
        *)
            return 64
            ;;
    esac
}

run_probe() {
    local probe_kind=$1 compose_dir=$2 release_guard=$3 target_service=$4
    shift 4

    if [[ "$release_guard" == "release" ]]; then
        # Avoid false failures while deploy/rollback owns the lock. Re-read the
        # atomic release bundle under that lock and make sure it still matches
        # the snapshot used to enumerate services for this health run.
        (
            exec 7>"$RELEASE_LOCK"
            flock -s -w 1 7 || exit 75
            load_release_state 0 || exit 1
            release_state_matches_snapshot || exit 75
            case "$probe_kind" in
                compose-health)
                    probe_compose_health "$compose_dir" "$target_service" \
                        "$RELEASE_STATE_MANIFEST_FILE" "$RELEASE_STATE_DIGEST" \
                        "$(expected_release_image_id "$target_service")" \
                        "$(expected_release_mounts "$target_service")"
                    ;;
                *)
                    perform_probe "$probe_kind" "$compose_dir" "$target_service" "$@"
                    ;;
            esac
        )
        return $?
    fi

    perform_probe "$probe_kind" "$compose_dir" "$target_service" "$@"
}

begin_recovery_attempt() {
    local key=$1 recovery_file=$2 display_name=$3 service=$4
    # Maintenance may have started since the initial probe. Check again at the
    # actual recovery boundary (under release.lock for managed services).
    if [[ -e "$MAINTENANCE_FILE" || -L "$MAINTENANCE_FILE" || \
          -e "${STATE_DIR}/${key}.maintenance" || -L "${STATE_DIR}/${key}.maintenance" ]]; then
        log "INFO: ${display_name} recovery deferred by maintenance sentinel"
        return 75
    fi
    # Persist only an attempt that is about to run. Keep it even when Docker
    # fails or times out, to prevent a restart storm on the next minute.
    if ! write_uint "$recovery_file" "$(date +%s)"; then
        log "ERROR: recovery skipped because the cooldown state could not be persisted"
        return 1
    fi
    recovery_performed=1
    log "RECOVER: reconciling only ${display_name} target service: ${service}"
}

reconcile_recorded_service() {
    local compose_dir=$1 service=$2 key=$3 recovery_file=$4 display_name=$5
    local command_timeout_seconds=110

    # The API has a 45-second graceful stop window. Compose up returns once the
    # replacement container is created; application readiness is verified by
    # check_service below. Keep this command plus the API's 90-second readiness
    # window inside the health script's 360-second total deadline.
    if [[ "$service" == "ai-filter-api" ]]; then
        command_timeout_seconds=55
    fi
    load_release_state 0 || return 1
    release_state_matches_snapshot || return 75
    begin_recovery_attempt "$key" "$recovery_file" "$display_name" "$service" || return $?
    # A plain restart preserves drifted image/config; reconcile exactly the
    # manifest, override and digest revalidated under the exclusive lock.
    timeout --signal=TERM --kill-after=5s "${command_timeout_seconds}s" \
        env IMAGE_REF="$RELEASE_STATE_DIGEST" \
        docker compose --project-directory "$compose_dir" \
        -f "$RELEASE_STATE_MANIFEST_FILE" \
        ${RELEASE_STATE_OVERRIDE_ARGS[@]+"${RELEASE_STATE_OVERRIDE_ARGS[@]}"} \
        up -d --no-deps --force-recreate --pull never "$service" >/dev/null 2>&1
}

restart_compose_service() {
    local compose_dir=$1 release_guard=$2 service=$3 key=$4 recovery_file=$5 display_name=$6
    local restart_status
    if [[ "$release_guard" == "release" ]]; then
        # release.sh takes an exclusive lock on the same inode. A health run
        # must never race a deployment or rollback. Run in this shell so the
        # one-attempt budget changes only after the recheck succeeds.
        exec 8>"$RELEASE_LOCK" || return 1
        if flock -w 1 8; then
            reconcile_recorded_service "$compose_dir" "$service" "$key" "$recovery_file" "$display_name"
            restart_status=$?
        else
            restart_status=75
        fi
        exec 8>&-
        return "$restart_status"
    fi

    if [[ ! -f "${compose_dir}/docker-compose.yml" ]]; then
        log "ERROR: Compose file is missing under ${compose_dir}"
        return 1
    fi
    begin_recovery_attempt "$key" "$recovery_file" "$display_name" "$service" || return $?
    (
        cd "$compose_dir" || exit 1
        timeout --signal=TERM --kill-after=3s 20s \
            docker compose restart "$service"
    ) >/dev/null 2>&1
}

check_service() {
    local key=$1 display_name=$2 compose_dir=$3 release_guard=$4 target_service=$5 probe_kind=$6
    shift 6
    local failures_file="${STATE_DIR}/${key}.failures"
    local recovery_file="${STATE_DIR}/${key}.last-recovery"
    local failures now last_recovery elapsed attempt probe_status restart_status
    local post_restart_attempts=3
    local post_restart_deadline=0

    failures=$(read_uint "$failures_file")
    if [[ -e "${STATE_DIR}/${key}.maintenance" ]]; then
        if (( failures > 0 )); then
            write_uint "$failures_file" 0
        fi
        throttled_log "${key}.maintenance" 600 \
            "INFO: ${display_name} probe paused by per-service maintenance sentinel"
        return 0
    fi
    run_probe "$probe_kind" "$compose_dir" "$release_guard" "$target_service" "$@"
    probe_status=$?
    if (( probe_status == 0 )); then
        if (( failures > 0 )); then
            log "OK: ${display_name} healthy again; clearing ${failures} recorded failure(s)"
            write_uint "$failures_file" 0
        fi
        return 0
    fi
    if (( probe_status == 75 )); then
        throttled_log "${key}.release-busy" 600 \
            "INFO: ${display_name} probe deferred while a release command holds release.lock"
        return 0
    fi

    overall_status=1
    failures=$((failures + 1))
    write_uint "$failures_file" "$failures"
    log "WARN: ${display_name} health probe failed (${failures}/${FAILURE_THRESHOLD})"

    if (( failures < FAILURE_THRESHOLD )); then
        return 1
    fi

    now=$(date +%s)
    last_recovery=$(read_uint "$recovery_file")
    elapsed=$((now - last_recovery))
    if (( elapsed < RECOVERY_COOLDOWN_SECONDS )); then
        throttled_log "${key}.cooldown" 600 \
            "WARN: ${display_name} recovery suppressed by ${RECOVERY_COOLDOWN_SECONDS}s cooldown"
        return 1
    fi

    if (( recovery_performed > 0 )); then
        throttled_log "${key}.recovery-budget" 600 \
            "WARN: ${display_name} recovery deferred; this run already attempted one recovery"
        return 1
    fi

    restart_compose_service "$compose_dir" "$release_guard" "$target_service" \
        "$key" "$recovery_file" "$display_name"
    restart_status=$?
    if (( restart_status == 75 && recovery_performed == 0 )); then
        log "INFO: ${display_name} recovery deferred because the active release changed, release.lock is busy, or maintenance started"
        return 1
    fi
    if (( restart_status != 0 )); then
        log "ERROR: targeted recovery command failed for ${display_name}"
        return 1
    fi

    # A fresh API process initializes the existing database before Gunicorn is
    # ready. Production measurements put that path near 46 seconds, so allow
    # the same 90-second window advertised by Compose's start_period. Other
    # services retain the short verification loop.
    if [[ "$target_service" == "ai-filter-api" ]]; then
        post_restart_attempts=0
        post_restart_deadline=$(($(date +%s) + 90))
    fi
    attempt=0
    while true; do
        if (( post_restart_deadline > 0 )); then
            (( $(date +%s) < post_restart_deadline )) || break
        else
            (( attempt < post_restart_attempts )) || break
        fi
        attempt=$((attempt + 1))
        sleep 2
        run_probe "$probe_kind" "$compose_dir" "$release_guard" "$target_service" "$@"
        probe_status=$?
        if (( probe_status == 0 )); then
            log "OK: ${display_name} recovered after targeted reconciliation"
            write_uint "$failures_file" 0
            return 0
        fi
        if (( probe_status == 75 )); then
            log "INFO: ${display_name} post-restart verification deferred because the active release changed"
            return 1
        fi
    done

    log "ERROR: ${display_name} remains unhealthy after targeted reconciliation"
    return 1
}

check_reading_surface() {
    # Read-only replacement for the retired Glance self-check. Data freshness
    # is reported from the home contract; it never triggers recovery/restart.
    local page_url="${HEALTH_READING_PAGE_URL:-}" api_url="${HEALTH_READING_API_URL:-}"
    local page_file api_file page_code api_code api_state page_ok=0
    if [[ -z "$page_url" && -z "$api_url" ]]; then
        throttled_log "reading-surface.unconfigured" 3600 "INFO: reading surface check not configured"
        return 0
    fi
    if [[ -z "$page_url" || -z "$api_url" ]]; then
        overall_status=1
        throttled_log "reading-surface.partial" 600 "ERROR: reading surface check requires both page and API URLs"
        return 1
    fi
    page_file="${STATE_DIR}/.reading-page.$$"
    api_file="${STATE_DIR}/.reading-api.$$"
    page_code=$(timeout --signal=TERM --kill-after=1s 8s \
        curl --silent --show-error --noproxy '*' --max-redirs 0 --connect-timeout 2 --max-time 6 \
        --output "$page_file" --write-out '%{http_code}' "$page_url" 2>/dev/null) || page_code="000"
    if [[ "$page_code" == "200" ]] && \
       grep -qF '<base href="/reading/">' "$page_file" 2>/dev/null && \
       grep -qF 'config.js' "$page_file" 2>/dev/null && \
       grep -qF '/reading/assets/' "$page_file" 2>/dev/null && \
       grep -qF 'id="app"' "$page_file" 2>/dev/null; then
        page_ok=1
    fi
    api_code=$(timeout --signal=TERM --kill-after=1s 8s \
        curl --silent --show-error --noproxy '*' --max-redirs 0 --connect-timeout 2 --max-time 6 \
        --output "$api_file" --write-out '%{http_code}' "$api_url" 2>/dev/null) || api_code="000"
    api_state=$(python3 - "$api_code" "$api_file" <<'PY2'
import datetime, json, math, re, sys, unicodedata
from urllib.parse import unquote, urlsplit
code, path = sys.argv[1], sys.argv[2]

def result(kind, detail=""):
    print(kind + ((" " + detail) if detail else ""))
    raise SystemExit(0)

def invalid():
    result("invalid")

if code not in {"200", "503"}:
    invalid()
try:
    with open(path, encoding="utf-8") as stream:
        raw = stream.read(262145)
except (OSError, UnicodeError):
    invalid()
if len(raw) > 262144 or not raw.strip() or raw.lstrip().startswith("<"):
    invalid()
try:
    data = json.loads(raw)
except (json.JSONDecodeError, ValueError):
    invalid()

TIMESTAMP = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})$")
DATE_ONLY = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
STATES = {"ready", "stale", "unavailable"}
INGESTION = {"complete", "incomplete", "noop", "unknown", None}
SENSITIVE = ("apikey", "accesskey", "token", "authorization", "password", "passwd", "secret", "signature", "credential", "session", "jwt", "bearer")
PRIVATE_SOURCE = re.compile(r"(?:\b[a-z][a-z0-9+.-]*\s*:\s*[/\\]{2}|^\s*[/\\]{2}|^\s*[a-z][a-z0-9+.-]*:\S|\b(?:api[-_ ]?key|access[-_ ]?token|authorization|password|secret|token|key|bearer|cookie|session(?:id)?|jwt)\s*[=:]|(?:密钥|密码|令牌)\s*[=:：]|\bbearer\s+\S+)", re.I)
PRIVATE_HOST = re.compile(r"^(?:localhost|rsshub|ai-filter-web|127\.0\.0\.1|::1)(?::\d+)?$", re.I)

def is_obj(value):
    return isinstance(value, dict)

def exact(value, required, optional=()):
    if not is_obj(value):
        return False
    keys = set(value)
    return all(key in value for key in required) and keys <= set(required) | set(optional)

def nonempty(value):
    return isinstance(value, str) and bool(value.strip())

def nonneg_int(value):
    return type(value) is int and value >= 0

def score(value):
    return type(value) in (int, float) and math.isfinite(float(value)) and 0 <= float(value) <= 10

def timestamp(value):
    if not isinstance(value, str):
        return None
    match = TIMESTAMP.fullmatch(value)
    if not match:
        return None
    year, month, day, hour, minute, second = map(int, match.group(1, 2, 3, 4, 5, 6))
    zone = match.group(8)
    try:
        base = datetime.datetime(year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    if hour > 23 or minute > 59 or second > 59:
        return None
    if zone != "Z":
        off_h, off_m = int(zone[1:3]), int(zone[4:6])
        if off_h > 14 or off_m > 59:
            return None
        offset = datetime.timedelta(hours=off_h, minutes=off_m)
        base = base - offset if zone[0] == "+" else base + offset
    fraction = match.group(7) or ""
    micro = int((fraction + "000000")[:6]) if fraction else 0
    return int(base.timestamp() * 1000) + micro // 1000

def date_only(value):
    if not isinstance(value, str):
        return False
    match = DATE_ONLY.fullmatch(value)
    if not match:
        return False
    try:
        datetime.date(*map(int, match.groups()))
    except ValueError:
        return False
    return True

def valid_uuid(value):
    return value is None or (isinstance(value, str) and UUID.fullmatch(value) is not None)

SENSITIVE_QUERY_WORDS = (
    "apikey", "accesskey", "token", "authorization", "password", "passwd",
    "secret", "signature", "credential", "session", "jwt", "bearer",
)

def sensitive_query_key(key):
    decoded = key
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if "%" in decoded:
        return True
    normalized = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", decoded).lower())
    return normalized in {"key", "sig", "auth"} or any(
        word in normalized for word in SENSITIVE_QUERY_WORDS
    )

def private_hostname(hostname):
    host = (hostname or "").lower().rstrip(".")
    if not host or "%" in host:
        return True
    if host == "localhost" or any(
        host.endswith(suffix)
        for suffix in (".localhost", ".local", ".internal", ".lan", ".home", ".localdomain")
    ):
        return True
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", bare, re.I):
        try:
            parts = [
                int(part, 16) if part.lower().startswith("0x") else int(part, 10)
                for part in bare.split(".")
            ]
        except ValueError:
            return True
        if len(parts) != 4 or any(part < 0 or part > 255 for part in parts):
            return True
        first, second, third = parts[:3]
        if first in (0, 10, 127) or first >= 224:
            return True
        if first == 100 and 64 <= second <= 127: return True
        if first == 169 and second == 254: return True
        if first == 172 and 16 <= second <= 31: return True
        if first == 192 and second == 168: return True
        if first == 192 and second == 0 and third == 0: return True
        if first == 198 and second in (18, 19): return True
        return False
    if ":" in bare:
        if bare in {"::", "::1"}:
            return True
        lower = bare.lower()
        if lower.startswith(("fc", "fd", "fe80", "ff")):
            return True
        return re.fullmatch(r"[0-9a-f:]+", lower) is None
    return "." not in host

def public_url(value):
    if not isinstance(value, str) or not value or re.search(r"\s", value):
        return False
    if not re.match(r"^https?://", value, re.I):
        return False
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() not in {"http", "https"} or not host:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if private_hostname(host):
        return False
    for component in (parts.query, parts.fragment):
        if not component:
            continue
        for parameter in component.replace(";", "&").split("&"):
            if parameter and sensitive_query_key(parameter.split("=", 1)[0]):
                return False
    return True

def public_source(value):
    if not isinstance(value, str) or not value.strip():
        return False
    decoded = value
    for _ in range(2):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        return False
    if PRIVATE_SOURCE.search(decoded) or PRIVATE_HOST.fullmatch(decoded.strip()):
        return False
    return True

def article_ref(value):
    if not exact(value, ("title", "url", "source", "first_seen_at")):
        return False
    return nonempty(value["title"]) and public_url(value["url"]) and public_source(value["source"]) and timestamp(value["first_seen_at"]) is not None

def news_data(value):
    if not exact(value, ("fresh_count", "fallback_count", "items")):
        return False
    if not nonneg_int(value["fresh_count"]) or not nonneg_int(value["fallback_count"]):
        return False
    items = value["items"]
    if not isinstance(items, list) or len(items) > 15:
        return False
    for item in items:
        if not exact(item, ("event_id", "title", "url", "source", "first_seen_at", "importance_score", "direction", "section"), ("event_version", "reason", "uncertainty")):
            return False
        if not valid_uuid(item["event_id"]) or not nonempty(item["title"]) or not public_url(item["url"]) or not public_source(item["source"]):
            return False
        if timestamp(item["first_seen_at"]) is None or not score(item["importance_score"]) or not nonempty(item["direction"]) or not nonempty(item["section"]):
            return False
        if "event_version" in item and item["event_version"] is not None and not nonneg_int(item["event_version"]):
            return False
        if "reason" in item and item["reason"] is not None and not isinstance(item["reason"], str):
            return False
        if "uncertainty" in item and item["uncertainty"] is not None and not isinstance(item["uncertainty"], str):
            return False
    return True

def briefing_data(value):
    if not exact(value, ("period_hours", "themes"), ("market_background",)):
        return False
    hours = value["period_hours"]
    if type(hours) not in (int, float) or not math.isfinite(float(hours)) or not 0 < float(hours) <= 720:
        return False
    themes = value["themes"]
    if not isinstance(themes, list):
        return False
    for theme in themes:
        if not exact(theme, ("theme_display_name", "importance", "direction", "source_confirmation", "articles")):
            return False
        if not nonempty(theme["theme_display_name"]) or not score(theme["importance"]) or not nonempty(theme["direction"]) or not isinstance(theme["source_confirmation"], str):
            return False
        articles = theme["articles"]
        if not isinstance(articles, list) or not articles or not all(article_ref(item) for item in articles):
            return False
    if "market_background" in value:
        background = value["market_background"]
        if not isinstance(background, list):
            return False
        for item in background:
            if not exact(item, ("label",), ("value", "change_pct", "direction", "note")):
                return False
            if not nonempty(item["label"]):
                return False
            if "value" in item and item["value"] is not None and not isinstance(item["value"], str): return False
            if "change_pct" in item and item["change_pct"] is not None and (type(item["change_pct"]) not in (int, float) or not math.isfinite(float(item["change_pct"]))): return False
            if "direction" in item and item["direction"] not in (None, "up", "down", "flat"): return False
            if "note" in item and item["note"] is not None and not isinstance(item["note"], str): return False
    return True

def event_change_item(value):
    if not exact(value, ("event_id", "title", "block", "correction_kind", "change", "priority", "latest_at", "companies", "sources"), ("block_label", "background_note")):
        return False
    if not valid_uuid(value["event_id"]) or not nonempty(value["title"]) or not nonempty(value["block"]) or not isinstance(value["correction_kind"], str) or not nonempty(value["change"]):
        return False
    if "block_label" in value and not nonempty(value["block_label"]): return False
    if "background_note" in value and not isinstance(value["background_note"], str): return False
    if not score(value["priority"]) or timestamp(value["latest_at"]) is None: return False
    if not isinstance(value["companies"], list) or not all(nonempty(x) for x in value["companies"]): return False
    sources = value["sources"]
    if not isinstance(sources, list) or not sources: return False
    for source in sources:
        if not exact(source, ("url", "publisher"), ("observed_at",)): return False
        if not public_url(source["url"]) or not public_source(source["publisher"]): return False
        if "observed_at" in source and timestamp(source["observed_at"]) is None: return False
    return True

def event_changes_data(value):
    if not exact(value, ("report_date", "week", "cutoff", "data_state", "highlights", "corrections"), ("data_state_label", "stale")):
        return False
    if not date_only(value["report_date"]) or not date_only(value["week"]) or timestamp(value["cutoff"]) is None or not nonempty(value["data_state"]):
        return False
    if "data_state_label" in value and not isinstance(value["data_state_label"], str): return False
    if "stale" in value and not isinstance(value["stale"], bool): return False
    highlights, corrections = value["highlights"], value["corrections"]
    if not isinstance(highlights, list) or len(highlights) > 3 or not all(event_change_item(item) for item in highlights): return False
    if not isinstance(corrections, list) or len(corrections) > 2 or not all(event_change_item(item) for item in corrections): return False
    return True

VALIDATORS = {"news": news_data, "briefing": briefing_data, "event_changes": event_changes_data}

def validate_module(key, value):
    if not exact(value, ("state", "generated_at", "ingestion_state", "data")):
        return None, False
    state = value["state"]
    if not isinstance(state, str) or state not in STATES:
        return None, False
    ingestion = value["ingestion_state"]
    if ingestion is not None and (
        not isinstance(ingestion, str) or ingestion not in INGESTION
    ):
        return None, False
    generated = value["generated_at"]
    if generated is not None and timestamp(generated) is None:
        return None, False
    if state == "unavailable":
        if value["data"] is not None:
            return None, False
        return state, False
    if timestamp(generated) is None:
        return None, False
    if value["data"] is None or not VALIDATORS[key](value["data"]):
        return None, False
    return state, True

if not exact(data, ("schema_version", "as_of", "modules")):
    invalid()
if type(data["schema_version"]) is not int or data["schema_version"] != 1:
    invalid()
as_of = data["as_of"]
as_of_epoch = timestamp(as_of) if as_of is not None else None
if as_of is not None and as_of_epoch is None:
    invalid()
modules = data["modules"]
expected = ("news", "briefing", "event_changes")
if not exact(modules, expected):
    invalid()
states = {}
usable_generated = []
for key in expected:
    state, usable = validate_module(key, modules[key])
    if state is None:
        invalid()
    states[key] = "%s/%s" % (state, modules[key]["ingestion_state"] or "-")
    if usable:
        usable_generated.append(timestamp(modules[key]["generated_at"]))
if not usable_generated:
    if as_of is not None:
        invalid()
else:
    if as_of is None or as_of_epoch is None or as_of_epoch != max(usable_generated):
        invalid()
detail = ",".join("%s=%s" % (key, states[key]) for key in expected)
readable = [key for key in expected if modules[key]["state"] != "unavailable"]
stale = [key for key in expected if modules[key]["state"] == "stale"]
if code == "503":
    if readable:
        invalid()
    result("unavailable")
if not readable:
    invalid()
if len(readable) < len(expected):
    result("partial", detail)
if stale:
    result("stale", detail)
result("complete", detail)
PY2
)
    rm -f -- "$page_file" "$api_file"
    if (( page_ok != 1 )); then
        overall_status=1
        throttled_log "reading-surface.page" 600 "WARN: reading page check failed (HTTP ${page_code}); shell marker missing or not 200"
        return 1
    fi
    case "$api_state" in
        complete\ *)
            throttled_log "reading-surface.data.complete" 1800 \
                "INFO: reading surface available (complete); ${api_state#complete }"
            ;;
        partial\ *)
            throttled_log "reading-surface.data.partial" 1800 \
                "INFO: reading surface available (partial degraded; data state only; no restart); ${api_state#partial }"
            ;;
        stale\ *)
            throttled_log "reading-surface.data.stale" 1800 \
                "INFO: reading surface available (stale; data state only; no restart); ${api_state#stale }"
            ;;
        unavailable)
            throttled_log "reading-surface.data.unavailable" 1800 \
                "INFO: reading page available; home API contract all unavailable (data state only; no restart)"
            ;;
        *)
            overall_status=1
            throttled_log "reading-surface.api" 600 \
                "WARN: reading API check failed (HTTP ${api_code}); invalid contract or unexpected response"
            return 1
            ;;
    esac
    return 0
}

check_mihomo_systemd() {
    # systemd owns restart policy. Cron only observes ActiveState and never
    # probes Telegram or starts/restarts mihomo itself.
    if timeout --signal=TERM --kill-after=1s 4s \
        systemctl is-active --quiet mihomo.service >/dev/null 2>&1; then
        return 0
    fi
    overall_status=1
    throttled_log "mihomo" "$MIHOMO_ALERT_INTERVAL_SECONDS" \
        "WARN: mihomo.service is not active; recovery is delegated to systemd"
    return 1
}

release_service_key() {
    # Preserve the existing counter/cooldown files for the current topology;
    # unknown services from an older rollback manifest get a deterministic,
    # already-validated filename.
    case "$1" in
        redis) printf '%s\n' "ai-redis" ;;
        rsshub) printf '%s\n' "ai-rsshub" ;;
        ai-filter-api) printf '%s\n' "ai-api" ;;
        ai-filter-worker) printf '%s\n' "ai-worker" ;;
        ai-filter-web) printf '%s\n' "ai-gateway" ;;
        *) printf 'ai-release-%s\n' "$1" ;;
    esac
}

if [[ -e "$MAINTENANCE_FILE" ]]; then
    shopt -s nullglob
    for failures_file in "${STATE_DIR}"/*.failures; do
        write_uint "$failures_file" 0
    done
    shopt -u nullglob
    throttled_log "global-maintenance" 600 \
        "INFO: health recovery paused by maintenance sentinel: ${MAINTENANCE_FILE}"
    exit 0
fi

check_mihomo_systemd

# External services retain host HTTP probes. AI-Filter services are enumerated
# from current.state and checked through the exact archived Compose manifest.
check_service "external-rsshub" "external RSSHub" "/root/rsshub" "none" "rsshub" \
    "http" "1200" "/healthz" "172.17.0.1"

prepare_release_snapshot
release_snapshot_status=$?
if (( release_snapshot_status == 0 )); then
    declare -a ai_release_services=()
    IFS=' ' read -r -a ai_release_services <<< "$AI_RELEASE_HEALTH_SERVICES"
    for release_service in "${ai_release_services[@]}"; do
        check_service "$(release_service_key "$release_service")" \
            "AI-Filter ${release_service}" "$AI_FILTER_ROOT" "release" \
            "$release_service" "compose-health"
    done
elif (( release_snapshot_status == 75 )); then
    throttled_log "ai-release-busy" 600 \
        "INFO: AI-Filter release probes deferred while release.lock is busy"
else
    overall_status=1
    throttled_log "ai-release-state" 600 \
        "ERROR: AI-Filter current.state or archived release manifest is invalid"
fi

check_reading_surface
check_service "miniflux" "Miniflux" "/root/miniflux" "none" "miniflux" \
    "http" "8888" "/healthcheck" "172.17.0.1"

exit "$overall_status"
