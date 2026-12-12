from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from core.scoring_v3 import (
    AttemptOutcome,
    ContractError,
    ContractStatus,
    ProviderCompletion,
    ProviderInvalidCompletion,
    ReviewConfig,
    ScoreComponents,
    ScorePhase,
    ScoreStatus,
    ScoringInput,
    ScoringResult,
    ScoringV3Engine,
    TransportStatus,
    parse_score_response,
)


def _payload(
    relevance=2.5,
    materiality=2.5,
    timeliness=1.5,
    reliability=1.5,
    *,
    tag="宏观流动性",
    logic="操作规模和期限影响市场流动性预期",
    sentiment="看多",
) -> str:
    return json.dumps(
        {
            "relevance": relevance,
            "materiality": materiality,
            "timeliness": timeliness,
            "reliability": reliability,
            "tag": tag,
            "logic": logic,
            "sentiment": sentiment,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


@dataclass
class StubProvider:
    name: str
    responses: list[object]
    model: str = "configured/model-v1"
    requests: list[object] = field(default_factory=list)

    def complete(self, request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def test_components_accept_decimal_tenths_and_compute_local_half_up_total():
    components = ScoreComponents(
        Decimal("2.5"), Decimal("2.5"), Decimal("1.5"), Decimal("2.0")
    )
    assert components.total == 8.5
    assert components.as_dict() == {
        "relevance": 2.5,
        "materiality": 2.5,
        "timeliness": 1.5,
        "reliability": 2.0,
    }
    with pytest.raises(ValueError):
        ScoreComponents(3.1, 0, 0, 0)
    with pytest.raises(ValueError):
        ScoreComponents(True, 0, 0, 0)
    with pytest.raises(ValueError):
        ScoreComponents(float("nan"), 0, 0, 0)
    with pytest.raises(ValueError):
        ScoreComponents(float("inf"), 0, 0, 0)
    with pytest.raises(ValueError, match="one decimal"):
        ScoreComponents(2.55, 0, 0, 0)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (
            '{"relevance":2.5,"relevance":2.0,"materiality":2.5,'
            '"timeliness":1.5,"reliability":1.5,"tag":"宏观",'
            '"logic":"逻辑完整","sentiment":"看多"}',
            "duplicate_key",
        ),
        (_payload()[:-1] + ',"score":8.0}', "unexpected_keys"),
        (
            json.dumps(
                {
                    key: value
                    for key, value in json.loads(_payload()).items()
                    if key != "logic"
                },
                ensure_ascii=False,
            ),
            "unexpected_keys",
        ),
        (_payload(relevance=True), "component_not_numeric"),
        (_payload(relevance=2.55), "component_precision"),
        (_payload(relevance=3.1), "component_out_of_range"),
        (
            _payload().replace('"relevance":2.5', '"relevance":1e999999999'),
            "component_out_of_range",
        ),
        (_payload(sentiment="震荡"), "invalid_sentiment"),
        (_payload(sentiment=[]), "invalid_sentiment"),
        (_payload(sentiment={}), "invalid_sentiment"),
        (_payload(tag="宏观-流动性"), "invalid_text_field"),
        (_payload(logic="\ud800"), "invalid_json"),
        ("```json\n" + _payload() + "\n```", "invalid_json"),
        (_payload() + " trailing", "invalid_json"),
        (
            _payload().replace('"relevance":2.5', '"relevance":NaN'),
            "invalid_json",
        ),
        (
            _payload().replace('"relevance":2.5', '"relevance":Infinity'),
            "invalid_json",
        ),
    ],
)
def test_contract_is_exact_key_duplicate_safe_and_semantically_strict(raw, code):
    with pytest.raises(ContractError) as caught:
        parse_score_response(raw)
    assert caught.value.code == code


def test_json_decoder_recursion_is_a_contract_failure_not_an_engine_crash(
    monkeypatch,
):
    import core.scoring_v3.contract as contract_module

    def recurse(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(contract_module.json, "loads", recurse)

    with pytest.raises(ContractError) as caught:
        parse_score_response(_payload())

    assert caught.value.code == "invalid_json"


def test_engine_exposes_v2_seam_fields_from_local_total():
    provider = StubProvider("primary-a", [_payload()])
    result = ScoringV3Engine([provider], threshold=7.0).score_text(
        "央行开展逆回购"
    )
    assert result.status is ScoreStatus.SCORED
    assert result.score == 8.0
    assert result.values == (8.0, "宏观流动性", "操作规模和期限影响市场流动性预期", "看多")
    assert result.provider_name == "primary-a"
    assert result.model_name == "configured/model-v1"
    assert len(result.attempts) == len(provider.requests) == 1
    attempt = result.attempts[0]
    assert attempt.transport_status is TransportStatus.RESPONSE_RECEIVED
    assert attempt.contract_status is ContractStatus.VALID
    assert attempt.outcome is AttemptOutcome.SUCCEEDED


@pytest.mark.parametrize(
    ("field", "value"),
    [("title", "\ud800"), ("summary", "\udfff"), ("context", "\ud800")],
)
def test_scoring_input_rejects_isolated_unicode_surrogates(field, value):
    kwargs = {"title": "valid title", "summary": "", "context": ""}
    kwargs[field] = value

    with pytest.raises(ValueError, match="valid Unicode"):
        ScoringInput(**kwargs)


def test_rejected_is_a_valid_below_threshold_model_decision():
    provider = StubProvider("primary", [_payload(1.0, 1.0, 1.0, 1.0)])
    result = ScoringV3Engine([provider], threshold=7).score_text("普通公告")
    assert result.status is ScoreStatus.REJECTED
    assert result.score == 4.0
    assert result.components == ScoreComponents(1, 1, 1, 1)
    assert result.reason == "below_threshold"


def test_provider_completion_binds_usage_latency_and_model_to_same_attempt():
    raw = _payload(3.0, 2.5, 1.5, 1.5)
    completion = ProviderCompletion(
        content=raw,
        model_name="vendor/model-2026-08",
        latency_ms=321,
        prompt_tokens=80,
        completion_tokens=20,
        total_tokens=100,
    )
    result = ScoringV3Engine(
        [StubProvider("provider", [completion], model="configured/fallback")]
    ).score_text("新闻")
    attempt = result.attempts[0]
    assert result.score == 8.5
    assert result.model_name == "vendor/model-2026-08"
    assert attempt.model_name == "vendor/model-2026-08"
    assert attempt.latency_ms == 321
    assert attempt.prompt_tokens == 80
    assert attempt.completion_tokens == 20
    assert attempt.total_tokens == 100
    assert attempt.response_sha256 == hashlib.sha256(raw.encode()).hexdigest()


def test_post_response_provider_validation_failure_is_not_a_transport_failure():
    rejected = ProviderInvalidCompletion(
        response_sha256="a" * 64,
        error_code="runtime_model_mismatch",
        model_name="configured/model-v1",
        latency_ms=25,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )
    result = ScoringV3Engine(
        [StubProvider("provider", [rejected], model="configured/model-v1")]
    ).score_text("新闻")

    assert result.status is ScoreStatus.DEFERRED
    assert result.reason == "contract_exhausted"
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.transport_status is TransportStatus.RESPONSE_RECEIVED
    assert attempt.contract_status is ContractStatus.INVALID
    assert attempt.response_sha256 == "a" * 64
    assert attempt.error_code == "runtime_model_mismatch"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"latency_ms": -1},
        {"prompt_tokens": -1},
        {"completion_tokens": -1},
        {"total_tokens": -1},
        {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 9},
        {"model_name": "bad model name"},
    ],
)
def test_provider_completion_metadata_is_strictly_bounded(kwargs):
    values = {"content": _payload(), "model_name": "model-v1", **kwargs}
    with pytest.raises(ValueError):
        ProviderCompletion(**values)


