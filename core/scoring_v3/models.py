"""Provider-neutral value objects for the Scoring V3 pure core."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Protocol, runtime_checkable


_TENTH = Decimal("0.1")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_LATENCY_MS = 3_600_000
_MAX_TOKEN_COUNT = 100_000_000
_MAX_COMPLETION_CHARS = 64 * 1024


class ScoreStatus(str, Enum):
    SCORED = "scored"
    REJECTED = "rejected"
    DEFERRED = "deferred"
    FAILED = "failed"


class ScorePhase(str, Enum):
    PRIMARY = "primary"
    REVIEW = "review"


class AttemptOutcome(str, Enum):
    SUCCEEDED = "succeeded"
    DEFERRED = "deferred"
    FAILED = "failed"


class TransportStatus(str, Enum):
    RESPONSE_RECEIVED = "response_received"
    TRANSPORT_FAILED = "transport_failed"
    NOT_SENT = "not_sent"


class ContractStatus(str, Enum):
    VALID = "valid"
    INVALID = "invalid"
    NOT_CHECKED = "not_checked"


def _decimal_value(
    name: str,
    value: object,
    *,
    minimum: Decimal,
    maximum: Decimal,
    require_tenth: bool = False,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{name} must be numeric")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be numeric") from None
    if not parsed.is_finite() or not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be in {minimum}..{maximum}")
    quantized = parsed.quantize(_TENTH, rounding=ROUND_HALF_UP)
    if require_tenth and parsed != quantized:
        raise ValueError(f"{name} must have at most one decimal place")
    return quantized


def _bounded_nonnegative_int(name: str, value: object, maximum: int) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be an integer in 0..{maximum}")
    return value


def _valid_plain_text(value: object, *, maximum: int, allow_empty: bool = False) -> bool:
    return bool(
        isinstance(value, str)
        and value == value.strip()
        and len(value) <= maximum
        and (allow_empty or value)
        and not any(
            char == "\ufffd" or 0xD800 <= ord(char) <= 0xDFFF
            for char in value
        )
        and "```" not in value
        and not any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    )


@dataclass(frozen=True)
class ScoreComponents:
    """Four 0.1-resolution components whose sum is computed locally."""

    relevance: float | Decimal
    materiality: float | Decimal
    timeliness: float | Decimal
    reliability: float | Decimal

    def __post_init__(self) -> None:
        for name, maximum in (
            ("relevance", Decimal("3")),
            ("materiality", Decimal("3")),
            ("timeliness", Decimal("2")),
            ("reliability", Decimal("2")),
        ):
            normalized = _decimal_value(
                name,
                getattr(self, name),
                minimum=Decimal("0"),
                maximum=maximum,
                require_tenth=True,
            )
            object.__setattr__(self, name, float(normalized))

    @property
    def total_decimal(self) -> Decimal:
        return sum(
            (Decimal(str(getattr(self, name))) for name in (
                "relevance", "materiality", "timeliness", "reliability"
            )),
            Decimal("0"),
        ).quantize(_TENTH, rounding=ROUND_HALF_UP)

    @property
    def total(self) -> float:
        """Return the deterministic local 0..10 total rounded half-up."""

        return float(self.total_decimal)

    def as_dict(self) -> dict[str, float]:
        return {
            "relevance": float(self.relevance),
            "materiality": float(self.materiality),
            "timeliness": float(self.timeliness),
            "reliability": float(self.reliability),
        }


@dataclass(frozen=True)
class ScoreContent:
    """Validated structured model output before threshold selection."""

    components: ScoreComponents
    tag: str
    logic: str
    sentiment: str

    def __post_init__(self) -> None:
        if not isinstance(self.components, ScoreComponents):
            raise TypeError("components must be ScoreComponents")
        if not _valid_plain_text(self.tag, maximum=10) or not all(
            char.isalnum() for char in self.tag
        ):
            raise ValueError("tag must be 1-10 alphanumeric characters")
        if not _valid_plain_text(self.logic, maximum=80):
            raise ValueError("logic must be 1-80 characters of plain text")
        if not isinstance(self.sentiment, str) or self.sentiment not in {
            "看多",
            "看空",
            "中性",
        }:
            raise ValueError("sentiment must be 看多, 看空, or 中性")

    @property
    def score(self) -> float:
        return self.components.total

    def as_dict(self) -> dict[str, object]:
        return {
            **self.components.as_dict(),
            "tag": self.tag,
            "logic": self.logic,
            "sentiment": self.sentiment,
        }


@dataclass(frozen=True)
class ScoringInput:
    title: str
    summary: str = ""
    context: str = ""

    def __post_init__(self) -> None:
        for field_name, value, maximum in (
            ("title", self.title, 4_000),
            ("summary", self.summary, 32_000),
            ("context", self.context, 32_000),
        ):
            if (
                not isinstance(value, str)
                or len(value) > maximum
                or any(
                    char == "\ufffd" or 0xD800 <= ord(char) <= 0xDFFF
                    for char in value
                )
            ):
                raise ValueError(f"{field_name} must be bounded valid Unicode text")
        if not self.title.strip():
            raise ValueError("title must not be empty")


@dataclass(frozen=True)
class ProviderRequest:
    """Structured request independent of any provider wire format."""

    phase: ScorePhase
    subject: ScoringInput
    contract_instruction: str
    proposed_content: ScoreContent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.phase, ScorePhase):
            raise TypeError("phase must be a ScorePhase")
        if not isinstance(self.subject, ScoringInput):
            raise TypeError("subject must be a ScoringInput")
        if not isinstance(self.contract_instruction, str) or not self.contract_instruction:
            raise ValueError("contract_instruction must not be empty")
        if self.phase is ScorePhase.PRIMARY and self.proposed_content is not None:
            raise ValueError("primary request cannot contain proposed content")
        if self.phase is ScorePhase.REVIEW and self.proposed_content is None:
            raise ValueError("review request requires proposed content")

    @property
    def proposed_components(self) -> ScoreComponents | None:
        return self.proposed_content.components if self.proposed_content else None


@dataclass(frozen=True)
class ProviderCompletion:
    """Ephemeral provider response plus bounded usage/provenance metadata."""

    content: str
    model_name: str
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.content, str) or len(self.content) > _MAX_COMPLETION_CHARS:
            raise ValueError("content must be bounded text")
        if not _SAFE_MODEL_RE.fullmatch(self.model_name):
            raise ValueError("model_name must be a bounded safe identifier")
        _bounded_nonnegative_int("latency_ms", self.latency_ms, _MAX_LATENCY_MS)
        _bounded_nonnegative_int("prompt_tokens", self.prompt_tokens, _MAX_TOKEN_COUNT)
        _bounded_nonnegative_int(
            "completion_tokens", self.completion_tokens, _MAX_TOKEN_COUNT
        )
        _bounded_nonnegative_int("total_tokens", self.total_tokens, _MAX_TOKEN_COUNT)
        if self.total_tokens < self.prompt_tokens + self.completion_tokens:
            raise ValueError("total_tokens cannot be smaller than component token counts")


@dataclass(frozen=True)
class ProviderInvalidCompletion:
    """A received response rejected by the provider wire/binding adapter.

    The raw response is intentionally not representable.  This value carries
    only its digest and bounded metadata so the engine can distinguish a
    successful transport with an invalid response contract from a network
    failure.
    """

    response_sha256: str
    error_code: str
    model_name: str
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def __post_init__(self) -> None:
        if not _SAFE_CODE_RE.fullmatch(self.error_code):
            raise ValueError("error_code must be a bounded safe identifier")
        if self.response_sha256:
            if not _SHA256_RE.fullmatch(self.response_sha256):
                raise ValueError(
                    "response_sha256 must be a lowercase SHA-256 digest"
                )
        elif self.error_code != "non_text_response":
            raise ValueError(
                "only a non-text response may omit response_sha256"
            )
        if not _SAFE_MODEL_RE.fullmatch(self.model_name):
            raise ValueError("model_name must be a bounded safe identifier")
        _bounded_nonnegative_int("latency_ms", self.latency_ms, _MAX_LATENCY_MS)
        _bounded_nonnegative_int("prompt_tokens", self.prompt_tokens, _MAX_TOKEN_COUNT)
        _bounded_nonnegative_int(
            "completion_tokens", self.completion_tokens, _MAX_TOKEN_COUNT
        )
        _bounded_nonnegative_int("total_tokens", self.total_tokens, _MAX_TOKEN_COUNT)
        if self.total_tokens < self.prompt_tokens + self.completion_tokens:
            raise ValueError("total_tokens cannot be smaller than component token counts")


@runtime_checkable
class ScoringProvider(Protocol):
    name: str

    def complete(
        self, request: ProviderRequest
    ) -> str | ProviderCompletion | ProviderInvalidCompletion:
        """Return model text/metadata or raise an ordinary transport exception."""


@runtime_checkable
class LogicGroundingValidator(Protocol):
    def __call__(self, subject: ScoringInput, content: ScoreContent) -> bool:
        """Return True only when numeric claims in logic are grounded."""


@dataclass(frozen=True)
class ReviewConfig:
    """Bounded policy for optional second-pass review."""

    enabled: bool = False
    boundary_min: float | Decimal | None = 6.5
    boundary_max: float | Decimal | None = 8.5
    max_delta: float | Decimal = 1.0

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be boolean")
        if (self.boundary_min is None) != (self.boundary_max is None):
            raise ValueError("boundary_min and boundary_max must both be set or both be None")
        if self.boundary_min is not None:
            low = _decimal_value(
                "boundary_min", self.boundary_min,
                minimum=Decimal("0"), maximum=Decimal("10"), require_tenth=True,
            )
            high = _decimal_value(
                "boundary_max", self.boundary_max,
                minimum=Decimal("0"), maximum=Decimal("10"), require_tenth=True,
            )
            if low >= high:
                raise ValueError("boundary_min must be below boundary_max")
            object.__setattr__(self, "boundary_min", float(low))
            object.__setattr__(self, "boundary_max", float(high))
        delta = _decimal_value(
            "max_delta", self.max_delta,
            minimum=Decimal("0"), maximum=Decimal("10"), require_tenth=True,
        )
        object.__setattr__(self, "max_delta", float(delta))

    def should_review(self, score: float) -> bool:
        if not self.enabled:
            return False
        if self.boundary_min is None or self.boundary_max is None:
            return True
        return float(self.boundary_min) <= score < float(self.boundary_max)


@dataclass(frozen=True)
class ScoringAttempt:
    """One provider invocation with transport and contract terminal state."""

    phase: ScorePhase
    provider_name: str
    transport_status: TransportStatus
    contract_status: ContractStatus
    outcome: AttemptOutcome
    response_sha256: str = ""
    error_code: str = ""
    model_name: str = ""
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.phase, ScorePhase):
            raise TypeError("phase must be a ScorePhase")
        if not isinstance(self.transport_status, TransportStatus):
            raise TypeError("transport_status must be a TransportStatus")
        if not isinstance(self.contract_status, ContractStatus):
            raise TypeError("contract_status must be a ContractStatus")
        if not isinstance(self.outcome, AttemptOutcome):
            raise TypeError("outcome must be an AttemptOutcome")
        if not _SAFE_CODE_RE.fullmatch(self.provider_name):
            raise ValueError("provider_name must be a bounded safe identifier")
        if self.model_name and not _SAFE_MODEL_RE.fullmatch(self.model_name):
            raise ValueError("model_name must be a bounded safe identifier")
        if self.response_sha256 and not _SHA256_RE.fullmatch(self.response_sha256):
            raise ValueError("response_sha256 must be a lowercase SHA-256 digest")
        if self.error_code and not _SAFE_CODE_RE.fullmatch(self.error_code):
            raise ValueError("error_code must be a bounded safe identifier")
        if self.outcome is AttemptOutcome.SUCCEEDED:
            if self.error_code:
                raise ValueError("successful attempts cannot have an error_code")
            if (
                self.transport_status is not TransportStatus.RESPONSE_RECEIVED
                or self.contract_status is not ContractStatus.VALID
                or not self.response_sha256
            ):
                raise ValueError(
                    "successful attempts require a hashed valid received response"
                )
        elif not self.error_code:
            raise ValueError("non-successful attempts require an error_code")
        if self.transport_status is TransportStatus.TRANSPORT_FAILED:
            if (
                self.contract_status is not ContractStatus.NOT_CHECKED
                or self.outcome is not AttemptOutcome.DEFERRED
                or self.response_sha256
            ):
                raise ValueError("transport failure must be deferred and not contract-checked")
        if self.contract_status is ContractStatus.INVALID and (
            self.transport_status is not TransportStatus.RESPONSE_RECEIVED
            or self.outcome is not AttemptOutcome.DEFERRED
        ):
            raise ValueError("invalid contract must be a deferred received response")
        if self.transport_status is TransportStatus.NOT_SENT and (
            self.contract_status is not ContractStatus.NOT_CHECKED
            or self.outcome is not AttemptOutcome.FAILED
        ):
            raise ValueError("not-sent attempt must be a deterministic failed outcome")
        _bounded_nonnegative_int("latency_ms", self.latency_ms, _MAX_LATENCY_MS)
        _bounded_nonnegative_int("prompt_tokens", self.prompt_tokens, _MAX_TOKEN_COUNT)
        _bounded_nonnegative_int(
            "completion_tokens", self.completion_tokens, _MAX_TOKEN_COUNT
        )
        _bounded_nonnegative_int("total_tokens", self.total_tokens, _MAX_TOKEN_COUNT)
        if self.total_tokens < self.prompt_tokens + self.completion_tokens:
            raise ValueError("total_tokens cannot be smaller than component token counts")

    def as_dict(self) -> dict[str, object]:
        return {
            "phase": self.phase.value,
            "provider_name": self.provider_name,
            "transport_status": self.transport_status.value,
            "contract_status": self.contract_status.value,
            "outcome": self.outcome.value,
            "response_sha256": self.response_sha256,
            "error_code": self.error_code,
            "model_name": self.model_name,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(frozen=True)
class ScoringResult:
    """Fail-closed V3 decision; model content is not representable here."""

    status: ScoreStatus
    score: float | None
    components: ScoreComponents | None
    tag: str
    logic: str
    sentiment: str
    threshold: float
    attempts: tuple[ScoringAttempt, ...] = ()
    reason: str = ""
    provider_name: str = ""
    model_name: str = ""
    reviewed: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.status, ScoreStatus):
            raise TypeError("status must be a ScoreStatus")
        threshold = _decimal_value(
            "threshold", self.threshold,
            minimum=Decimal("0"), maximum=Decimal("10"), require_tenth=True,
        )
        object.__setattr__(self, "threshold", float(threshold))
        if not isinstance(self.attempts, tuple) or any(
            not isinstance(attempt, ScoringAttempt) for attempt in self.attempts
        ):
            raise TypeError("attempts must be a tuple of ScoringAttempt values")
        if not isinstance(self.reason, str) or not _SAFE_CODE_RE.fullmatch(
            self.reason
        ):
            raise ValueError("reason must be a non-empty bounded safe identifier")
        if self.provider_name and not _SAFE_CODE_RE.fullmatch(self.provider_name):
            raise ValueError("provider_name must be a bounded safe identifier")
        if self.model_name and not _SAFE_MODEL_RE.fullmatch(self.model_name):
            raise ValueError("model_name must be a bounded safe identifier")

        terminal = self.status in {ScoreStatus.SCORED, ScoreStatus.REJECTED}
        if terminal:
            if self.components is None or self.score is None:
                raise ValueError("scored/rejected results require components and score")
            score = _decimal_value(
                "score", self.score,
                minimum=Decimal("0"), maximum=Decimal("10"), require_tenth=True,
            )
            object.__setattr__(self, "score", float(score))
            if float(score) != self.components.total:
                raise ValueError("score must equal the local component total")
            # Reuse ScoreContent to enforce the exact public content invariant.
            ScoreContent(self.components, self.tag, self.logic, self.sentiment)
            if not self.provider_name or not self.model_name:
                raise ValueError("scored/rejected results require bound provenance")
            if self.status is ScoreStatus.SCORED and float(score) < float(threshold):
                raise ValueError("scored status requires score at or above threshold")
            if self.status is ScoreStatus.REJECTED and float(score) >= float(threshold):
                raise ValueError("rejected status requires score below threshold")
        else:
            if self.score is not None or self.components is not None:
                raise ValueError("deferred/failed results must not contain a score")
            if self.tag or self.logic or self.sentiment:
                raise ValueError("deferred/failed results must not contain scored content")
        if self.reviewed and not terminal:
            raise ValueError("only scored/rejected results can have an accepted review")

    @property
    def values(self) -> tuple[float, str, str, str] | None:
        """V2-seam-compatible fields for successful/rejected decisions."""

        if self.score is None:
            return None
        return self.score, self.tag, self.logic, self.sentiment

    @property
    def response_hashes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            attempt.response_sha256
            for attempt in self.attempts
            if attempt.response_sha256
        ))

    def as_dict(self) -> dict[str, object]:
        """Return persistence-safe metadata and never raw model content."""

        return {
            "status": self.status.value,
            "score": self.score,
            "components": self.components.as_dict() if self.components else None,
            "tag": self.tag,
            "logic": self.logic,
            "sentiment": self.sentiment,
            "threshold": self.threshold,
            "attempts": [attempt.as_dict() for attempt in self.attempts],
            "reason": self.reason,
            "provider_name": self.provider_name,
            "model_name": self.model_name,
            "reviewed": self.reviewed,
            "response_hashes": list(self.response_hashes),
        }


ScoringDecision = ScoringResult


__all__ = [
    "AttemptOutcome", "ContractStatus", "LogicGroundingValidator",
    "ProviderCompletion", "ProviderInvalidCompletion", "ProviderRequest", "ReviewConfig", "ScoreComponents",
    "ScoreContent", "ScorePhase", "ScoreStatus", "ScoringAttempt",
    "ScoringDecision", "ScoringInput", "ScoringProvider", "ScoringResult",
    "TransportStatus",
]
