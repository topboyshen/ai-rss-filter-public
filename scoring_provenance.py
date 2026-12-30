"""Bounded scoring-resolution labels shared by scoring and persistence."""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

SEMANTIC_RESOLUTION_SAFE_NEUTRAL_CONTRACT = "safe_neutral_contract"
SEMANTIC_RESOLUTION_SAFE_NEUTRAL_GROUNDING = "safe_neutral_grounding"
SEMANTIC_RESOLUTION_SAFE_NEUTRAL_INITIAL = "safe_neutral_initial"
SEMANTIC_RESOLUTION_INSUFFICIENT_INPUT = "insufficient_input"
SEMANTIC_RESOLUTION_MARKET_FLASH = "market_flash_rule"
INSUFFICIENT_INPUT_TAG = "信息不足"
SAFE_NEUTRAL_CONTRACT_VALUES = (
    4.0,
    "其他",
    "来源未显示明确投资催化",
    "⚖️",
)


def is_fixed_safe_neutral_fields(score, tag, logic, direction) -> bool:
    """Exact content guard for legacy cache reads, without rewriting history."""
    return (score, tag, logic) == SAFE_NEUTRAL_CONTRACT_VALUES[:3] and direction in {
        "中性",
        "⚖️",
    }


def is_insufficient_input_fields(score, tag, logic, direction) -> bool:
    """Semantic 'not enough input' is a sentinel, never a substantive score."""
    try:
        zero_score = Decimal(str(score)).is_zero()
    except InvalidOperation:
        return False
    # The explanation stays free text: requiring a fixed menu pushed the model
    # to choose the sentinel far more often and cost relevant items.  What the
    # contract needs is an exact zero, the reserved tag, a recorded reason and
    # a neutral direction; the reserved tag is rejected otherwise.
    return (
        zero_score
        and tag == INSUFFICIENT_INPUT_TAG
        and bool(str(logic or "").strip())
        and str(direction or "").strip() in {"中性", "⚖️"}
    )


ALLOWED_SEMANTIC_RESOLUTIONS = frozenset(
    {
        "",
        SEMANTIC_RESOLUTION_SAFE_NEUTRAL_CONTRACT,
        SEMANTIC_RESOLUTION_SAFE_NEUTRAL_GROUNDING,
        SEMANTIC_RESOLUTION_SAFE_NEUTRAL_INITIAL,
        SEMANTIC_RESOLUTION_INSUFFICIENT_INPUT,
        SEMANTIC_RESOLUTION_MARKET_FLASH,
    }
)

SAFE_NEUTRAL_CONTRACT_SCORE_PATHS = {
    "stage1": "llm_safe_neutral_contract",
    "stage2": "stage2_safe_neutral_contract",
}

SAFE_NEUTRAL_GROUNDING_SCORE_PATHS = {
    "stage1": "llm_safe_neutral_grounding",
    "stage2": "stage2_safe_neutral_grounding",
}

SAFE_NEUTRAL_INITIAL_SCORE_PATHS = {
    "stage1": "llm_safe_neutral_initial",
    "stage2": "stage2_safe_neutral_initial",
}

INSUFFICIENT_INPUT_SCORE_PATHS = {
    "stage1": "insufficient_input",
    "stage2": "stage2_insufficient_input",
}

# A deterministic guard, not a model verdict: a terse index/asset move is a
# real subject and event, so it gets a low substantive score instead of the
# insufficient-input sentinel.  Kept out of NON_SUBSTANTIVE so it is never
# treated as a conservative neutral, and out of the exportable set because it
# is not model evidence.
MARKET_FLASH_TAG = "行情"
MARKET_FLASH_SCORE = 3.0
MARKET_FLASH_LOGIC = "标题含明确指数或资产价格变动，按行情快讯处理"
MARKET_FLASH_VALUES = (MARKET_FLASH_SCORE, MARKET_FLASH_TAG, MARKET_FLASH_LOGIC, "⚖️")
MARKET_FLASH_SCORE_PATHS = {
    "stage1": "market_flash_rule",
    "stage2": "stage2_market_flash_rule",
}