def test_static_no_provider_is_failed_but_transport_exhaustion_is_deferred():
    no_provider = ScoringV3Engine().score_text("待评分新闻")
    assert no_provider.status is ScoreStatus.FAILED
    assert no_provider.score is None
    assert no_provider.reason == "no_provider"

    secret = "sk-this-must-never-survive"
    providers = [
        StubProvider("down-a", [TimeoutError(secret)], model="model/a"),
        StubProvider("down-b", [RuntimeError("token=" + secret)], model="model/b"),
    ]
    exhausted = ScoringV3Engine(providers).score_text("待评分新闻")
    assert exhausted.status is ScoreStatus.DEFERRED
    assert exhausted.score is None
    assert exhausted.components is None
    assert len(exhausted.attempts) == sum(len(item.requests) for item in providers) == 2
    assert all(
        item.transport_status is TransportStatus.TRANSPORT_FAILED
        and item.contract_status is ContractStatus.NOT_CHECKED
        and item.outcome is AttemptOutcome.DEFERRED
        for item in exhausted.attempts
    )
    assert [item.model_name for item in exhausted.attempts] == ["model/a", "model/b"]
    assert secret not in repr(exhausted)
    assert secret not in json.dumps(exhausted.as_dict(), ensure_ascii=False)


def test_base_exceptions_are_not_swallowed_as_provider_failures():
    engine = ScoringV3Engine([StubProvider("interrupt", [KeyboardInterrupt()])])
    with pytest.raises(KeyboardInterrupt):
        engine.score_text("新闻")


