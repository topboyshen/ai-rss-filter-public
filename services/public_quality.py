"""Worker-published, reader-validated public model-quality JSON artifact.

The worker projects aggregate fields from the exact pre-render quality result
(score research plus mapping posterior) and writes one private, atomically
replaced ``quality.v1.json`` file.  The public reader only validates and reads
this file; it never queries SQLite, recomputes research, or follows links.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scoring_provenance import (
    PUBLIC_OVERVIEW_CATEGORY_LABEL_BY_KEY,
    classify_public_overview_paths,
    mask_unqualified_quality_metrics,
)
from services import dashboard_snapshots as snapshots_store

logger = logging.getLogger(__name__)

PUBLIC_QUALITY_SCHEMA = 1
PUBLIC_QUALITY_KIND = "public_quality"
PUBLIC_QUALITY_SCHEMA_VERSION = 1
PUBLIC_QUALITY_FILENAME = "quality.v1.json"
PUBLIC_QUALITY_INVALID_FILE = ".model_quality.invalid"
PUBLIC_QUALITY_DIR_ENV = "AI_FILTER_PUBLIC_QUALITY_DIR"
PUBLIC_QUALITY_RELEASE_ENV = "AI_FILTER_PUBLIC_QUALITY_RELEASE"
_PUBLIC_QUALITY_MAX_BYTES = 2 * 1024 * 1024
_MAX_STRING = 4000
_MAX_ITEMS = 200
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# Only aggregate presentation fields already rendered by the public quality
# cards are copied.  The allowlist deliberately excludes article-level rows,
# model identities, diagnostic error text, raw URLs, and admin links.
_SAFE_FIELDS = frozenset({
    "approved", "approval_required", "archived_contract_selected_signals",
    "archived_selected_signals", "asset_symbols", "audited_compatibility",
    "auto_apply", "avg_score", "basis_horizon", "bridge_preview", "bucket",
    "buckets", "can_tune_thresholds", "cluster_identity_fallback_samples",
    "cluster_method", "cluster_result_date_unavailable_observations",
    "clustered_ci_dependence", "clustered_ci_method",
    "cohort_history", "cohort_label", "complete_pairs", "concept_excluded",
    "concept_only", "concept_pairs_excluded", "control_analysis",
    "control_cohort", "control_cohort_available", "control_cohort_ready",
    "control_cohort_recorded", "control_cohort_unselected_signals",
    "control_query_mode", "count", "current_contract_scored",
    "current_contract_selected", "current_contract_unselected",
    "current_scored_signals", "current_selected_signal_days",
    "current_selected_signals", "current_version", "current_mapping_version",
    "data_complete", "data_source", "days", "dedupe_removed",
    "deduped_samples", "deduped_total_before_filter", "directional",
    "directional_complete_pairs", "directional_pairs", "due_pairs",
    "eligibility_funnel", "enabled", "evidence_backed",
    "evidence_backed_pairs", "evidence_coverage", "evidence_read_failed",
    "exact_current", "excess_hit_rate", "excess_hit_rate_ci95",
    "family", "family_scored_signals", "family_selected_signal_days",
    "family_selected_signals", "family_selected_signals",
    "formal", "formal_eligible", "formal_gate_effect", "formal_mapped",
    "formal_mapping_coverage", "formal_pairs", "frozen_signals", "history_status",
    "horizon", "horizons", "independent_events", "independent_result_days",
    "inference_unit", "invalid_samples", "invalid_score_samples", "label",
    "legacy_v4_outcomes_excluded", "legacy_benchmark_name", "lower",
    "mapping_coverage", "mapping_version", "mean_signed_excess",
    "metric_basis", "min_independent_events", "min_independent_result_days",
    "min_mapping_samples", "min_score", "min_securities",
    "min_statistical_samples", "mode", "mapped_signals", "note",
    "outcome_method_version", "outcomes", "optimization", "preferred_metric_prefix",
    "proxy_coverage", "proxy_mapped", "proxy_mapped_samples",
    "proxy_mapped_signals", "pairs", "posterior_ready", "publishable",
    "raw_samples", "reason", "recommendation", "recorded", "reference_only",
    "relation_rows", "representative_events", "requested_days", "requirements",
    "roadmap", "sample_sufficient", "samples", "scope", "scope_label",
    "scored_signal_samples", "selection_policy", "selected", "selected_analysis",
    "selected_signals", "signals", "skip_reason", "source_contracts", "stage",
    "stage_label", "started_at", "status", "status_label", "strategy_history_started_at",
    "strategy_version", "theme", "theme_follow_pending_samples",
    "theme_follow_rate", "theme_follow_sample_sufficient",
    "theme_follow_samples", "theme_follow_unique_days",
    "theme_mapped_samples", "theme_mapping_coverage", "theme_unknown_samples",
    "theme_win_rates", "top_themes", "t1_independent_events",
    "t1_independent_result_days", "t1_samples", "t1_settled_event_results",
    "t2_samples", "unclusterable_metric_observations", "unique_days",
    "unique_events", "unique_securities", "unique_signal_days", "upper",
    "valid_score", "validity", "version_count", "without_formal_mapping",
    "without_valid_frozen_mapping", "actual_end_date", "actual_start_date",
    "actual_window_days", "collection_started_at", "control_cohort_ready",
    "min_statistical_samples", "unfrozen_selected_signals",
    "selected_signals", "ledger_selected_signals", "ledger_contract_count",
    "historical_contract_count", "historical_contracts_truncated",
    "historical_contracts", "directional_events", "independent_days",
    "formal_mapping_coverage", "excess_hit_rate_ci95", "mean_signed_excess",
    "evidence_backed_pairs", "concept_pairs_excluded", "legacy_v4_outcomes_excluded",
    "ci_method", "min_mapping_samples", "min_independent_events",
    "min_independent_result_days", "min_securities", "outcome_method_version",
    "data_complete", "evidence_read_failed", "outcome_read_failed",
    "eligibility_funnel", "relation_rows", "horizons", "optimization",
    "historical_contracts", "status_label", "enabled", "reason",
    "basis_horizon", "requirements", "roadmap", "stage", "stage_label",
})

_METRIC_FIELD_RE = re.compile(
    r"^(?:clustered_)?(?:(?:asset|benchmark)_)?(?:t[0-2]_)?"
    r"(?:direction_)?(?:hits|samples|unique_days|effective_days|sample_sufficient|win_rate|win_rate_ci95)"
    r"$|"
    r"^(?:clustered_)?(?:t[0-2]_)?"
    r"(?:avg_(?:signal|excess)_return_pct|(?:signal|excess)_return_(?:samples|unique_days|sample_sufficient))$"
)

_FORBIDDEN_SUBSTRINGS = (
    "article", "headline", "excerpt", "claim_text", "body", "content",
    "prompt", "token", "secret", "password", "email", "url", "href", "link",
    "path", "trace", "stack", "error_detail", "admin", "raw_",
)

_ENVELOPE_FIELDS = frozenset({
    "schema", "kind", "schema_version", "release_version", "source_revision",
    "generated_at", "published_at", "strategy_version", "mapping_version",
    "payload_sha256", "payload",
})
_PAYLOAD_FIELDS = frozenset({
    "overview", "explanation_quality", "score_backtest", "mapping_validation",
})
_OVERVIEW_FIELDS = frozenset({
    "available", "hours", "strategy_version", "observed_at",
    "transport_attempts", "transport_succeeded", "transport_failed",
    "validation_attempts", "final_paths",
})
_SAFE_PATH_KEYS = frozenset(PUBLIC_OVERVIEW_CATEGORY_LABEL_BY_KEY)

_SCORE_TOP_FIELDS = (
    "mode", "validation_mode", "label", "history_status", "data_source", "note",
    "days", "requested_days", "actual_start_date", "actual_end_date",
    "actual_window_days", "collection_started_at", "strategy_history_started_at",
    "strategy_version", "mapping_version", "cohort_history", "selection_policy",
    "min_statistical_samples", "min_independent_result_days", "ci_method",
    "clustered_ci_method", "clustered_ci_dependence", "inference_unit",
    "preferred_metric_prefix", "cluster_identity_fallback_samples",
    "unclusterable_metric_observations", "cluster_result_date_unavailable_observations",
    "min_score", "theme_observation_as_of", "scored_signal_samples", "raw_samples",
    "deduped_samples", "deduped_total_before_filter", "invalid_samples",
    "invalid_score_samples", "noise_rate", "dedupe_removed",
    "theme_mapping_coverage", "theme_mapped_samples", "theme_unknown_samples",
    "mapping_coverage", "proxy_coverage", "proxy_mapped_samples",
    "unique_signal_days", "benchmark_symbol", "optimization", "control_cohort",
    "eligibility_funnel", "buckets", "theme_win_rates", "generated_at",
)
_MAPPING_TOP_FIELDS = (
    "enabled", "status", "status_label", "reason", "days", "generated_at",
    "started_at", "actual_start_date", "actual_end_date", "strategy_version",
    "mapping_version", "outcome_method_version", "selected_signals",
    "ledger_selected_signals", "ledger_contract_count",
    "archived_contract_selected_signals", "historical_contract_count",
    "historical_contracts_truncated", "historical_contracts", "data_complete",
    "evidence_read_failed", "outcome_read_failed", "frozen_signals",
    "unfrozen_selected_signals", "mapped_signals", "formal_mapping_coverage",
    "formal_pairs", "directional_pairs", "unique_events", "unique_securities",
    "evidence_backed_pairs", "evidence_coverage", "concept_pairs_excluded",
    "eligibility_funnel", "legacy_v4_outcomes_excluded", "relation_rows",
    "horizons", "min_mapping_samples", "min_independent_events",
    "min_independent_result_days", "min_securities", "ci_method", "optimization",
)


class PublicQualityError(RuntimeError):
    """Base error for public model-quality publication and validation."""


class PublicQualitySecurityError(PublicQualityError):
    """The public quality artifact failed ownership/type/mode checks."""


class PublicQualityValidationError(PublicQualityError):
    """The public quality payload or envelope failed validation."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if len(text) > _MAX_STRING or "\x00" in text:
            return None
        return text
    return None