SAFE_NEUTRAL_SCORE_PATHS_BY_RESOLUTION = {
    SEMANTIC_RESOLUTION_SAFE_NEUTRAL_INITIAL: SAFE_NEUTRAL_INITIAL_SCORE_PATHS,
    SEMANTIC_RESOLUTION_SAFE_NEUTRAL_CONTRACT: (SAFE_NEUTRAL_CONTRACT_SCORE_PATHS),
    SEMANTIC_RESOLUTION_SAFE_NEUTRAL_GROUNDING: (SAFE_NEUTRAL_GROUNDING_SCORE_PATHS),
    SEMANTIC_RESOLUTION_INSUFFICIENT_INPUT: INSUFFICIENT_INPUT_SCORE_PATHS,
}

NON_SUBSTANTIVE_SCORE_PATHS = frozenset(
    path
    for paths in SAFE_NEUTRAL_SCORE_PATHS_BY_RESOLUTION.values()
    for path in paths.values()
)

# Share the same bounded paths across old and new query and display helpers.
INSUFFICIENT_INPUT_PATHS = INSUFFICIENT_INPUT_SCORE_PATHS
MARKET_FLASH_PATHS = frozenset(MARKET_FLASH_SCORE_PATHS.values())
FIXED_SAFE_NEUTRAL_SCORE_PATHS = NON_SUBSTANTIVE_SCORE_PATHS.difference(
    INSUFFICIENT_INPUT_SCORE_PATHS.values()
)

# Resolution-to-path lookup for the processor.  Safe-neutral resolutions stay
# non-substantive; the market-flash resolution is a substantive rule score.
RESOLUTION_SCORE_PATHS = {
    **SAFE_NEUTRAL_SCORE_PATHS_BY_RESOLUTION,
    SEMANTIC_RESOLUTION_MARKET_FLASH: MARKET_FLASH_SCORE_PATHS,
}

# These paths are audit/read-model states, not independent score evidence.
# They must never seed similarity copies or cross the Quant integration
# boundary, even if a legacy row carries an otherwise usable numeric score.
NON_EXPORTABLE_SCORE_PATHS = NON_SUBSTANTIVE_SCORE_PATHS | frozenset({
    "parse_error",
    "quality_quarantine",
    "similarity",
    *MARKET_FLASH_SCORE_PATHS.values(),
})

RECOGNIZED_SCORE_PATHS = frozenset({
    "llm",
    "stage2",
    "fast_pass",
    "local_reject",
    "fallback_local",
    "parse_error",
    "similarity",
    "quality_quarantine",
    "radar",
    *MARKET_FLASH_SCORE_PATHS.values(),
}) | NON_SUBSTANTIVE_SCORE_PATHS

PUBLIC_SCORE_PATHS = RECOGNIZED_SCORE_PATHS - (
    NON_SUBSTANTIVE_SCORE_PATHS | {"quality_quarantine"}
)

FORMAL_SIGNAL_SCORE_PATHS = (
    RECOGNIZED_SCORE_PATHS - NON_EXPORTABLE_SCORE_PATHS
)


def normalize_score_path(value: object) -> str:
    """Canonicalize the bounded score-path enum without touching model IDs."""
    return str(value or "").strip().casefold()


def scoring_contract_bucket(value: object) -> str:
    """Stable contract bucket; the rule patch and feedback suffix are metadata.

    A full identity looks like ``manual:patch`` or ``manual:patch:fb-...``.
    Read models compare this bucket so a code/config patch does not cut the
    posterior series; caches and provenance keep using the full identity.
    """
    text = str(value or "").strip()
    return text.split(":", 1)[0] if ":" in text else text


def scoring_rule_patch(value: object) -> str:
    """The rule-patch segment of a full identity, or "" when none is recorded."""
    parts = str(value or "").strip().split(":", 2)
    return parts[1] if len(parts) > 1 else ""


def is_recognized_score_path(value: object) -> bool:
    return normalize_score_path(value) in RECOGNIZED_SCORE_PATHS