def test_invalid_contracts_defer_and_later_provider_can_recover():
    invalid_only = StubProvider("invalid", ['{"score":5}'])
    deferred = ScoringV3Engine([invalid_only]).score_text("新闻")
    assert deferred.status is ScoreStatus.DEFERRED
    assert deferred.score is None
    assert deferred.reason == "contract_exhausted"
    assert len(deferred.attempts) == len(invalid_only.requests) == 1
    assert deferred.attempts[0].contract_status is ContractStatus.INVALID
    assert deferred.attempts[0].outcome is AttemptOutcome.DEFERRED

    providers = [
        StubProvider("timeout", [TimeoutError("private body")]),
        StubProvider("bad-contract", ['{"score":5}']),
        StubProvider("healthy", [_payload()]),
    ]
    recovered = ScoringV3Engine(providers).score_text("新闻")
    assert recovered.status is ScoreStatus.SCORED
    assert recovered.provider_name == "healthy"
    assert len(recovered.attempts) == sum(len(item.requests) for item in providers) == 3


def test_result_and_serialization_retain_hash_not_raw_completion_content():
    raw = _payload(2.0, 3.0, 1.0, 2.0, logic="唯一原文标记98765")
    result = ScoringV3Engine([StubProvider("hash-only", [raw])]).score_text("新闻")
    expected = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert result.response_hashes == (expected,)
    assert result.attempts[0].response_sha256 == expected
    serialized = result.as_dict()
    assert "content" not in serialized
    assert all("content" not in item for item in serialized["attempts"])
    assert raw not in repr(result)
    assert raw not in json.dumps(serialized, ensure_ascii=False)


def test_review_disabled_never_calls_reviewer_even_in_boundary():
    primary = StubProvider("primary", [_payload()])
    reviewer = StubProvider("reviewer", [_payload()])
    result = ScoringV3Engine(
        [primary], reviewer=reviewer, review_config=ReviewConfig(enabled=False)
    ).score_text("新闻")
    assert result.reviewed is False
    assert len(primary.requests) == 1
    assert reviewer.requests == []
    assert len(result.attempts) == 1


def test_review_enabled_with_bounds_runs_only_inside_half_open_interval():
    config = ReviewConfig(enabled=True, boundary_min=6.5, boundary_max=8.5, max_delta=1)
    outside_primary = StubProvider("primary", [_payload(3, 3, 2, 1)])  # 9.0
    outside_reviewer = StubProvider("reviewer", [_payload()])
    outside = ScoringV3Engine(
        [outside_primary], reviewer=outside_reviewer, review_config=config
    ).score_text("新闻")
    assert outside.reviewed is False
    assert outside_reviewer.requests == []

    inside_primary = StubProvider("primary", [_payload(2, 2, 1.5, 1.5, tag="初评")])  # 7.0
    inside_reviewer = StubProvider(
        "reviewer",
        [_payload(2.5, 2, 1.5, 1.5, tag="复核", logic="复核后的确定性最终逻辑")],
        model="review/model",
    )  # 7.5
    inside = ScoringV3Engine(
        [inside_primary], reviewer=inside_reviewer, review_config=config
    ).score_text("新闻")
    assert inside.reviewed is True
    assert inside.score == 7.5
    assert inside.tag == "复核"
    assert inside.logic == "复核后的确定性最终逻辑"
    assert inside.provider_name == "reviewer"
    assert inside.model_name == "review/model"
    assert len(inside.attempts) == len(inside_primary.requests) + len(inside_reviewer.requests) == 2
    assert inside_reviewer.requests[0].phase is ScorePhase.REVIEW
    assert inside_reviewer.requests[0].proposed_content.score == 7.0


def test_review_enabled_without_bounds_reviews_every_valid_score():
    reviewer = StubProvider("reviewer", [_payload(3, 3, 2, 1)])
    result = ScoringV3Engine(
        [StubProvider("primary", [_payload(3, 3, 2, 1)])],
        reviewer=reviewer,
        review_config=ReviewConfig(
            enabled=True, boundary_min=None, boundary_max=None, max_delta=0
        ),
    ).score_text("新闻")
    assert result.reviewed is True
    assert len(reviewer.requests) == 1


