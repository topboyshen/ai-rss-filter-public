#!/bin/sh
# Validate the retained previous release, retain current hashed assets and
# switch atomically. Usage: rollback-static.sh <release-root>
set -eu
if [ "$#" -ne 1 ]; then
  echo "usage: $0 <release-root>" >&2
  exit 64
fi
exec python3 "$(dirname "$0")/static_release.py" rollback "$1"
