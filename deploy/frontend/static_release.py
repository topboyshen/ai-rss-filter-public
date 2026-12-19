"""Atomic static release publishing and rollback for the isolated frontend sample.

Manifest files are verified against build-info.json; /config.js is treated as
deployment-owned runtime configuration (it must exist as a regular file but is
not part of the immutable artifact digest); extra files under assets/ are
managed retained assets from previously published releases.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile

BUILD_INFO = "build-info.json"
RUNTIME_CONFIG = "config.js"
FORBIDDEN_MARKERS = (
    "交互样稿",
    "合成数据",
    "合成原文",
    "阅读样例",
    "example.invalid",
    "scenario-select",
    "demo-bar",
    "SyntheticHomeSource",
    "SyntheticRadarSource",
)
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_MANIFEST_FILES = {"index.html", "theme-init.js"}


class ReleaseError(RuntimeError):
    """A release failed validation, retention or switching safely."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_digest(entries: list[dict]) -> str:
    lines = "".join(
        f"{entry['sha256']}  {entry['path']}\n"
        for entry in sorted(entries, key=lambda item: item["path"])
    )
    return _sha256(lines.encode("utf-8"))


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ReleaseError("unsafe build-info path")
    rel = PurePosixPath(value)
    if rel.is_absolute() or ".." in rel.parts or str(rel) != value:
        raise ReleaseError("unsafe build-info path")
    return value