def test_review_conflict_or_invalid_response_defers_without_score():
    conflict = ScoringV3Engine(
        [StubProvider("primary", [_payload(2, 2, 1.5, 1.5)])],  # 7.0
        reviewer=StubProvider("reviewer", [_payload(3, 3, 2, 2)]),  # 10.0
        review_config=ReviewConfig(enabled=True, max_delta=1),
    ).score_text("新闻")
    assert conflict.status is ScoreStatus.DEFERRED
    assert conflict.score is None
    assert conflict.components is None
    assert conflict.reason == "review_conflict"

    invalid = ScoringV3Engine(
        [StubProvider("primary", [_payload(2, 2, 1.5, 1.5)])],
        reviewer=StubProvider("reviewer", ['{"approved":true}']),
        review_config=ReviewConfig(enabled=True),
    ).score_text("新闻")
    assert invalid.status is ScoreStatus.DEFERRED
    assert invalid.score is None
    assert invalid.reason == "review_deferred"
    assert invalid.attempts[-1].contract_status is ContractStatus.INVALID


def test_boundary_outside_does_not_require_configured_reviewer():
    provider = StubProvider("primary", [_payload(3, 3, 2, 1.5)])  # 9.5
    result = ScoringV3Engine(
        [provider],
        review_config=ReviewConfig(
            enabled=True, boundary_min=6.5, boundary_max=8.0
        ),
    ).score_text("新闻")
    assert result.status is ScoreStatus.SCORED
    assert result.score == 9.5
    assert result.reviewed is False
    assert len(provider.requests) == 1


def test_boundary_inside_without_reviewer_is_a_static_configuration_failure():
    provider = StubProvider("primary", [_payload(2, 2, 1.5, 1.5)])  # 7.0
    result = ScoringV3Engine(
        [provider],
        review_config=ReviewConfig(
            enabled=True, boundary_min=6.5, boundary_max=8.0
        ),
    ).score_text("新闻")
    assert result.status is ScoreStatus.FAILED
    assert result.score is None
    assert result.reason == "reviewer_unavailable"
    assert len(provider.requests) == 1
    assert len(result.attempts) == 1


def test_injected_numeric_grounding_validator_can_defer_model_content():
    observed = []

    def reject_numeric_logic(subject, content):
        observed.append((subject.title, content.logic))
        return False

    provider = StubProvider("primary", [_payload()])
    result = ScoringV3Engine(
        [provider], logic_grounding_validator=reject_numeric_logic
    ).score_text("5000亿元操作", "期限3个月")
    assert result.status is ScoreStatus.DEFERRED
    assert result.score is None
    assert result.reason == "contract_exhausted"
    assert result.attempts[0].error_code == "logic_grounding_failed"
    assert observed == [("5000亿元操作", "操作规模和期限影响市场流动性预期")]


def test_grounding_validator_exception_is_retryable_and_sanitized():
    def broken_validator(_subject, _content):
        raise RuntimeError("secret grounding body")

    result = ScoringV3Engine(
        [StubProvider("primary", [_payload()])],
        logic_grounding_validator=broken_validator,
    ).score_text("新闻")
    assert result.status is ScoreStatus.DEFERRED
    assert result.attempts[0].error_code == "logic_grounding_error"
    assert "secret grounding body" not in repr(result)


def test_failed_and_deferred_results_cannot_carry_score_or_content():
    for status in (ScoreStatus.DEFERRED, ScoreStatus.FAILED):
        with pytest.raises(ValueError, match="must not contain a score"):
            ScoringResult(
                status=status,
                score=5.0,
                components=ScoreComponents(2, 1, 1, 1),
                tag="宏观",
                logic="错误地保留了评分内容",
                sentiment="中性",
                threshold=7,
                reason="invalid_terminal_content",
            )


def test_threshold_and_result_reason_are_strict_safe_values():
    with pytest.raises(ValueError, match="at most one decimal"):
        ScoringV3Engine([], threshold=6.55)

    with pytest.raises(ValueError, match="non-empty"):
        ScoringResult(
            status=ScoreStatus.DEFERRED,
            score=None,
            components=None,
            tag="",
            logic="",
            sentiment="",
            threshold=7,
            reason="",
        )

    with pytest.raises(ValueError, match="one decimal"):
        ScoringResult(
            status=ScoreStatus.DEFERRED,
            score=None,
            components=None,
            tag="",
            logic="",
            sentiment="",
            threshold=6.55,
            reason="invalid_threshold",
        )


def test_invalid_input_fails_before_any_provider_call():
    provider = StubProvider("unused", [_payload()])
    result = ScoringV3Engine([provider]).score_text("   ")
    assert result.status is ScoreStatus.FAILED
    assert result.score is None
    assert result.reason == "invalid_input"
    assert provider.requests == []
