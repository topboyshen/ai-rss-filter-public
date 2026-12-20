#!/bin/sh
# Verify an API-only built frontend artifact and publish it atomically with the
# previous release and retained hashed assets. Usage: publish-static.sh <dist> <release-root>
set -eu
if [ "$#" -ne 2 ]; then
  echo "usage: $0 <built-dist> <release-root>" >&2
  exit 64
fi
exec python3 "$(dirname "$0")/static_release.py" publish "$1" "$2"
