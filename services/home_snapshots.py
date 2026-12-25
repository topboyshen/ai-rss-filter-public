"""Versioned public home JSON artifacts and the read-only home response builder.

The worker publishes one JSON artifact per home module in the same snapshot
directory as the existing HTML cards.  Production Web reads and validates those
files only: no database, model, external request or background task runs here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from services import dashboard_snapshots as snapshots_store
from services.home_projection import (
    HOME_MODULE_NAMES,
    HOME_SCHEMA_VERSION,
    canonical_home_json,
    home_payload_sha256,
    validate_home_module_payload,
)

logger = logging.getLogger(__name__)

HOME_ARTIFACT_SCHEMA = 1
HOME_ARTIFACT_KIND = "home_module"
HOME_CACHE_SECONDS = 10
HOME_RETRY_AFTER_SECONDS = 30
_TZ = ZoneInfo("Asia/Shanghai")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_FILES = {
    "news": "home_news.v1.json",
    "briefing": "home_briefing.v1.json",
    "event_changes": "home_event_changes.v1.json",
}
_ARTIFACT_FIELDS = frozenset({
    "schema", "kind", "module", "schema_version", "release_version",
    "generated_at", "published_at", "snapshot_html_sha256",
    "content_sha256", "module_payload",
})


class HomeSnapshotError(RuntimeError):
    """Base error for public home JSON artifact publication."""


class HomeSnapshotSecurityError(HomeSnapshotError):
    """The artifact path failed its ownership, type or mode check."""


class HomeSnapshotValidationError(HomeSnapshotError):
    """An artifact envelope or module payload failed contract validation."""


class HomeSnapshotPublishError(HomeSnapshotError):
    """An artifact write failed; phase records whether replace happened."""

    def __init__(self, message: str, *, phase: str, replaced: bool):
        super().__init__(message)
        self.phase = phase
        self.replaced = replaced


HOME_SNAPSHOT_DIR_ENV = "AI_FILTER_HOME_SNAPSHOT_DIR"
HOME_RELEASE_VERSION_ENV = "AI_FILTER_HOME_RELEASE_VERSION"


def home_snapshot_directory(
    snapshot_dir: str | os.PathLike[str] | None = None,
    *,
    db_path: str | os.PathLike[str] | None = None,
) -> Any:
    """Resolve the directory for published home JSON artifacts.

    An explicit opt-in environment override keeps main-worker native output
    separate from the existing HTML snapshot directory while leaving the
    standalone publisher and legacy deployments on their configured path.
    """
    configured = str(os.environ.get(HOME_SNAPSHOT_DIR_ENV, "") or "").strip()
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise HomeSnapshotSecurityError(
                f"{HOME_SNAPSHOT_DIR_ENV} must be absolute"
            )
        if any(character in configured for character in "\r\n\x00,"):
            raise HomeSnapshotSecurityError(f"{HOME_SNAPSHOT_DIR_ENV} is invalid")
        return path
    return snapshots_store._snapshot_directory(snapshot_dir, db_path=db_path)


def home_projections_enabled() -> bool:
    """Independent switch for the new public JSON projection, default off."""
    value = os.environ.get("AI_FILTER_HOME_PROJECTION", "0")
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


def _artifact_path(module: str, directory: Any) -> Any:
    if module not in _ARTIFACT_FILES:
        raise HomeSnapshotValidationError("unknown home module")
    return directory / _ARTIFACT_FILES[module]


def _validate_artifact(
    payload: object, expected_module: str, expected_release: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # News is published directly as JSON. Older news artifacts can still carry
    # a validated companion HTML digest during a rolling upgrade.
    fields = _ARTIFACT_FIELDS
    if isinstance(payload, dict) and expected_module == "news" and "snapshot_html_sha256" not in payload:
        fields = fields - {"snapshot_html_sha256"}
    if not isinstance(payload, dict) or frozenset(payload) != fields:
        raise HomeSnapshotValidationError("home artifact fields are invalid")
    if type(payload.get("schema")) is not int or payload["schema"] != HOME_ARTIFACT_SCHEMA:
        raise HomeSnapshotValidationError("home artifact schema mismatch")
    if payload.get("kind") != HOME_ARTIFACT_KIND or payload.get("module") != expected_module:
        raise HomeSnapshotValidationError("home artifact identity mismatch")
    if (
        type(payload.get("schema_version")) is not int
        or payload["schema_version"] != HOME_SCHEMA_VERSION
    ):
        raise HomeSnapshotValidationError("home artifact contract version mismatch")
    release = snapshots_store._validated_optional_version(
        "release_version", payload.get("release_version")
    )
    if release != expected_release:
        raise HomeSnapshotValidationError("home artifact release mismatch")
    generated = snapshots_store._parse_timestamp(payload.get("generated_at"), "generated_at")
    published = snapshots_store._parse_timestamp(payload.get("published_at"), "published_at")
    if generated > published:
        raise HomeSnapshotValidationError("home artifact timestamps are inconsistent")
    for field in fields & {"snapshot_html_sha256", "content_sha256"}:
        value = payload.get(field)
        if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
            raise HomeSnapshotValidationError(f"home artifact {field} is invalid")
    module_payload = payload.get("module_payload")
    errors = validate_home_module_payload(expected_module, module_payload)
    if errors:
        raise HomeSnapshotValidationError(f"home module payload invalid: {errors[0]}")
    if module_payload["generated_at"] != payload["generated_at"]:
        raise HomeSnapshotValidationError("home artifact generation batch mismatch")
    if home_payload_sha256(module_payload) != payload["content_sha256"]:
        raise HomeSnapshotValidationError("home artifact content digest mismatch")
    return dict(payload), module_payload


def _validate_existing_target(target: Any) -> None:
    try:
        existing = target.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(existing.st_mode):
        raise HomeSnapshotSecurityError("home artifact target cannot be a symlink")
    snapshots_store._validate_stat(existing, kind="file", expected_mode=0o600)


def _atomic_write_bytes(directory: Any, target: Any, encoded: bytes) -> None:
    fd: int | None = None
    temp_path: Any = None
    replaced = False
    try:
        try:
            fd, raw_temp_path = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(directory)
            )
            temp_path = Path(raw_temp_path)
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            snapshots_store._validate_file_descriptor(fd)
            offset = 0
            while offset < len(encoded):
                written = os.write(fd, encoded[offset:])
                if written <= 0:
                    raise OSError("short home artifact write")
                offset += written
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temp_path, target)
            temp_path = None
            replaced = True
            snapshots_store._fsync_directory(directory)
        except Exception as exc:
            if isinstance(exc, HomeSnapshotPublishError):
                raise
            raise HomeSnapshotPublishError(
                str(exc) or type(exc).__name__,
                phase="after_replace" if replaced else "before_replace",
                replaced=replaced,
            ) from exc
    finally:
        if fd is not None:
            os.close(fd)
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def write_home_module_snapshot(
    module: str,
    module_payload: dict[str, Any],
    *,
    generated_at: str,
    published_at: str,
    release_version: str,
    snapshot_html_sha256: str | None = None,
    snapshot_dir: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Atomically publish one validated home module JSON artifact."""
    if str(os.environ.get("AI_FILTER_ROLE", "")).strip().casefold() != "worker":
        raise HomeSnapshotSecurityError("home snapshots may only be published by the worker role")
    if module not in _ARTIFACT_FILES:
        raise HomeSnapshotValidationError("unknown home module")
    if not isinstance(module_payload, dict):
        raise HomeSnapshotValidationError("home module payload must be an object")
    if module_payload.get("generated_at") != generated_at:
        raise HomeSnapshotValidationError("home module generation does not match snapshot")
    release = snapshots_store._validated_optional_version("release_version", release_version)
    envelope = {
        "schema": HOME_ARTIFACT_SCHEMA,
        "kind": HOME_ARTIFACT_KIND,
        "module": module,
        "schema_version": HOME_SCHEMA_VERSION,
        "release_version": release,
        "generated_at": generated_at,
        "published_at": published_at,
        "content_sha256": home_payload_sha256(module_payload),
        "module_payload": module_payload,
    }
    if snapshot_html_sha256 is not None:
        envelope["snapshot_html_sha256"] = snapshot_html_sha256
    _validate_artifact(envelope, module, release)
    encoded = canonical_home_json(envelope)
    if not encoded or len(encoded) > snapshots_store.MAX_SNAPSHOT_BYTES:
        raise HomeSnapshotValidationError("serialized home artifact is too large")
    directory = home_snapshot_directory(snapshot_dir, db_path=db_path)
    snapshots_store._ensure_directory(directory)
    target = _artifact_path(module, directory)
    _validate_existing_target(target)
    _atomic_write_bytes(directory, target, encoded)
    return envelope


