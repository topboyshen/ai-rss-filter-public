"""Pure, provider-neutral orchestration for Scoring V3."""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Iterable

from .contract import (
    ContractError,
    SCORE_COMPONENTS_JSON_INSTRUCTION,
    hash_model_response,
    parse_score_response,
)
from .models import (
    AttemptOutcome,
    ContractStatus,
    LogicGroundingValidator,
    ProviderCompletion,
    ProviderInvalidCompletion,
    ProviderRequest,
    ReviewConfig,
    ScoreContent,
    ScorePhase,
    ScoreStatus,
    ScoringAttempt,
    ScoringInput,
    ScoringProvider,
    ScoringResult,
    TransportStatus,
)


_SAFE_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_SAFE_ERROR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]{0,63}$")


def _provider_name(provider: ScoringProvider) -> str:
    name = str(getattr(provider, "name", "") or "").strip()
    if not _SAFE_PROVIDER_RE.fullmatch(name):
        raise ValueError("provider name must be a bounded safe identifier")
    if not callable(getattr(provider, "complete", None)):
        raise TypeError(f"provider {name} does not implement complete(request)")
    return name


def _configured_model_name(provider: ScoringProvider, provider_name: str) -> str:
    configured = (
        getattr(provider, "model_name", None)
        or getattr(provider, "model", None)
        or provider_name
    )
    value = str(configured or "").strip()
    if not _SAFE_MODEL_RE.fullmatch(value):
        raise ValueError("provider model name must be a bounded safe identifier")
    return value


def _transport_error_code(exc: Exception) -> str:
    """Retain only the safe class name, never a possibly secret message."""

    value = type(exc).__name__
    return value if _SAFE_ERROR_RE.fullmatch(value) else "TransportError"


