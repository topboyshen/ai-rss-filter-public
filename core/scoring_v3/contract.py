"""Strict, deterministic response contract for Scoring V3."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Any

from .models import ScoreComponents, ScoreContent


COMPONENT_KEYS = (
    "relevance",
    "materiality",
    "timeliness",
    "reliability",
)
CONTENT_KEYS = (*COMPONENT_KEYS, "tag", "logic", "sentiment")
COMPONENT_LIMITS = {
    "relevance": Decimal("3"),
    "materiality": Decimal("3"),
    "timeliness": Decimal("2"),
    "reliability": Decimal("2"),
}
MAX_MODEL_RESPONSE_CHARS = 4_096
_TENTH = Decimal("0.1")

SCORE_COMPONENTS_JSON_INSTRUCTION = """
只输出一个 JSON 对象，不要 Markdown、代码块、解释、总分或额外字段：
{"relevance":2.5,"materiality":3.0,"timeliness":1.5,"reliability":1.5,
 "tag":"宏观流动性","logic":"操作规模和期限支持市场流动性预期","sentiment":"看多"}
四个分项必须是 0.1 精度的 JSON 数字。relevance/materiality 范围 0..3，
timeliness/reliability 范围 0..2；tag 为 1-10 个字母或数字，logic 为 1-80
字符纯文本，sentiment 只能是“看多”“看空”“中性”。最终分数由本地程序
ROUND_HALF_UP 相加到 0.1，模型不得输出 score。
""".strip()


class ContractError(ValueError):
    """A sanitized model-response contract failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _DuplicateKeyError(ValueError):
    pass


def hash_model_response(raw: str) -> str:
    if not isinstance(raw, str):
        raise TypeError("raw model response must be text")
    # A provider SDK can expose a Python string containing an isolated UTF-16
    # surrogate even though it is not valid Unicode text.  Hash it
    # deterministically for correlation, then let the strict parser reject it.
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for key, value in pairs:
        if key in parsed:
            raise _DuplicateKeyError
        parsed[key] = value
    return parsed


def _reject_nonstandard_number(_value: str) -> None:
    raise ValueError("non-standard JSON number")


def _parse_component(name: str, value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ContractError("component_not_numeric")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ContractError("component_not_numeric") from None
    if not parsed.is_finite():
        raise ContractError("component_not_finite")
    if not Decimal("0") <= parsed <= COMPONENT_LIMITS[name]:
        raise ContractError("component_out_of_range")
    try:
        quantized = parsed.quantize(_TENTH)
    except InvalidOperation:
        raise ContractError("component_precision") from None
    if parsed != quantized:
        raise ContractError("component_precision")
    return parsed


def _plain_text(value: object, *, maximum: int, allow_alnum_only: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(
            char == "\ufffd" or 0xD800 <= ord(char) <= 0xDFFF
            for char in value
        )
        or "```" in value
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
        or (allow_alnum_only and not all(char.isalnum() for char in value))
    ):
        raise ContractError("invalid_text_field")
    return value


def parse_score_response(raw: object) -> ScoreContent:
    """Parse exact-key JSON into validated content without accepting a total."""

    if not isinstance(raw, str):
        raise ContractError("non_text_response")
    if (
        not raw.strip()
        or len(raw) > MAX_MODEL_RESPONSE_CHARS
        or any(
            char == "\ufffd" or 0xD800 <= ord(char) <= 0xDFFF
            for char in raw
        )
        or "```" in raw
    ):
        raise ContractError("invalid_json")
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_float=Decimal,
            parse_constant=_reject_nonstandard_number,
        )
    except _DuplicateKeyError:
        raise ContractError("duplicate_key") from None
    except (
        TypeError,
        ValueError,
        json.JSONDecodeError,
        InvalidOperation,
        RecursionError,
    ):
        raise ContractError("invalid_json") from None
    if not isinstance(parsed, dict):
        raise ContractError("not_an_object")
    if set(parsed) != set(CONTENT_KEYS) or len(parsed) != len(CONTENT_KEYS):
        raise ContractError("unexpected_keys")

    components = ScoreComponents(**{
        name: _parse_component(name, parsed[name]) for name in COMPONENT_KEYS
    })
    tag = _plain_text(parsed["tag"], maximum=10, allow_alnum_only=True)
    logic = _plain_text(parsed["logic"], maximum=80)
    sentiment = parsed["sentiment"]
    if not isinstance(sentiment, str) or sentiment not in {
        "看多",
        "看空",
        "中性",
    }:
        raise ContractError("invalid_sentiment")
    try:
        return ScoreContent(components, tag, logic, sentiment)
    except (TypeError, ValueError):
        raise ContractError("invalid_content") from None


def parse_score_components(raw: object) -> ScoreComponents:
    """Compatibility helper returning components from the full strict object."""

    return parse_score_response(raw).components


parse_components = parse_score_components


__all__ = [
    "COMPONENT_KEYS", "COMPONENT_LIMITS", "CONTENT_KEYS", "ContractError",
    "MAX_MODEL_RESPONSE_CHARS", "SCORE_COMPONENTS_JSON_INSTRUCTION",
    "hash_model_response", "parse_components", "parse_score_components",
    "parse_score_response",
]