def read_home_module_snapshot(
    module: str,
    *,
    snapshot_dir: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    expected_release_version: str | None = None,
) -> dict[str, Any] | None:
    """Read and strictly validate one home artifact, returning None on failure."""
    try:
        if module not in _ARTIFACT_FILES:
            return None
        directory = home_snapshot_directory(snapshot_dir, db_path=db_path)
        snapshots_store._validate_directory(directory)
        raw = snapshots_store._read_bounded_file(_artifact_path(module, directory))
        try:
            decoded = raw.decode("utf-8", errors="strict")
            parsed = json.loads(decoded, object_pairs_hook=snapshots_store._json_object)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HomeSnapshotValidationError("home artifact JSON is invalid") from exc
        if expected_release_version is not None:
            release_input = expected_release_version
        else:
            release_input = (
                os.environ.get(HOME_RELEASE_VERSION_ENV) or ""
            ).strip() or snapshots_store._current_release_version()
        expected_release = snapshots_store._validated_optional_version(
            "release_version", release_input
        )
        envelope, module_payload = _validate_artifact(parsed, module, expected_release)
        return {"artifact": envelope, "module_payload": module_payload}
    except FileNotFoundError:
        return None
    except Exception:
        logger.warning("Home module snapshot rejected for module=%s", module, exc_info=True)
        return None


