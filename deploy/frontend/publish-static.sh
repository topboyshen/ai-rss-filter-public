#!/bin/sh
# Verify a built frontend artifact and publish it atomically with the previous
# release retained. Usage: publish-static.sh <built-dist> <release-root>
set -eu
if [ "$#" -ne 2 ]; then
  echo "usage: $0 <built-dist> <release-root>" >&2
  exit 64
fi
dist=$1
root=$2
[ -f "$dist/index.html" ] && [ -f "$dist/build-info.json" ] || { echo "missing build-info.json or index.html" >&2; exit 1; }
digest=$(python3 - "$dist" <<'PY'
import hashlib, json, sys
from pathlib import Path
dist = Path(sys.argv[1]).resolve()
info = json.loads((dist / "build-info.json").read_text(encoding="utf-8"))
files = info.get("files")
if not isinstance(files, list) or not files:
    raise SystemExit("build-info files missing")
lines = []
for entry in sorted(files, key=lambda item: item["path"]):
    rel = Path(entry["path"])
    if rel.is_absolute() or ".." in rel.parts:
        raise SystemExit("unsafe build-info path")
    data = (dist / rel).read_bytes()
    if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise SystemExit(f"artifact mismatch: {rel}")
    lines.append(f"{entry['sha256']}  {entry['path']}\n")
actual = hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()
if actual != info.get("artifact_digest"):
    raise SystemExit("artifact digest mismatch")
print(actual)
PY
)
[ -n "$digest" ] || exit 1
mkdir -p "$root/releases"
release="$root/releases/$digest"
if [ ! -d "$release" ]; then
  tmp="$root/releases/.tmp-$digest-$$"
  rm -rf "$tmp"
  mkdir -p "$tmp"
  cp -R "$dist"/. "$tmp"/
  # Keep previous hashed assets available for already-open tabs.
  if [ -L "$root/current" ] && [ -d "$root/current/assets" ] && [ -d "$tmp/assets" ]; then
    cp -Rn "$root/current/assets"/. "$tmp/assets"/ 2>/dev/null || true
  fi
  chmod -R a+rX "$tmp"
  mv "$tmp" "$release"
fi
previous=""
if [ -L "$root/current" ]; then
  previous=$(readlink "$root/current")
fi
ln -sfn "releases/$digest" "$root/current"
if [ -n "$previous" ] && [ "$previous" != "releases/$digest" ]; then
  ln -sfn "$previous" "$root/previous"
fi
echo "published $digest (previous=${previous:-none})"