class ScoringV3Engine:
    """Run deterministic component scoring with bounded optional review.

    Provider/contract/grounding failures are retryable ``deferred`` results.
    ``failed`` is reserved for deterministic input or configuration failures.
    Every provider invocation creates exactly one :class:`ScoringAttempt`.
    """

    def __init__(
        self,
        providers: Iterable[ScoringProvider] = (),
        *,
        threshold: float = 7.0,
        reviewer: ScoringProvider | None = None,
        review_config: ReviewConfig | None = None,
        logic_grounding_validator: LogicGroundingValidator | None = None,
    ) -> None:
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float, Decimal))
            or not math.isfinite(float(threshold))
            or not 0 <= float(threshold) <= 10
        ):
            raise ValueError("threshold must be a finite number in 0..10")
        self._providers = tuple(providers)
        self._provider_names = tuple(_provider_name(item) for item in self._providers)
        self._provider_models = tuple(
            _configured_model_name(item, name)
            for item, name in zip(self._providers, self._provider_names)
        )
        if len(set(self._provider_names)) != len(self._provider_names):
            raise ValueError("provider names must be unique")
        self._reviewer = reviewer
        self._reviewer_name = _provider_name(reviewer) if reviewer is not None else ""
        self._reviewer_model = (
            _configured_model_name(reviewer, self._reviewer_name)
            if reviewer is not None
            else ""
        )
        self._review_config = review_config or ReviewConfig()
        if not isinstance(self._review_config, ReviewConfig):
            raise TypeError("review_config must be ReviewConfig")
        if logic_grounding_validator is not None and not callable(
            logic_grounding_validator
        ):
            raise TypeError("logic_grounding_validator must be callable")
        self._logic_grounding_validator = logic_grounding_validator
        parsed_threshold = Decimal(str(threshold))
        if parsed_threshold != parsed_threshold.quantize(Decimal("0.1")):
            raise ValueError("threshold must have at most one decimal place")
        self._threshold = float(parsed_threshold)

    @property
    def provider_names(self) -> tuple[str, ...]:
        return self._provider_names

    @property
    def reviewer_name(self) -> str:
        return self._reviewer_name

    @property
    def review_config(self) -> ReviewConfig:
        return self._review_config

    @property
    def threshold(self) -> float:
        return self._threshold

    def _closed_result(
        self,
        status: ScoreStatus,
        reason: str,
        attempts: list[ScoringAttempt],
        *,
        provider_name: str = "",
        model_name: str = "",
    ) -> ScoringResult:
        return ScoringResult(
            status=status,
            score=None,
            components=None,
            tag="",
            logic="",
            sentiment="",
            threshold=self._threshold,
            attempts=tuple(attempts),
            reason=reason,
            provider_name=provider_name,
            model_name=model_name,
        )

    def _validate_grounding(
        self, subject: ScoringInput, content: ScoreContent
    ) -> tuple[bool, str]:
        if self._logic_grounding_validator is None:
            return True, ""
        try:
            grounded = self._logic_grounding_validator(subject, content)
        except Exception:
            return False, "logic_grounding_error"
        if grounded is not True:
            return False, "logic_grounding_failed"
        return True, ""

    def _request_provider(
        self,
        provider: ScoringProvider,
        provider_name: str,
        configured_model: str,
        request: ProviderRequest,
    ) -> tuple[ScoreContent | None, ScoringAttempt]:
        """Invoke one provider and produce exactly one terminal attempt."""

        try:
            returned = provider.complete(request)
        except Exception as exc:
            return None, ScoringAttempt(
                phase=request.phase,
                provider_name=provider_name,
                transport_status=TransportStatus.TRANSPORT_FAILED,
                contract_status=ContractStatus.NOT_CHECKED,
                outcome=AttemptOutcome.DEFERRED,
                error_code=_transport_error_code(exc),
                model_name=configured_model,
            )

        if isinstance(returned, ProviderInvalidCompletion):
            return None, ScoringAttempt(
                phase=request.phase,
                provider_name=provider_name,
                transport_status=TransportStatus.RESPONSE_RECEIVED,
                contract_status=ContractStatus.INVALID,
                outcome=AttemptOutcome.DEFERRED,
                response_sha256=returned.response_sha256,
                error_code=returned.error_code,
                model_name=returned.model_name,
                latency_ms=returned.latency_ms,
                prompt_tokens=returned.prompt_tokens,
                completion_tokens=returned.completion_tokens,
                total_tokens=returned.total_tokens,
            )
        if isinstance(returned, ProviderCompletion):
            raw = returned.content
            model_name = returned.model_name
            latency_ms = returned.latency_ms
            prompt_tokens = returned.prompt_tokens
            completion_tokens = returned.completion_tokens
            total_tokens = returned.total_tokens
        elif isinstance(returned, str):
            raw = returned
            model_name = configured_model
            latency_ms = prompt_tokens = completion_tokens = total_tokens = 0
        else:
            return None, ScoringAttempt(
                phase=request.phase,
                provider_name=provider_name,
                transport_status=TransportStatus.RESPONSE_RECEIVED,
                contract_status=ContractStatus.INVALID,
                outcome=AttemptOutcome.DEFERRED,
                error_code="non_text_response",
                model_name=configured_model,
            )

        response_sha256 = hash_model_response(raw)
        metadata = {
            "response_sha256": response_sha256,
            "model_name": model_name,
            "latency_ms": latency_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        try:
            content = parse_score_response(raw)
        except ContractError as exc:
            return None, ScoringAttempt(
                phase=request.phase,
                provider_name=provider_name,
                transport_status=TransportStatus.RESPONSE_RECEIVED,
                contract_status=ContractStatus.INVALID,
                outcome=AttemptOutcome.DEFERRED,
                error_code=exc.code,
                **metadata,
            )
        grounded, grounding_error = self._validate_grounding(request.subject, content)
        if not grounded:
            return None, ScoringAttempt(
                phase=request.phase,
                provider_name=provider_name,
                transport_status=TransportStatus.RESPONSE_RECEIVED,
                contract_status=ContractStatus.INVALID,
                outcome=AttemptOutcome.DEFERRED,
                error_code=grounding_error,
                **metadata,
            )
        return content, ScoringAttempt(
            phase=request.phase,
            provider_name=provider_name,
            transport_status=TransportStatus.RESPONSE_RECEIVED,
            contract_status=ContractStatus.VALID,
            outcome=AttemptOutcome.SUCCEEDED,
            **metadata,
        )

    def score(self, subject: ScoringInput) -> ScoringResult:
        """Score one subject without any database, cache, or pipeline effects."""

        if not isinstance(subject, ScoringInput):
            return self._closed_result(ScoreStatus.FAILED, "invalid_input", [])
        if not self._providers:
            return self._closed_result(ScoreStatus.FAILED, "no_provider", [])

        attempts: list[ScoringAttempt] = []
        primary_content: ScoreContent | None = None
        primary_attempt: ScoringAttempt | None = None
        request = ProviderRequest(
            phase=ScorePhase.PRIMARY,
            subject=subject,
            contract_instruction=SCORE_COMPONENTS_JSON_INSTRUCTION,
        )
        for provider, provider_name, model_name in zip(
            self._providers, self._provider_names, self._provider_models
        ):
            content, attempt = self._request_provider(
                provider, provider_name, model_name, request
            )
            attempts.append(attempt)
            if content is not None:
                primary_content = content
                primary_attempt = attempt
                break
        if primary_content is None or primary_attempt is None:
            reason = (
                "contract_exhausted"
                if any(
                    item.contract_status is ContractStatus.INVALID
                    for item in attempts
                )
                else "provider_unavailable"
            )
            return self._closed_result(ScoreStatus.DEFERRED, reason, attempts)

        final_content = primary_content
        final_attempt = primary_attempt
        reviewed = False
        if self._review_config.should_review(primary_content.score):
            if self._reviewer is None:
                return self._closed_result(
                    ScoreStatus.FAILED,
                    "reviewer_unavailable",
                    attempts,
                    provider_name=primary_attempt.provider_name,
                    model_name=primary_attempt.model_name,
                )
            review_request = ProviderRequest(
                phase=ScorePhase.REVIEW,
                subject=subject,
                contract_instruction=SCORE_COMPONENTS_JSON_INSTRUCTION,
                proposed_content=primary_content,
            )
            review_content, review_attempt = self._request_provider(
                self._reviewer,
                self._reviewer_name,
                self._reviewer_model,
                review_request,
            )
            attempts.append(review_attempt)
            if review_content is None:
                return self._closed_result(
                    ScoreStatus.DEFERRED,
                    "review_deferred",
                    attempts,
                    provider_name=primary_attempt.provider_name,
                    model_name=primary_attempt.model_name,
                )
            delta = abs(
                Decimal(str(review_content.score))
                - Decimal(str(primary_content.score))
            )
            if delta > Decimal(str(self._review_config.max_delta)):
                return self._closed_result(
                    ScoreStatus.DEFERRED,
                    "review_conflict",
                    attempts,
                    provider_name=primary_attempt.provider_name,
                    model_name=primary_attempt.model_name,
                )
            # Within the bounded delta, the reviewer is the deterministic final
            # content owner.  Never average two scores or mix their fields.
            final_content = review_content
            final_attempt = review_attempt
            reviewed = True

        total = final_content.score
        status = (
            ScoreStatus.SCORED if total >= self._threshold else ScoreStatus.REJECTED
        )
        return ScoringResult(
            status=status,
            score=total,
            components=final_content.components,
            tag=final_content.tag,
            logic=final_content.logic,
            sentiment=final_content.sentiment,
            threshold=self._threshold,
            attempts=tuple(attempts),
            reason="threshold_met" if status is ScoreStatus.SCORED else "below_threshold",
            provider_name=final_attempt.provider_name,
            model_name=final_attempt.model_name,
            reviewed=reviewed,
        )

    def score_text(
        self,
        title: str,
        summary: str = "",
        *,
        context: str = "",
    ) -> ScoringResult:
        try:
            subject = ScoringInput(title=title, summary=summary, context=context)
        except (TypeError, ValueError):
            return self._closed_result(ScoreStatus.FAILED, "invalid_input", [])
        return self.score(subject)


ScoringEngine = ScoringV3Engine


__all__ = ["ScoringEngine", "ScoringV3Engine"]