def is_real_model_identity(value: object) -> bool:
    return str(value or "").strip().casefold() not in {
        "", "fallback_local", "local_safe_neutral", "local", "none", "unknown",
    }


def matches_scoring_model(
    path: str, selected_model: str, stage1_model: str, stage2_model: str
) -> bool:
    """Only the selected stage can attest to a direct model score."""
    if path not in {"llm", "stage2"} or not is_real_model_identity(selected_model):
        return False
    stage_model = stage1_model if path == "llm" else stage2_model
    return str(stage_model or "").strip() == selected_model


SAFE_NEUTRAL_SCORE_PATH_METADATA = {
    path: (stage, resolution)
    for resolution, paths in SAFE_NEUTRAL_SCORE_PATHS_BY_RESOLUTION.items()
    for stage, path in paths.items()
}

# Bounded, record-backed evidence notes for safe-neutral decisions.
# Written from the already-computed rejection reason, never generated text.
NEUTRAL_REASON_THEME = "theme"
NEUTRAL_REASON_FACTS = "facts"
NEUTRAL_REASON_CONTRACT = "contract"
NEUTRAL_REASON_INITIAL = "initial"
NEUTRAL_REASON_INSUFFICIENT = "insufficient"
NEUTRAL_EVIDENCE_REASONS = frozenset(
    {
        NEUTRAL_REASON_THEME,
        NEUTRAL_REASON_FACTS,
        NEUTRAL_REASON_CONTRACT,
        NEUTRAL_REASON_INITIAL,
        NEUTRAL_REASON_INSUFFICIENT,
    }
)

# One read-surface registry for every persisted score path.  Adding a path here
# is enough for dashboard count defaults, breakdown labels and reading labels;
# those surfaces must not keep parallel copies that drift.
FEED_SCORE_CATEGORY_LABELS = (
    ("passed", "正式达标"),
    ("below_threshold", "低于阈值"),
    ("similarity", "重复稿"),
    ("safe_contract", "格式/字段中性"),
    ("safe_grounding", "来源依据中性"),
    ("insufficient_input", "信息不足（0分）"),
    ("market_flash", "行情规则（3分）"),
    ("model_failure", "模型链路失败"),
    ("processing_error", "条目处理异常"),
    ("other_excluded", "其他未计入"),
)
FEED_SCORE_CATEGORY_LABEL_BY_KEY = dict(FEED_SCORE_CATEGORY_LABELS)
FEED_SCORE_CATEGORY_KEYS = tuple(FEED_SCORE_CATEGORY_LABEL_BY_KEY)
DEFAULT_FEED_SCORE_COUNTS = dict.fromkeys(FEED_SCORE_CATEGORY_KEYS, 0)


@dataclass(frozen=True)
class ScorePathSpec:
    """Category and human label for one persisted score path."""

    path_id: str
    category: str
    reading_label: str


SCORE_PATH_SPECS = {
    spec.path_id: spec
    for spec in (
        ScorePathSpec("llm", "", "模型评分"),
        ScorePathSpec("stage2", "", "模型二阶段评分"),
        ScorePathSpec("fast_pass", "", "本地快速规则"),
        ScorePathSpec("local_reject", "", "本地拒绝规则"),
        ScorePathSpec("fallback_local", "model_failure", "系统兜底"),
        ScorePathSpec("parse_error", "processing_error", "处理异常（解析失败）"),
        ScorePathSpec("quality_quarantine", "processing_error", "质量隔离"),
        ScorePathSpec("similarity", "similarity", "相似结果复用"),
        ScorePathSpec("radar", "", "雷达路径"),
        *(
            ScorePathSpec(path, "safe_contract", "保守中性")
            for path in SAFE_NEUTRAL_CONTRACT_SCORE_PATHS.values()
        ),
        *(
            ScorePathSpec(path, "safe_grounding", "保守中性")
            for path in SAFE_NEUTRAL_GROUNDING_SCORE_PATHS.values()
        ),
        *(
            ScorePathSpec(path, "other_excluded", "保守中性")
            for path in SAFE_NEUTRAL_INITIAL_SCORE_PATHS.values()
        ),
        *(
            ScorePathSpec(path, "insufficient_input", "信息不足（0分）")
            for path in INSUFFICIENT_INPUT_SCORE_PATHS.values()
        ),
        *(
            ScorePathSpec(path, "market_flash", "行情规则（3分）")
            for path in MARKET_FLASH_SCORE_PATHS.values()
        ),
    )
}

