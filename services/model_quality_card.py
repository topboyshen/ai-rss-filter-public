"""Research and HTML shared by the model quality widget and its snapshot publisher."""

import logging
import threading
import time

from core.asset_mapping import get_mapping_version
from core.config import load_config
from core.user_feedback import resolve_scoring_contract
from services.backtest import render_backtest_compact_html, render_backtest_html, run_score_backtest
from services.mapping_validation import run_mapping_validation
from services.quality_bridge_preview import bridge_preview_data_version

logger = logging.getLogger(__name__)
_BACKTEST_CACHE: dict = {}
_BACKTEST_CACHE_LOCK = threading.Lock()
_BACKTEST_COMPUTE_LOCK = threading.Lock()
_BACKTEST_CACHE_TTL_SEC = 300.0
_BACKTEST_CACHE_MAX_ENTRIES = 16


class BacktestBusy(RuntimeError):
    """Another request is computing a research result in this process."""


def live_contract() -> tuple[str, str] | None:
    """Return the live score/mapping contract used to isolate cached audits.

    A contract lookup failure disables the server cache for that request.  A
    result from an unidentified contract must never be reused as if it belonged
    to a later scoring fingerprint or asset-mapping implementation.
    """
    try:
        cfg = resolve_scoring_contract(load_config(), register_snapshot=False)
        strategy_version = str(cfg.get("scoring_strategy_version") or "").strip()
        mapping_version = str(get_mapping_version() or "").strip()
    except Exception:
        logger.warning(
            "Model-quality cache contract unavailable; bypassing cache",
            exc_info=True,
        )
        return None
    if not strategy_version or not mapping_version:
        return None
    return strategy_version, mapping_version


def computed_contract(result: dict) -> tuple[str, str] | None:
    """Bind a completed score result to the exact contracts it evaluated.

    Either contract can change while a request is running. Cache and mapping
    assembly therefore follow both versions returned by the computation, never
    an optimistic pre-compute lookup or a later live mapping version.
    """
    strategy_version = str(result.get("strategy_version") or "").strip()
    mapping_version = str(result.get("mapping_version") or "").strip()
    if not strategy_version or not mapping_version:
        return None
    return strategy_version, mapping_version


def _computed_bridge_data_version(result: dict) -> str:
    """Bind a cached result to the bridge manifest it actually rendered."""
    comparison = result.get("audited_compatibility")
    if not isinstance(comparison, dict):
        return "none"
    preview = comparison.get("bridge_preview")
    if not isinstance(preview, dict):
        return "none"
    value = str(preview.get("data_version") or "").strip()
    return value or "none"


def _cached_research(key, bridge_version):
    with _BACKTEST_CACHE_LOCK:
        cached = _BACKTEST_CACHE.get(key)
        if cached and time.time() - cached[0] < _BACKTEST_CACHE_TTL_SEC:
            cached_bridge = str(cached[3]) if len(cached) > 3 else "none"
            if cached_bridge == bridge_version:
                return cached[1], cached[2]
    return None


def load_research(days: int, min_score: float | None, *, fresh: bool = False) -> tuple[dict, dict | None]:
    """Load one score/mapping pair. Publication always computes new SQLite results."""
    contract = None if fresh else live_contract()
    cache_key = (days, min_score, *contract) if contract is not None else None
    if cache_key is not None:
        bridge_version = bridge_preview_data_version(*contract)
        cached = _cached_research(cache_key, bridge_version)
        if cached is not None:
            return cached
    if not _BACKTEST_COMPUTE_LOCK.acquire(blocking=False):
        raise BacktestBusy
    try:
        if cache_key is not None:
            # A concurrent reader may have filled the cache before we took the lock.
            cached = _cached_research(cache_key, bridge_version)
            if cached is not None:
                return cached
        result = run_score_backtest(days=days, min_score=min_score)
        computed = computed_contract(result)
        mapping = run_mapping_validation(days=days, current_contract=computed)
        if computed is not None:
            key = (days, min_score, *computed)
            bridge_version = _computed_bridge_data_version(result)
            with _BACKTEST_CACHE_LOCK:
                _BACKTEST_CACHE[key] = (time.time(), result, mapping, bridge_version)
                while len(_BACKTEST_CACHE) > _BACKTEST_CACHE_MAX_ENTRIES:
                    _BACKTEST_CACHE.pop(next(iter(_BACKTEST_CACHE)))
        return result, mapping
    finally:
        _BACKTEST_COMPUTE_LOCK.release()


def render_research(result: dict, mapping: dict | None, *, compact: bool) -> str:
    renderer = render_backtest_compact_html if compact else render_backtest_html
    return renderer(result, mapping)
