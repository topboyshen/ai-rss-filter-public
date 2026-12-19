#!/bin/sh
# Atomically switch the static site back to the retained previous release.
# Usage: rollback-static.sh <release-root>
set -eu
if [ "$#" -ne 1 ]; then
  echo "usage: $0 <release-root>" >&2
  exit 64
fi
root=$1
[ -L "$root/current" ] && [ -L "$root/previous" ] || { echo "no previous release" >&2; exit 1; }
current=$(readlink "$root/current")
previous=$(readlink "$root/previous")
[ -d "$root/$previous" ] || { echo "previous release missing" >&2; exit 1; }
ln -sfn "$previous" "$root/current"
ln -sfn "$current" "$root/previous"
echo "rolled back to $previous (retained=$current)"