def _safe_key(key: Any, *, allow_metric: bool = False) -> bool:
    if not isinstance(key, str) or not key or len(key) > 120:
        return False
    # Bare win-rate aliases have no contract consumer; governed metrics must
    # carry their horizon/source prefix and explicit eligibility field.
    if key in {"win_rate", "win_rate_ci95"}:
        return False
    if key in _SAFE_FIELDS:
        return True
    if any(part in key.casefold() for part in _FORBIDDEN_SUBSTRINGS):
        return False
    return bool(allow_metric and _METRIC_FIELD_RE.fullmatch(key))


def _safe_value(value: Any, *, allow_metric: bool = False, depth: int = 0) -> Any:
    if depth > 5:
        return None
    scalar = _safe_scalar(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return scalar
    if isinstance(value, list):
        if len(value) > _MAX_ITEMS:
            return None
        out = []
        for item in value:
            if isinstance(item, dict):
                safe = _safe_mapping(item, allow_metric=allow_metric, depth=depth + 1)
                if safe:
                    out.append(safe)
            else:
                val = _safe_value(item, allow_metric=allow_metric, depth=depth + 1)
                if val is not None:
                    out.append(val)
        return out
    if isinstance(value, dict):
        return _safe_mapping(value, allow_metric=allow_metric, depth=depth + 1)
    return None


def _safe_mapping(value: dict[str, Any], *, allow_metric: bool = False, depth: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, item in value.items():
        if not _safe_key(key, allow_metric=allow_metric):
            continue
        safe = _safe_value(item, allow_metric=allow_metric, depth=depth + 1)
        if safe is not None or item is None:
            out[key] = safe
    return out


def _safe_bucket_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in row.items():
        if not isinstance(key, str):
            continue
        if key in _SAFE_FIELDS or _safe_key(key, allow_metric=True):
            if key == "top_themes" and isinstance(value, list):
                themes = []
                for item in value[:4]:
                    if isinstance(item, dict) and isinstance(item.get("theme"), str):
                        count = item.get("count")
                        if isinstance(count, int) and not isinstance(count, bool):
                            themes.append({"theme": item["theme"][:120], "count": count})
                out[key] = themes
            elif key == "theme_follow_unique_days":
                out[key] = _safe_scalar(value)
            else:
                safe = _safe_scalar(value)
                if safe is not None or value is None:
                    out[key] = safe
    return mask_unqualified_quality_metrics(out)


def _safe_theme_win_rates(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for theme, row in list(value.items())[:100]:
        if not isinstance(theme, str) or not isinstance(row, dict):
            continue
        safe_row = _safe_mapping(row, allow_metric=True)
        # asset_symbols is a small list of public symbol labels.
        symbols = row.get("asset_symbols")
        if isinstance(symbols, list):
            safe_symbols = [s[:32] for s in symbols[:20] if isinstance(s, str)]
            safe_row["asset_symbols"] = safe_symbols
        if safe_row:
            out[theme[:120]] = mask_unqualified_quality_metrics(safe_row)
    return out


def _project_overview(processing_overview: Any, strategy_version: str) -> dict[str, Any]:
    base = {
        "available": False,
        "hours": 24,
        "strategy_version": strategy_version,
        "observed_at": None,
        "transport_attempts": None,
        "transport_succeeded": None,
        "transport_failed": None,
        "validation_attempts": None,
        "final_paths": {},
    }
    if not isinstance(processing_overview, dict):
        return base
    if processing_overview.get("available") is not True:
        return base
    if (
        processing_overview.get("hours") != 24
        or processing_overview.get("strategy_version") != strategy_version
    ):
        return base
    counts = {}
    for key in (
        "transport_attempts", "transport_succeeded", "transport_failed",
        "validation_attempts",
    ):
        value = processing_overview.get(key)
        if type(value) is not int or value < 0:
            return base
        counts[key] = value
    if counts["transport_failed"] != counts["transport_attempts"] - counts["transport_succeeded"]:
        return base
    observed = processing_overview.get("observed_at")
    if not isinstance(observed, str) or not observed or len(observed) > 64:
        return base
    paths_raw = processing_overview.get("final_paths")
    try:
        paths = classify_public_overview_paths(paths_raw)
    except (TypeError, ValueError):
        return base
    return {**base, "available": True, "observed_at": observed, **counts, "final_paths": paths}


def build_public_quality_payload(
    result: dict[str, Any],
    mapping: dict[str, Any],
    processing_overview: Any,
) -> dict[str, Any]:
    """Project one validated pre-render quality result into a strict public payload."""
    from services.quality_review import project
    if not isinstance(result, dict) or not isinstance(mapping, dict):
        raise PublicQualityValidationError("quality source must be objects")
    strategy = str(result.get("strategy_version") or "").strip()
    mapping_version = str(result.get("mapping_version") or "").strip()
    mapping_strategy = str(mapping.get("strategy_version") or "").strip()
    mapping_contract = str(mapping.get("mapping_version") or "").strip()
    if not strategy or not mapping_version or (
        mapping_strategy and mapping_strategy != strategy
    ) or (mapping_contract and mapping_contract != mapping_version):
        raise PublicQualityValidationError("quality contracts do not match")
    score = {}
    for key in _SCORE_TOP_FIELDS:
        if key not in result:
            continue
        value = result[key]
        if key == "buckets":
            score[key] = [_safe_bucket_row(row) for row in value[:20]] if isinstance(value, list) else []
        elif key == "theme_win_rates":
            score[key] = _safe_theme_win_rates(value)
        else:
            safe = _safe_value(value)
            if safe is not None or value is None:
                score[key] = safe
    mapping_view = {}
    for key in _MAPPING_TOP_FIELDS:
        if key not in mapping:
            continue
        value = mapping[key]
        if key in {"horizons", "relation_rows", "historical_contracts"} and isinstance(value, list):
            mapping_view[key] = [_safe_mapping(row) for row in value[:50] if isinstance(row, dict)]
        else:
            safe = _safe_value(value)
            if safe is not None or value is None:
                mapping_view[key] = safe
    payload = {
        "overview": _project_overview(processing_overview, strategy),
        "explanation_quality": project(result.get("_review_data"), strategy),
        "score_backtest": score,
        "mapping_validation": mapping_view,
    }
    _validate_payload(payload)
    return payload


def _validate_payload(payload: Any) -> None:
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_FIELDS:
        raise PublicQualityValidationError("public quality payload fields are invalid")
    if not isinstance(payload["overview"], dict):
        raise PublicQualityValidationError("overview invalid")
    if set(payload["overview"]) != _OVERVIEW_FIELDS:
        raise PublicQualityValidationError("overview fields invalid")
    from services.quality_review import valid_projection
    if not valid_projection(payload["explanation_quality"]):
        raise PublicQualityValidationError("explanation quality invalid")
    if not isinstance(payload["score_backtest"], dict) or not isinstance(payload["mapping_validation"], dict):
        raise PublicQualityValidationError("quality sections invalid")
    # Defense in depth: reject unexpected private keys anywhere in nested data.
    def check(value: Any, depth: int = 0) -> None:
        if depth > 12:
            raise PublicQualityValidationError("quality payload nesting invalid")
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise PublicQualityValidationError("quality payload key invalid")
                folded = key.casefold()
                if key not in _SAFE_FIELDS and key not in _OVERVIEW_FIELDS and key not in _SAFE_PATH_KEYS:
                    if any(part in folded for part in _FORBIDDEN_SUBSTRINGS):
                        raise PublicQualityValidationError("quality payload private field present")
                check(item, depth + 1)
        elif isinstance(value, list):
            if len(value) > 500:
                raise PublicQualityValidationError("quality payload list too long")
            for item in value:
                check(item, depth + 1)
        elif isinstance(value, float) and not math.isfinite(value):
            raise PublicQualityValidationError("quality payload float invalid")

    check(payload)


def public_quality_dir(
    directory: str | os.PathLike[str] | None = None,
    *,
    db_path: str | os.PathLike[str] | None = None,
) -> Path:
    if directory is not None:
        return Path(directory)
    configured = str(os.environ.get(PUBLIC_QUALITY_DIR_ENV) or "").strip()
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise PublicQualitySecurityError(f"{PUBLIC_QUALITY_DIR_ENV} must be absolute")
        return path
    return snapshots_store._database_path(db_path).parent / "public_quality"


def _validate_artifact_target(path: Path) -> None:
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(existing.st_mode):
        raise PublicQualitySecurityError("public quality target cannot be a symlink")
    snapshots_store._validate_stat(existing, kind="file", expected_mode=0o600)


def _marker_path(directory: Path) -> Path:
    return directory / PUBLIC_QUALITY_INVALID_FILE


def read_invalidation_marker(directory: Path) -> bytes | None:
    snapshots_store._validate_directory(directory)
    try:
        payload = snapshots_store._read_bounded_file(_marker_path(directory))
    except FileNotFoundError:
        return None
    if len(payload) > 4096:
        raise PublicQualityValidationError("public quality invalidation marker too large")
    return payload


def write_invalidation_marker(directory: Path, payload: bytes) -> None:
    snapshots_store._ensure_directory(directory)
    snapshots_store._atomic_write_control_file(directory, payload)


def remove_invalidation_marker(directory: Path) -> None:
    if not directory.exists():
        return
    snapshots_store._validate_directory(directory)
    snapshots_store._remove_invalidation_unlocked(directory)


def write_public_quality_snapshot(
    payload: dict[str, Any],
    *,
    strategy_version: str,
    mapping_version: str,
    generated_at: str | None = None,
    published_at: str | None = None,
    directory: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    if str(os.environ.get("AI_FILTER_ROLE", "")).strip().casefold() != "worker":
        raise PublicQualitySecurityError("public quality may only be published by worker role")
    _validate_payload(payload)
    strategy = snapshots_store._validated_optional_version("strategy_version", strategy_version)
    mapping = snapshots_store._validated_optional_version("mapping_version", mapping_version)
    if not strategy or not mapping:
        raise PublicQualityValidationError("quality contract is required")
    generated_value = generated_at or _utc_now()
    generated = snapshots_store._parse_timestamp(generated_value, "generated_at")
    published_value = published_at or _utc_now()
    published = snapshots_store._parse_timestamp(published_value, "published_at")
    if generated > published:
        raise PublicQualityValidationError("generated_at is later than published_at")
    source_revision = (os.environ.get("AI_FILTER_REVISION") or "").strip() or "unknown"
    if len(source_revision) > 128:
        raise PublicQualityValidationError("source revision is too long")
    payload_digest = _sha256(_canonical_json(payload))
    envelope = {
        "schema": PUBLIC_QUALITY_SCHEMA,
        "kind": PUBLIC_QUALITY_KIND,
        "schema_version": PUBLIC_QUALITY_SCHEMA_VERSION,
        "release_version": snapshots_store._current_release_version(),
        "source_revision": source_revision,
        "generated_at": generated_value,
        "published_at": published_value,
        "strategy_version": strategy,
        "mapping_version": mapping,
        "payload_sha256": payload_digest,
        "payload": payload,
    }
    _validate_envelope(envelope)
    encoded = _canonical_json(envelope)
    if len(encoded) > _PUBLIC_QUALITY_MAX_BYTES:
        raise PublicQualityValidationError("public quality artifact is too large")
    target_dir = public_quality_dir(directory, db_path=db_path)
    snapshots_store._ensure_directory(target_dir)
    target = target_dir / PUBLIC_QUALITY_FILENAME
    _validate_artifact_target(target)
    fd = None
    temp_path = None
    try:
        fd, raw_temp = tempfile.mkstemp(prefix=".quality.v1.", suffix=".tmp", dir=str(target_dir))
        temp_path = Path(raw_temp)
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        snapshots_store._validate_file_descriptor(fd)
        offset = 0
        while offset < len(encoded):
            written = os.write(fd, encoded[offset:])
            if written <= 0:
                raise OSError("short public quality write")
            offset += written
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(temp_path, target)
        temp_path = None
        snapshots_store._fsync_directory(target_dir)
    except Exception:
        if fd is not None:
            os.close(fd)
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
        raise
    return envelope


def _validate_envelope(envelope: Any) -> dict[str, Any]:
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_FIELDS:
        raise PublicQualityValidationError("public quality envelope fields are invalid")
    if type(envelope.get("schema")) is not int or envelope["schema"] != PUBLIC_QUALITY_SCHEMA:
        raise PublicQualityValidationError("public quality schema mismatch")
    if envelope.get("kind") != PUBLIC_QUALITY_KIND:
        raise PublicQualityValidationError("public quality kind mismatch")
    if type(envelope.get("schema_version")) is not int or envelope["schema_version"] != PUBLIC_QUALITY_SCHEMA_VERSION:
        raise PublicQualityValidationError("public quality contract version mismatch")
    release = snapshots_store._validated_optional_version("release_version", envelope.get("release_version"))
    if not release or release == "development":
        raise PublicQualityValidationError("public quality release is invalid")
    revision = envelope.get("source_revision")
    if not isinstance(revision, str) or not revision or len(revision) > 128:
        raise PublicQualityValidationError("public quality revision is invalid")
    for field in ("strategy_version", "mapping_version"):
        value = envelope.get(field)
        if not isinstance(value, str) or not value or len(value) > 255:
            raise PublicQualityValidationError(f"public quality {field} is invalid")
    generated = snapshots_store._parse_timestamp(envelope.get("generated_at"), "generated_at")
    published = snapshots_store._parse_timestamp(envelope.get("published_at"), "published_at")
    if generated > published:
        raise PublicQualityValidationError("public quality timestamps are inconsistent")
    digest = envelope.get("payload_sha256")
    if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
        raise PublicQualityValidationError("public quality digest is invalid")
    payload = envelope.get("payload")
    _validate_payload(payload)
    if _sha256(_canonical_json(payload)) != digest:
        raise PublicQualityValidationError("public quality payload digest mismatch")
    return envelope


def _expected_release_version(expected_release_version: str | None = None) -> str:
    configured = (expected_release_version or os.environ.get(PUBLIC_QUALITY_RELEASE_ENV) or "").strip()
    if configured:
        return configured
    return snapshots_store._current_release_version()


def _expected_revision(expected_revision: str | None = None) -> str:
    if expected_revision is not None:
        return expected_revision.strip()
    return (os.environ.get("AI_FILTER_REVISION") or "").strip()


def read_public_quality(
    *,
    directory: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    now: float | None = None,
    expected_release_version: str | None = None,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """Read and validate the published public quality artifact (never computes)."""
    current = _clock() if now is None else float(now)
    unavailable = {"status": 503, "error": "model_quality_unavailable", "state": "unavailable"}
    try:
        target_dir = public_quality_dir(directory, db_path=db_path)
        snapshots_store._validate_directory(target_dir)
        marker_path = _marker_path(target_dir)
        try:
            marker = marker_path.lstat()
        except FileNotFoundError:
            marker = None
        if marker is not None:
            if stat.S_ISLNK(marker.st_mode) or not stat.S_ISREG(marker.st_mode):
                raise PublicQualitySecurityError("invalid invalidation marker")
            return {**unavailable, "reason": "invalidated"}
        payload_raw = snapshots_store._read_bounded_file(target_dir / PUBLIC_QUALITY_FILENAME)
    except FileNotFoundError:
        return unavailable
    except Exception:
        logger.warning("Public quality artifact rejected", exc_info=True)
        return unavailable
    try:
        decoded = payload_raw.decode("utf-8", errors="strict")
        envelope = json.loads(decoded, object_pairs_hook=_json_object)
        _validate_envelope(envelope)
        expected_release = _expected_release_version(expected_release_version)
        if envelope["release_version"] != expected_release:
            raise PublicQualityValidationError("public quality release mismatch")
        expected_rev = _expected_revision(expected_revision)
        if expected_rev and expected_rev not in {"development", "unknown"} and envelope["source_revision"] != expected_rev:
            raise PublicQualityValidationError("public quality revision mismatch")
        generated = snapshots_store._parse_timestamp(envelope["generated_at"], "generated_at")
        published = snapshots_store._parse_timestamp(envelope["published_at"], "published_at")
        if generated.timestamp() > current or published.timestamp() > current:
            raise PublicQualityValidationError("public quality timestamp in future")
        max_age = snapshots_store.snapshot_max_age_seconds()
        state = "ready" if current - generated.timestamp() <= max_age else "stale"
        body = {
            "schema_version": PUBLIC_QUALITY_SCHEMA_VERSION,
            "state": state,
            "generated_at": envelope["generated_at"],
            "published_at": envelope["published_at"],
            "strategy_version": envelope["strategy_version"],
            "mapping_version": envelope["mapping_version"],
            **envelope["payload"],
        }
        return {"status": 200, "body": body, "encoded": _canonical_json(body), "state": state}
    except Exception:
        logger.warning("Public quality artifact rejected", exc_info=True)
        return unavailable


def _clock() -> float:
    return time.time()


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PublicQualityValidationError("public quality duplicate JSON field")
        value[key] = item
    return value


__all__ = [
    "PUBLIC_QUALITY_DIR_ENV",
    "PUBLIC_QUALITY_RELEASE_ENV",
    "PublicQualityError",
    "PublicQualitySecurityError",
    "PublicQualityValidationError",
    "build_public_quality_payload",
    "public_quality_dir",
    "read_invalidation_marker",
    "read_public_quality",
    "remove_invalidation_marker",
    "write_invalidation_marker",
    "write_public_quality_snapshot",
]
