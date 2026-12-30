#!/usr/bin/env bash
# Read-only verification for source syntax and installed host-asset drift.

set -uo pipefail

SOURCE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SYSTEMD_DIR="${OPS_SYSTEMD_DIR:-/etc/systemd/system}"
ROOT_SCRIPT_DIR="${OPS_ROOT_SCRIPT_DIR:-/root}"
LOCAL_SBIN_DIR="${OPS_LOCAL_SBIN_DIR:-/usr/local/sbin}"
LOGROTATE_DIR="${OPS_LOGROTATE_DIR:-/etc/logrotate.d}"
CRONTAB_FILE="${OPS_CRONTAB_FILE:-}"
SKIP_SYSTEMD_ANALYZE="${OPS_SKIP_SYSTEMD_ANALYZE:-0}"
SOURCE_ONLY=0
BEGIN_MARKER="# BEGIN AI_FILTER_MANAGED"
END_MARKER="# END AI_FILTER_MANAGED"
status=0
EXPECTED_UID="${OPS_EXPECTED_UID:-$(id -u)}"
EXPECTED_GID="${OPS_EXPECTED_GID:-$(id -g)}"

if [[ "${1:-}" == "--source-only" && "$#" -eq 1 ]]; then
    SOURCE_ONLY=1
elif [[ "$#" -ne 0 ]]; then
    printf 'Usage: %s [--source-only]\n' "$0" >&2
    exit 64
fi
case "$SKIP_SYSTEMD_ANALYZE" in 0|1) ;; *) exit 64 ;; esac

ok() { printf 'OK %s\n' "$1"; }
fail() { printf 'DRIFT %s\n' "$1" >&2; status=1; }

compare_asset() {
    local source=$1 target=$2 label=$3
    if [[ -f "$target" ]] && cmp -s -- "$source" "$target"; then
        ok "$label"
    else
        fail "$label"
    fi
}

verify_mode_owner() {
    local target=$1 expected_mode=$2 label=$3 metadata
    if stat --version >/dev/null 2>&1; then
        metadata=$(stat -c '%a %u %g' -- "$target" 2>/dev/null) || metadata=""
    else
        metadata=$(stat -f '%Lp %u %g' "$target" 2>/dev/null) || metadata=""
    fi
    if [[ "$metadata" == "$expected_mode $EXPECTED_UID $EXPECTED_GID" ]]; then
        ok "$label"
    else
        fail "$label"
    fi
}

for script in \
    "$SOURCE_ROOT/ops/install.sh" \
    "$SOURCE_ROOT/ops/verify.sh" \
    "$SOURCE_ROOT/deploy/health_check.sh"; do
    if bash -n "$script"; then ok "syntax:${script#${SOURCE_ROOT}/}"; else fail "syntax:${script#${SOURCE_ROOT}/}"; fi
done
if python3 - "$SOURCE_ROOT/ops/ai_filter_ops_check.py" "$SOURCE_ROOT/services/web_ingress_policy.py" <<'PY'
import pathlib
import sys
for filename in sys.argv[1:]:
    compile(pathlib.Path(filename).read_text(encoding="utf-8"), filename, "exec")
PY
then
    ok "syntax:ops/ai_filter_ops_check.py"
else
    fail "syntax:ops/ai_filter_ops_check.py"
fi

if python3 -IB - "$SOURCE_ROOT" <<'PYTHON'
import runpy
import sys
from pathlib import Path
root = Path(sys.argv[1])
load = runpy.run_path(str(root / "scripts" / "check_trading_calendar.py"))["load_calendar"]
load(root / "config" / "trading_calendar.json")
PYTHON
then
    ok "syntax:config/trading_calendar.json"
else
    fail "syntax:config/trading_calendar.json"
fi

if [[ "$SKIP_SYSTEMD_ANALYZE" == "0" ]]; then
    if command -v systemd-analyze >/dev/null 2>&1 && \
       systemd-analyze verify \
           "$SOURCE_ROOT"/ops/systemd/ai-filter-market-close{,-repair,-history}.{service,timer} >/dev/null; then
        ok "systemd-analyze"
    else
        fail "systemd-analyze"
    fi
fi

if (( SOURCE_ONLY == 1 )); then
    exit "$status"
fi