def _regular_file(path: Path, label: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise ReleaseError(f"missing {label}: {path}") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ReleaseError(f"{label} must be a regular file: {path}")
    return path


def _walk_regular_files(directory: Path, label: str) -> list[str]:
    if not directory.is_dir() or directory.is_symlink():
        raise ReleaseError(f"{label} is not a regular directory")
    files: list[str] = []
    for base, dirs, names in os.walk(directory, followlinks=False):
        base_path = Path(base)
        for name in dirs:
            child = base_path / name
            if child.is_symlink():
                raise ReleaseError(f"{label} contains a symlink: {child.relative_to(directory)}")
        for name in names:
            full = base_path / name
            info = full.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ReleaseError(f"{label} contains a non-regular file: {full.relative_to(directory)}")
            files.append(full.relative_to(directory).as_posix())
    return sorted(files)


def _read_build_info(directory: Path) -> tuple[dict, list[dict], dict[str, dict]]:
    path = _regular_file(directory / BUILD_INFO, "build-info.json")
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseError("build-info.json is invalid JSON") from exc
    if not isinstance(info, dict):
        raise ReleaseError("build-info.json must be an object")
    if info.get("schema_version") != 1:
        raise ReleaseError("build-info schema_version must be 1")
    if info.get("data_source") != "api" or info.get("mode") != "api":
        raise ReleaseError("release artifact must be the api build (mock artifacts are rejected)")
    if info.get("runtime_config") != RUNTIME_CONFIG:
        raise ReleaseError("build-info must declare runtime_config=config.js")
    digest = info.get("artifact_digest")
    if not isinstance(digest, str) or not HEX64_RE.fullmatch(digest):
        raise ReleaseError("build-info artifact_digest is invalid")
    raw_files = info.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise ReleaseError("build-info files missing")
    entries: list[dict] = []
    by_path: dict[str, dict] = {}
    for raw in raw_files:
        if not isinstance(raw, dict):
            raise ReleaseError("build-info file entry is invalid")
        rel = _safe_relative(raw.get("path"))
        if rel in {BUILD_INFO, RUNTIME_CONFIG}:
            raise ReleaseError(f"build-info must not list {rel}")
        if rel in by_path:
            raise ReleaseError(f"duplicate build-info path: {rel}")
        size = raw.get("bytes")
        sha = raw.get("sha256")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ReleaseError(f"invalid byte size for {rel}")
        if not isinstance(sha, str) or not HEX64_RE.fullmatch(sha):
            raise ReleaseError(f"invalid sha256 for {rel}")
        entry = {"path": rel, "bytes": size, "sha256": sha}
        entries.append(entry)
        by_path[rel] = entry
    if not REQUIRED_MANIFEST_FILES.issubset(by_path):
        raise ReleaseError("release artifact is missing required index.html or theme-init.js")
    if not any(rel.startswith("assets/") for rel in by_path):
        raise ReleaseError("release artifact has no hashed assets")
    if _manifest_digest(entries) != digest:
        raise ReleaseError("artifact digest mismatch")
    return info, entries, by_path


def _validate_manifest_content(
    directory: Path,
    by_path: dict[str, dict],
    *,
    source: bool,
) -> None:
    for rel, entry in by_path.items():
        path = _regular_file(directory / rel, f"manifest file {rel}")
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ReleaseError(f"cannot read manifest file {rel}") from exc
        if len(data) != entry["bytes"] or _sha256(data) != entry["sha256"]:
            raise ReleaseError(f"artifact mismatch: {rel}")
        for marker in FORBIDDEN_MARKERS:
            if marker.encode("utf-8") in data:
                raise ReleaseError(f"{rel} contains forbidden mock marker: {marker}")
    _regular_file(directory / RUNTIME_CONFIG, "runtime config.js")
    files = _walk_regular_files(directory, "artifact directory")
    allowed = set(by_path) | {BUILD_INFO, RUNTIME_CONFIG}
    for rel in files:
        if rel in allowed:
            continue
        if not source and rel.startswith("assets/"):
            continue
        raise ReleaseError(f"unexpected file in artifact: {rel}")


def _validate_release_directory(directory: Path, *, expected_digest: str | None = None) -> tuple[dict, list[dict]]:
    if not directory.is_dir() or directory.is_symlink():
        raise ReleaseError(f"release directory missing: {directory}")
    info, entries, by_path = _read_build_info(directory)
    if expected_digest is not None and info["artifact_digest"] != expected_digest:
        raise ReleaseError("release directory artifact digest mismatch")
    _validate_manifest_content(directory, by_path, source=False)
    return info, entries


def _chmod_tree(directory: Path) -> None:
    os.chmod(directory, 0o755)
    for base, dirs, names in os.walk(directory):
        base_path = Path(base)
        for name in dirs:
            os.chmod(base_path / name, 0o755)
        for name in names:
            os.chmod(base_path / name, 0o644)


def _copy_artifact(source: Path, target: Path, entries: list[dict]) -> None:
    for rel in [entry["path"] for entry in entries] + [BUILD_INFO, RUNTIME_CONFIG]:
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, destination)
        os.chmod(destination, 0o644)


def _atomic_symlink(link: Path, target: str) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=f".{link.name}-", dir=str(link.parent))
    os.close(fd)
    os.unlink(temporary_name)
    temporary = Path(temporary_name)
    try:
        os.symlink(target, temporary)
        os.replace(temporary, link)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _read_release_link(root: Path, name: str) -> tuple[str, Path, str] | None:
    link = root / name
    if not os.path.lexists(link):
        return None
    if not link.is_symlink():
        raise ReleaseError(f"{name} must be a symlink")
    target = os.readlink(link)
    rel = PurePosixPath(target)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) != 2 or rel.parts[0] != "releases":
        raise ReleaseError(f"{name} points outside releases/: {target}")
    digest = rel.parts[1]
    if not HEX64_RE.fullmatch(digest):
        raise ReleaseError(f"{name} points to an invalid release name")
    return target, root / "releases" / digest, digest


