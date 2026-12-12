"""Provider-neutral Scoring V3 core.

The modules in this subpackage do not import the database, provider adapters,
or processing pipeline.
"""

from .contract import (
    COMPONENT_KEYS,
    COMPONENT_LIMITS,
    ContractError,
    SCORE_COMPONENTS_JSON_INSTRUCTION,
    hash_model_response,
    parse_components,
    parse_score_components,
    parse_score_response,
)
from .engine import ScoringEngine, ScoringV3Engine
from .models import (
    AttemptOutcome,
    ContractStatus,
    LogicGroundingValidator,
    ProviderCompletion,
    ProviderInvalidCompletion,
    ProviderRequest,
    ReviewConfig,
    ScoreComponents,
    ScoreContent,
    ScorePhase,
    ScoreStatus,
    ScoringAttempt,
    ScoringDecision,
    ScoringInput,
    ScoringProvider,
    ScoringResult,
    TransportStatus,
)

__all__ = [
    "AttemptOutcome",
    "COMPONENT_KEYS",
    "COMPONENT_LIMITS",
    "ContractStatus",
    "ContractError",
    "LogicGroundingValidator",
    "ProviderCompletion",
    "ProviderInvalidCompletion",
    "ProviderRequest",
    "ReviewConfig",
    "SCORE_COMPONENTS_JSON_INSTRUCTION",
    "ScoreComponents",
    "ScoreContent",
    "ScorePhase",
    "ScoreStatus",
    "ScoringAttempt",
    "ScoringDecision",
    "ScoringEngine",
    "ScoringInput",
    "ScoringProvider",
    "ScoringResult",
    "ScoringV3Engine",
    "TransportStatus",
    "hash_model_response",
    "parse_components",
    "parse_score_components",
    "parse_score_response",
]