if set(SCORE_PATH_SPECS) != RECOGNIZED_SCORE_PATHS:
    raise RuntimeError(
        "score path registry is out of sync with RECOGNIZED_SCORE_PATHS"
    )
if not set(FEED_SCORE_CATEGORY_KEYS) >= {
    spec.category for spec in SCORE_PATH_SPECS.values() if spec.category
}:
    raise RuntimeError(
        "score path category is not declared in FEED_SCORE_CATEGORY_LABELS"
    )


def score_path_reading_label(value: object) -> str:
    """Reading-surface explanation for a persisted path; never guess."""
    spec = SCORE_PATH_SPECS.get(normalize_score_path(value))
    return spec.reading_label if spec else "未知路径"

# Public aggregate classification. Internal score paths may be renamed or
# extended; every recognized path maps to exactly one bounded public category.
PUBLIC_OVERVIEW_CATEGORY_LABELS = (
    ("llm", "模型直接结果"),
    ("stage2", "二阶段模型结果"),
    ("fixed_safe_neutral", "保守中性"),
    ("insufficient_input", "信息不足（0分）"),
    ("local_reject", "本地拒绝规则"),
    ("market_flash", "行情快讯规则"),
    ("fast_pass", "本地快速规则"),
    ("fallback_local", "本地兜底"),
    ("parse_error", "处理异常"),
    ("quality_quarantine", "隔离待处理"),
    ("similarity", "相似结果复用"),
    ("radar", "雷达修订"),
    ("non_substantive", "非实质内容"),
    ("unknown_path", "未知路径"),
)
PUBLIC_OVERVIEW_CATEGORY_LABEL_BY_KEY = dict(PUBLIC_OVERVIEW_CATEGORY_LABELS)
PUBLIC_OVERVIEW_UNKNOWN_CATEGORY = "unknown_path"
_PUBLIC_OVERVIEW_ORDER = {
    key: index for index, (key, _label) in enumerate(PUBLIC_OVERVIEW_CATEGORY_LABELS)
}
PUBLIC_OVERVIEW_PATH_CATEGORY = {
    "llm": "llm",
    "stage2": "stage2",
    "fast_pass": "fast_pass",
    "local_reject": "local_reject",
    "fallback_local": "fallback_local",
    "parse_error": "parse_error",
    "quality_quarantine": "quality_quarantine",
    "similarity": "similarity",
    "radar": "radar",
    **{path: "fixed_safe_neutral" for path in FIXED_SAFE_NEUTRAL_SCORE_PATHS},
    **{path: "insufficient_input" for path in INSUFFICIENT_INPUT_SCORE_PATHS.values()},
    **{path: "market_flash" for path in MARKET_FLASH_PATHS},
}
if set(PUBLIC_OVERVIEW_PATH_CATEGORY) != RECOGNIZED_SCORE_PATHS:
    raise RuntimeError("public overview path classification is incomplete")
if not set(PUBLIC_OVERVIEW_PATH_CATEGORY.values()) <= set(
    PUBLIC_OVERVIEW_CATEGORY_LABEL_BY_KEY
):
    raise RuntimeError("public overview category label is missing")