def _atomic_write_asset(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ReleaseError(f"asset parent is a symlink: {path.parent}")
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _merge_assets(source_dir: Path, target_dir: Path) -> None:
    source_assets = source_dir / "assets"
    if not source_assets.is_dir() or source_assets.is_symlink():
        raise ReleaseError(f"release has no assets directory for retention: {source_dir}")
    target_assets = target_dir / "assets"
    if not target_assets.is_dir() or target_assets.is_symlink():
        raise ReleaseError(f"target release has no assets directory: {target_dir}")
    files = _walk_regular_files(source_assets, "source assets")
    for rel in files:
        source_file = source_assets / rel
        data = source_file.read_bytes()
        destination = target_assets / rel
        if os.path.lexists(destination):
            info = destination.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ReleaseError(f"retained asset conflict: assets/{rel}")
            if destination.read_bytes() != data:
                raise ReleaseError(f"retained asset conflict: assets/{rel}")
            continue
        _atomic_write_asset(destination, data)


def _publish(dist_arg: str, root_arg: str) -> None:
    dist = Path(dist_arg)
    root = Path(root_arg)
    if not dist.is_dir() or dist.is_symlink():
        raise ReleaseError(f"built dist directory missing: {dist}")
    info, entries, by_path = _read_build_info(dist)
    _validate_manifest_content(dist, by_path, source=True)
    digest = info["artifact_digest"]
    if not root.exists():
        root.mkdir(parents=True)
    if not root.is_dir() or root.is_symlink():
        raise ReleaseError("release root must be a regular directory")
    releases = root / "releases"
    if not releases.exists():
        releases.mkdir()
    if not releases.is_dir() or releases.is_symlink():
        raise ReleaseError("releases path must be a regular directory")
    current = _read_release_link(root, "current")
    release = releases / digest
    if os.path.lexists(release):
        existing_info, existing_entries = _validate_release_directory(release, expected_digest=digest)
        if existing_info["files"] != info["files"]:
            raise ReleaseError("existing release manifest does not match source artifact")
        if current is not None and current[2] != digest:
            _merge_assets(current[1], release)
        _validate_release_directory(release, expected_digest=digest)
    else:
        temporary = releases / f".tmp-{digest}-{os.getpid()}"
        if os.path.lexists(temporary):
            shutil.rmtree(temporary)
        temporary.mkdir(mode=0o755)
        try:
            _copy_artifact(dist, temporary, entries)
            _validate_release_directory(temporary, expected_digest=digest)
            if current is not None and current[2] != digest:
                _merge_assets(current[1], temporary)
            _validate_release_directory(temporary, expected_digest=digest)
            _chmod_tree(temporary)
            os.rename(temporary, release)
        except Exception:
            if os.path.lexists(temporary):
                shutil.rmtree(temporary, ignore_errors=True)
            raise
    previous_target = current[0] if current is not None else None
    _atomic_symlink(root / "current", f"releases/{digest}")
    if previous_target and previous_target != f"releases/{digest}":
        _atomic_symlink(root / "previous", previous_target)
    print(f"published {digest} (previous={previous_target or 'none'})")


def _rollback(root_arg: str) -> None:
    root = Path(root_arg)
    if not root.is_dir() or root.is_symlink():
        raise ReleaseError("release root must be a regular directory")
    current = _read_release_link(root, "current")
    previous = _read_release_link(root, "previous")
    if current is None or previous is None:
        raise ReleaseError("no previous release")
    target_dir = previous[1]
    current_dir = current[1]
    _validate_release_directory(target_dir, expected_digest=previous[2])
    if not current_dir.is_dir() or current_dir.is_symlink():
        raise ReleaseError("current release directory missing; cannot retain assets")
    _merge_assets(current_dir, target_dir)
    _validate_release_directory(target_dir, expected_digest=previous[2])
    _atomic_symlink(root / "current", previous[0])
    _atomic_symlink(root / "previous", current[0])
    print(f"rolled back to {previous[0]} (retained={current[0]})")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    publish = args[:1] == ["publish"] and len(args) == 3
    rollback = args[:1] == ["rollback"] and len(args) == 2
    if not publish and not rollback:
        print("usage: static_release.py publish <dist> <root> | rollback <root>", file=sys.stderr)
        return 64
    try:
        if publish:
            _publish(args[1], args[2])
        else:
            _rollback(args[1])
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
