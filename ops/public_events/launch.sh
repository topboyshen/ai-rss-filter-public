#!/bin/bash
set -eu
# Usage: launch.sh <container name> <read-only DB directory> <socket directory> <fixture|live>
app=$(cd "$(dirname "$0")" && pwd)
image=${PUBLIC_EVENTS_IMAGE_ID:?Set the locally validated application image ID}
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
case "$4" in
  fixture) policy=(--label public-events.fixture=yes --restart no) ;;
  live) policy=(--restart unless-stopped) ;;
  *) exit 2 ;;
esac
docker run -d --pull=never --name "$1" "${policy[@]}" \
 --network none --read-only --user 0:0 --cap-drop ALL --security-opt no-new-privileges \
 --pids-limit 48 --memory 520m --memory-swap 520m --cpus 0.85 --cpu-shares 128 \
 --log-opt max-size=2m --log-opt max-file=2 --tmpfs /tmp:rw,nosuid,noexec,nodev,size=32m \
 --mount "type=bind,src=$app,dst=/reader,readonly" --mount "type=bind,src=$2,dst=/source,readonly" \
 --mount "type=bind,src=$3,dst=/io" --env AI_FILTER_DB_PATH=/source/cache.db \
 --env AI_FILTER_CONFIG_PATH=/reader/empty.yaml --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONPATH=/app:/reader \
 --health-cmd='python -B /reader/health.py' --health-interval=30s --health-timeout=10s --health-start-period=12s --health-retries=3 \
 --entrypoint /usr/local/bin/gunicorn "$image" --no-control-socket -c /reader/reader_settings.py public_events:app