def classify_public_overview_paths(raw_paths: object) -> dict[str, int]:
    """Map internal or legacy public path counts into bounded public categories.

    Unknown keys never leak: their counts aggregate under ``unknown_path``.
    Invalid shapes raise instead of silently dropping observations.
    """
    if not isinstance(raw_paths, dict):
        raise ValueError("final_paths must be a mapping")
    counts: dict[str, int] = {}
    for key, value in raw_paths.items():
        if not isinstance(key, str) or type(value) is not int or value < 0:
            raise ValueError("invalid final_paths count")
        normalized = normalize_score_path(key)
        category = PUBLIC_OVERVIEW_PATH_CATEGORY.get(normalized)
        if category is None:
            if normalized in PUBLIC_OVERVIEW_CATEGORY_LABEL_BY_KEY:
                category = normalized
            else:
                category = PUBLIC_OVERVIEW_UNKNOWN_CATEGORY
        counts[category] = counts.get(category, 0) + value
    return {
        key: counts[key]
        for key in sorted(counts, key=lambda name: _PUBLIC_OVERVIEW_ORDER.get(name, 999))
    }


PUBLIC_METRIC_MIN_SAMPLES = 30
PUBLIC_METRIC_MIN_RESULT_DAYS = 30
PUBLIC_METRIC_PENDING_LABEL = "待积累"
_RETURN_AVERAGE_RE = re.compile(
    r"((?:clustered_)?(?:t[0-2]_)?)avg_(signal|excess)_return_pct\Z"
)


def metric_sample_sufficient(samples: object, unique_days: object) -> bool:
    """Direction and return display threshold: 30 samples and 30 result days."""
    return (
        type(samples) is int and type(unique_days) is int
        and samples >= PUBLIC_METRIC_MIN_SAMPLES
        and unique_days >= PUBLIC_METRIC_MIN_RESULT_DAYS
    )


def _metric_qualification_keys(key: str):
    """Return (eligibility flag, samples, unique days) keys for a metric."""
    if key in {"win_rate", "win_rate_ci95"}:
        return "sample_sufficient", "samples", "unique_days"
    if key.endswith("_win_rate_ci95"):
        base = key[:-len("_win_rate_ci95")]
    elif key.endswith("_win_rate"):
        base = key[:-len("_win_rate")]
    else:
        match = _RETURN_AVERAGE_RE.fullmatch(key)
        if match:
            prefix = f"{match.group(1)}{match.group(2)}"
            return (
                f"{prefix}_return_sample_sufficient",
                f"{prefix}_return_samples",
                f"{prefix}_return_unique_days",
            )
        if key == "theme_follow_rate":
            return (
                "theme_follow_sample_sufficient",
                "theme_follow_samples",
                "theme_follow_unique_days",
            )
        return None
    return (
        f"{base}_sample_sufficient",
        f"{base}_samples",
        f"{base}_unique_days",
    )


def _metric_evidence_supports_visibility(row: dict, flag_key: str, samples_key: str, days_key: str) -> bool:
    if row.get(flag_key) is not True:
        return False
    has_samples, has_days = samples_key in row, days_key in row
    if not has_samples and not has_days:
        return True
    if not (has_samples and has_days):
        return False
    return metric_sample_sufficient(row.get(samples_key), row.get(days_key))


def mask_unqualified_quality_metrics(row: dict) -> dict:
    """Hide governed metric values unless eligibility and counts agree.

    Sample counts, days and eligibility fields stay intact. A real zero stays
    visible when eligible; a missing eligibility field or an explicit flag that
    conflicts with present sample/day counts fails closed.
    """
    if not isinstance(row, dict):
        return row
    masked = dict(row)
    for key in row:
        if not isinstance(key, str):
            continue
        qualification = _metric_qualification_keys(key)
        if qualification is None:
            continue
        flag_key, samples_key, days_key = qualification
        if not _metric_evidence_supports_visibility(
            row, flag_key, samples_key, days_key,
        ):
            masked[key] = None
    return masked


def mask_public_quality_metrics(value):
    """Return a detached public copy with ineligible metric values masked."""
    if isinstance(value, dict):
        copied = {
            key: mask_public_quality_metrics(item)
            for key, item in value.items()
        }
        return mask_unqualified_quality_metrics(copied)
    if isinstance(value, list):
        return [mask_public_quality_metrics(item) for item in value]
    return value