def _unavailable_module() -> dict[str, Any]:
    return {"state": "unavailable", "generated_at": None, "ingestion_state": None, "data": None}


def _module_state(module: str, artifact: dict[str, Any], now: float, max_age: float) -> dict[str, Any]:
    payload = artifact["module_payload"]
    envelope = artifact["artifact"]
    generated = snapshots_store._parse_timestamp(payload["generated_at"], "generated_at")
    published = snapshots_store._parse_timestamp(envelope["published_at"], "published_at")
    generated_ts = generated.timestamp()
    if generated_ts > now or published.timestamp() > now:
        return _unavailable_module()
    state = "ready"
    if now - generated_ts > max_age:
        state = "stale"
    if module == "event_changes":
        today = datetime.fromtimestamp(now, _TZ).date().isoformat()
        if payload["data"].get("report_date") != today:
            state = "stale"
    return {
        "state": state,
        "generated_at": payload["generated_at"],
        "ingestion_state": payload["ingestion_state"],
        "data": payload["data"],
    }


def _as_of(modules: dict[str, dict[str, Any]]) -> str | None:
    usable = []
    for module in HOME_MODULE_NAMES:
        item = modules[module]
        if item["state"] != "unavailable" and item["generated_at"]:
            stamp = snapshots_store._parse_timestamp(item["generated_at"], "generated_at")
            usable.append((stamp.timestamp(), item["generated_at"]))
    if not usable:
        return None
    return max(usable, key=lambda pair: pair[0])[1]


def _cache_seconds(modules: dict[str, dict[str, Any]], now: float, max_age: float) -> int:
    bound = float(HOME_CACHE_SECONDS)
    local = datetime.fromtimestamp(now, _TZ)
    next_midnight = datetime(local.year, local.month, local.day, tzinfo=_TZ) + timedelta(days=1)
    bound = min(bound, max(0.0, next_midnight.timestamp() - now))
    for module in HOME_MODULE_NAMES:
        item = modules[module]
        if item["state"] == "ready" and item["generated_at"]:
            generated = snapshots_store._parse_timestamp(item["generated_at"], "generated_at")
            remaining = generated.timestamp() + max_age - now
            bound = min(bound, max(0.0, remaining))
    return max(0, int(bound))


def _clock() -> float:
    return time.time()


def home_etag_matches(header: str | None, etag: str | None) -> bool:
    if not header or not etag:
        return False
    for raw in header.split(","):
        token = raw.strip()
        if token == "*" or token == etag or token == f"W/{etag}":
            return True
    return False


def build_home_response(
    *,
    now: float | None = None,
    snapshot_dir: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    expected_release_version: str | None = None,
) -> dict[str, Any]:
    """Assemble GET /api/v1/home from validated artifacts only."""
    current = _clock() if now is None else float(now)
    max_age = snapshots_store.snapshot_max_age_seconds()
    modules: dict[str, dict[str, Any]] = {}
    for module in HOME_MODULE_NAMES:
        artifact = read_home_module_snapshot(
            module,
            snapshot_dir=snapshot_dir,
            db_path=db_path,
            expected_release_version=expected_release_version,
        )
        modules[module] = (
            _unavailable_module() if artifact is None
            else _module_state(module, artifact, current, max_age)
        )
    body = {
        "schema_version": HOME_SCHEMA_VERSION,
        "as_of": _as_of(modules),
        "modules": modules,
    }
    encoded = canonical_home_json(body)
    unavailable = all(item["state"] == "unavailable" for item in modules.values())
    if unavailable:
        return {
            "status": 503,
            "body": body,
            "encoded": encoded,
            "etag": None,
            "cache_seconds": 0,
            "retry_after": HOME_RETRY_AFTER_SECONDS,
        }
    return {
        "status": 200,
        "body": body,
        "encoded": encoded,
        "etag": '"' + hashlib.sha256(encoded).hexdigest() + '"',
        "cache_seconds": _cache_seconds(modules, current, max_age),
        "retry_after": None,
    }