canonical_local_sbin=$(python3 - "$LOCAL_SBIN_DIR" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
if not path.is_absolute():
    raise SystemExit(1)
try:
    print(path.resolve(strict=False))
except (OSError, RuntimeError):
    raise SystemExit(1)
PY
) || canonical_local_sbin=""
if [[ -z "$canonical_local_sbin" || \
      "$LOCAL_SBIN_DIR" != "$canonical_local_sbin" || \
      -L "$LOCAL_SBIN_DIR" || \
      ( -e "$LOCAL_SBIN_DIR" && ! -d "$LOCAL_SBIN_DIR" ) ]]; then
    fail "path:local-sbin"
fi
if [[ -n "$canonical_local_sbin" ]]; then
    LOCAL_SBIN_DIR="$canonical_local_sbin"
fi
LIBEXEC_DIR="$(dirname "$LOCAL_SBIN_DIR")/libexec/ai-filter"

for group in "" repair history; do
    for type in service timer; do
        unit="ai-filter-market-close${group:+-$group}.$type"
        label="${group:+$group-}$type"
        compare_asset "$SOURCE_ROOT/ops/systemd/$unit" "$SYSTEMD_DIR/$unit" "systemd:$label"
        verify_mode_owner "$SYSTEMD_DIR/$unit" 644 "mode:systemd-$label"
    done
done
compare_asset "$SOURCE_ROOT/deploy/health_check.sh" \
    "$ROOT_SCRIPT_DIR/health_check.sh" "root-script:health"
compare_asset "$SOURCE_ROOT/ops/ai_filter_ops_check.py" \
    "$LOCAL_SBIN_DIR/ai-filter-ops-check" "local-sbin:ops-check"
if [[ ! -L "$(dirname "$LIBEXEC_DIR")" && ! -L "$LIBEXEC_DIR" && ! -L "$LIBEXEC_DIR/web_ingress_policy.py" ]]; then
    verify_mode_owner "$LIBEXEC_DIR" 700 "mode:libexec"
    compare_asset "$SOURCE_ROOT/services/web_ingress_policy.py" \
        "$LIBEXEC_DIR/web_ingress_policy.py" "libexec:web-ingress-policy"
    verify_mode_owner "$LIBEXEC_DIR/web_ingress_policy.py" 600 "mode:web-ingress-policy"
else
    fail "libexec:web-ingress-policy"
fi
calendar="${OPS_CONFIG_DIR:-/etc/ai-filter}/trading_calendar.json"
if [[ -L "$calendar" ]]; then
    fail "config:trading-calendar"
else
    compare_asset "$SOURCE_ROOT/config/trading_calendar.json" "$calendar" "config:trading-calendar"
    verify_mode_owner "$calendar" 600 "mode:trading-calendar"
fi
compare_asset "$SOURCE_ROOT/ops/logrotate/ai-filter" \
    "$LOGROTATE_DIR/ai-filter" "logrotate:ai-filter"
verify_mode_owner "$ROOT_SCRIPT_DIR/health_check.sh" 700 "mode:health-script"
verify_mode_owner "$LOCAL_SBIN_DIR/ai-filter-ops-check" 700 "mode:ops-check"
verify_mode_owner "$LOGROTATE_DIR/ai-filter" 644 "mode:logrotate"
verify_mode_owner "${OPS_CONFIG_DIR:-/etc/ai-filter}/ops-monitor.env" 600 "mode:ops-config"

actual_cron=$(mktemp)
actual_block=$(mktemp)
trap 'rm -f -- "$actual_cron" "$actual_block"' EXIT
if [[ -n "$CRONTAB_FILE" ]]; then
    [[ -r "$CRONTAB_FILE" ]] && cat -- "$CRONTAB_FILE" > "$actual_cron"
else
    crontab -l > "$actual_cron" 2>/dev/null || true
fi
if awk -v begin="$BEGIN_MARKER" -v end="$END_MARKER" '
    $0 == begin { capture=1 }
    capture { print }
    !capture && !/^[[:space:]]*#/ && /(run_db_maintenance\.py|maintenance_gate\.py|backup_system\.sh|ai-filter-restore-drill)/ { retired=1 }
    $0 == end { capture=0; found=1 }
    END { if (!found || retired) exit 1 }
' "$actual_cron" > "$actual_block" && \
    cmp -s -- "$SOURCE_ROOT/ops/cron/ai-filter.crontab" "$actual_block"; then
    ok "crontab:managed-block"
else
    fail "crontab:managed-block"
fi

exit "$status"
