"""Deterministic qualification for event-layer possible-same shadow edges.

The rules are deliberately conservative and lexical.  They do not use a model,
do not call ``merge_events`` and do not relax the display Phase-2 guards.

A pair qualifies only when all of these hold:

* both events are present and active;
* their complete identity keys differ;
* the denial/correction marker is symmetric;
* the occurred-at gap is inside the bounded window;
* a shared named entity and a shared domain anchor exist;
* quantitative tokens agree, or a registered claim equivalence explains the
  one-sided number.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.digest_engine import normalize_event_identity_key
from services.display_title_fold import (
    has_denial_marker,
    normalize_display_headline,
    number_token_set,
)

METHOD_VERSION = "possible-same-v1"
MAX_OCCURRED_AT_GAP_SECONDS = 72 * 60 * 60
MAX_SOURCE_URIS = 20
MAX_SOURCE_URI_LENGTH = 2_048

# Only explicitly reviewed equivalences belong here.  Do not infer them from a
# bare similarity ratio; each entry is a product decision with an audit trail.
REGISTERED_CLAIM_EQUIVALENCES: tuple[tuple[str, str], ...] = (
    ("半壁江山", "占全球比重超过一半"),
    ("半壁江山", "全球比重超过一半"),
)

_LATIN_ENTITY_RE = re.compile(r"[a-z][a-z0-9&.+'-]{1,}")
_CJK_RUN_RE = re.compile("[一-鿿]+")
_TEMPORAL_NUMBER_RE = re.compile(
    r"(?:19|20)\d{2}\s*年(?:(?:上|下)半年?)?"
    r"|\d{1,2}\s*个?月"
    r"|\d{1,2}\s*日"
    r"|\d{1,2}\s*季度"
)

# Function words and generic news scaffolding.  A shared token in this set is
# not evidence that two events describe the same fact.
_GENERIC_LATIN = frozenset(
    {
        "ai",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "china",
        "chinese",
        "company",
        "corp",
        "could",
        "eu",
        "for",
        "from",
        "global",
        "has",
        "have",
        "in",
        "inc",
        "is",
        "it",
        "its",
        "ltd",
        "market",
        "may",
        "new",
        "news",
        "of",
        "on",
        "or",
        "said",
        "says",
        "st",
        "stock",
        "stocks",
        "that",
        "the",
        "this",
        "to",
        "uk",
        "us",
        "will",
        "with",
        "world",
    }
)
_GENERIC_CJK = frozenset(
    {
        "我国",
        "中国",
        "全球",
        "比重",
        "超过",
        "突破",
        "上半年",
        "下半年",
        "万千瓦",
        "警告",
        "联合",
        "确认",
        "研究",
        "成果",
        "技术",
        "迁移",
        "提前",
        "发布",
        "事件",
        "公司",
        "市场",
        "新闻",
        "报道",
        "记者",
        "今日",
        "昨日",
        "表示",
        "认为",
        "已经",
        "正在",
        "给出",
        "大限",
        "罕见",
        "底层",
        "封存",
        "攻破",
        "容量",
        "装机",
        "关于",
        "公告",
        "的公告",
        "股份",
        "有限",
        "证券",
        "代码",
        "简称",
        "董事会",
        "监事会",
        "股东",
        "年度",
        "项目",
        "变更",
        "部分",
        "进展",
        "签订",
        "签署",
        "日常",
        "经营",
    }
)


@dataclass(frozen=True)
class PossibleSameQualification:
    """Result of the deterministic pair check."""

    qualified: bool
    reason_codes: tuple[str, ...] = ()
    shared_anchors: tuple[str, ...] = ()
    evidence: Mapping[str, Any] = field(default_factory=dict)
    rejection_reason: str = ""
    method_version: str = METHOD_VERSION

    def __bool__(self) -> bool:
        return self.qualified


def _compact_title(title: str) -> str:
    return "".join(normalize_display_headline(title).split())


def _anchor_compact(title: str) -> str:
    compact = _compact_title(title)
    # Country prefixes are generic framing, not a shared subject.  Removing
    # them keeps the anchor on the domain phrase (海上风电, not 国海上风电).
    return compact.replace("我国", "").replace("中国", "")


def _latin_anchors(compact: str) -> tuple[str, ...]:
    anchors = {
        match.group(0)
        for match in _LATIN_ENTITY_RE.finditer(compact)
        if match.group(0) not in _GENERIC_LATIN
    }
    return tuple(sorted(anchors))


def _shared_cjk_anchors(left: str, right: str) -> tuple[str, ...]:
    def candidates(text: str) -> set[str]:
        values: set[str] = set()
        for run in _CJK_RUN_RE.findall(text):
            for size in range(2, min(6, len(run)) + 1):
                for start in range(0, len(run) - size + 1):
                    token = run[start : start + size]
                    if token not in _GENERIC_CJK:
                        values.add(token)
        return values

    shared = sorted(
        candidates(left) & candidates(right),
        key=lambda item: (-len(item), item),
    )
    selected: list[str] = []
    for token in shared:
        if any(token in existing for existing in selected):
            continue
        selected.append(token)
        if len(selected) >= 8:
            break
    return tuple(selected)


def _registered_claim_codes(left: str, right: str) -> tuple[str, ...]:
    codes: list[str] = []
    for first, second in REGISTERED_CLAIM_EQUIVALENCES:
        direct = first in left and second in right
        reverse = second in left and first in right
        if direct or reverse:
            code = f"claim_equiv:{first}={second}"
            if code not in codes:
                codes.append(code)
    return tuple(sorted(codes))


def _quantitative_numbers(title: str) -> frozenset[str]:
    compact = _compact_title(title)
    without_temporal = _TEMPORAL_NUMBER_RE.sub(" ", compact)
    return number_token_set(without_temporal)


def _source_uris(conn, event_id: str) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT DISTINCT source_uri FROM event_evidence "
            "WHERE event_id = ? AND source_uri <> '' "
            "ORDER BY observed_at DESC, source_uri LIMIT ?",
            (event_id, MAX_SOURCE_URIS),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    result: list[str] = []
    for row in rows:
        uri = str(row[0] or "").strip()
        if uri and len(uri) <= MAX_SOURCE_URI_LENGTH and uri not in result:
            result.append(uri)
    return result


def _side(value: object) -> dict[str, Any]:
    if isinstance(value, Mapping):
        title = str(value.get("title") or "").strip()
        event_id = str(value.get("event_id") or "").strip()
        merge_state = value.get("merge_state")
        merge_state = None if merge_state is None else str(merge_state).strip()
        occurred_at = value.get("occurred_at")
        if occurred_at is not None:
            if isinstance(occurred_at, bool) or not isinstance(occurred_at, int):
                raise ValueError("occurred_at must be an integer")
            if occurred_at < 0:
                raise ValueError("occurred_at must be non-negative")
        raw_sources = value.get("source_uris")
        if raw_sources is None:
            raw_sources = value.get("sources")
        if raw_sources is None:
            sources: Iterable[object] = ()
        elif isinstance(raw_sources, str):
            sources = (raw_sources,)
        elif isinstance(raw_sources, Iterable):
            sources = raw_sources
        else:
            raise ValueError("source_uris must be a string or iterable")
        source_uris: list[str] = []
        for source in sources:
            uri = str(source or "").strip()
            if not uri:
                continue
            if len(uri) > MAX_SOURCE_URI_LENGTH:
                raise ValueError("source URI is too long")
            if uri not in source_uris:
                source_uris.append(uri)
        if len(source_uris) > MAX_SOURCE_URIS:
            raise ValueError(f"too many source URIs (max {MAX_SOURCE_URIS})")
        identity_key = value.get("identity_key")
    else:
        title = str(value or "").strip()
        event_id = ""
        merge_state = None
        occurred_at = None
        source_uris = []
        identity_key = None
    if not title:
        raise ValueError("title must be a non-empty string")
    identity = (
        str(identity_key).strip()
        if identity_key is not None
        else normalize_event_identity_key(title)
    )
    if not identity:
        raise ValueError("identity_key must be a non-empty string")
    return {
        "event_id": event_id,
        "title": title,
        "identity_key": identity,
        "merge_state": merge_state,
        "occurred_at": occurred_at,
        "source_uris": source_uris,
    }


def _rejected(reason: str) -> PossibleSameQualification:
    return PossibleSameQualification(
        qualified=False,
        rejection_reason=reason,
    )


def qualify_possible_same_pair(
    left: object,
    right: object,
    *,
    window_seconds: int = MAX_OCCURRED_AT_GAP_SECONDS,
) -> PossibleSameQualification:
    """Check one pair without writing to the database.

    ``left`` and ``right`` accept a title string or a mapping with ``title``,
    ``event_id``, ``occurred_at``, ``merge_state``, ``identity_key`` and
    ``source_uris``.  The event-backed entry point below supplies all fields.
    """
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, int):
        raise ValueError("window_seconds must be an integer")
    if window_seconds < 0:
        raise ValueError("window_seconds must be non-negative")
    left_side = _side(left)
    right_side = _side(right)

    if (
        left_side["event_id"]
        and right_side["event_id"]
        and left_side["event_id"] == right_side["event_id"]
    ):
        return _rejected("event:same")
    for side in (left_side, right_side):
        state = side["merge_state"]
        if state is not None and state != "active":
            return _rejected(f"merge_state:{state or 'unknown'}")
    if left_side["identity_key"] == right_side["identity_key"]:
        return _rejected("identity:equal")
    if has_denial_marker(left_side["title"]) != has_denial_marker(
        right_side["title"]
    ):
        return _rejected("denial:asymmetric")
    left_at = left_side["occurred_at"]
    right_at = right_side["occurred_at"]
    window_checked = left_at is not None and right_at is not None
    if window_checked and abs(left_at - right_at) > window_seconds:
        return _rejected("window:outside")

    left_display = normalize_display_headline(left_side["title"])
    right_display = normalize_display_headline(right_side["title"])
    left_anchor_text = _anchor_compact(left_side["title"])
    right_anchor_text = _anchor_compact(right_side["title"])
    latin = tuple(
        sorted(set(_latin_anchors(left_display)) & set(_latin_anchors(right_display)))
    )
    cjk = _shared_cjk_anchors(left_anchor_text, right_anchor_text)
    claim_codes = _registered_claim_codes(left_anchor_text, right_anchor_text)
    left_numbers = _quantitative_numbers(left_side["title"])
    right_numbers = _quantitative_numbers(right_side["title"])

    if left_numbers == right_numbers:
        number_code = "numbers:equal" if left_numbers else "numbers:none"
    elif claim_codes and (not left_numbers or not right_numbers):
        number_code = "numbers:registered_claim_equivalence"
    else:
        return _rejected("numbers:conflict")

    latin_count = len(latin)
    cjk_max = max((len(item) for item in cjk), default=0)
    anchor_qualified = bool(
        (latin_count >= 2 and cjk_max >= 2)
        or (latin_count >= 1 and cjk_max >= 3)
        or (latin_count == 0 and cjk_max >= 4 and claim_codes)
    )
    if not anchor_qualified:
        return _rejected("anchors:insufficient")

    reasons: list[str] = []
    reasons.extend(f"shared_latin:{item}" for item in latin)
    reasons.extend(f"shared_cjk:{item}" for item in cjk)
    reasons.extend(claim_codes)
    reasons.append(number_code)
    reasons.append("identity:distinct")
    reasons.append("denial:symmetric")
    if window_checked:
        reasons.append("window:within")
    shared_anchors = tuple(sorted(set(latin).union(cjk), key=lambda item: (-len(item), item)))
    evidence = {
        "left": {
            "event_id": left_side["event_id"],
            "title": left_side["title"],
            "identity_key": left_side["identity_key"],
            "occurred_at": left_side["occurred_at"],
            "merge_state": left_side["merge_state"],
            "source_uris": list(left_side["source_uris"]),
        },
        "right": {
            "event_id": right_side["event_id"],
            "title": right_side["title"],
            "identity_key": right_side["identity_key"],
            "occurred_at": right_side["occurred_at"],
            "merge_state": right_side["merge_state"],
            "source_uris": list(right_side["source_uris"]),
        },
        "shared_anchors": list(shared_anchors),
        "method_version": METHOD_VERSION,
    }
    return PossibleSameQualification(
        qualified=True,
        reason_codes=tuple(dict.fromkeys(reasons)),
        shared_anchors=shared_anchors,
        evidence=evidence,
    )


def qualify_possible_same_events(
    conn,
    left_event_id: object,
    right_event_id: object,
    *,
    window_seconds: int = MAX_OCCURRED_AT_GAP_SECONDS,
) -> PossibleSameQualification:
    """Load two event rows and their sources, then qualify the pair."""
    left_id = str(left_event_id or "").strip()
    right_id = str(right_event_id or "").strip()
    if not left_id or not right_id:
        raise ValueError("event ids must be non-empty")
    rows = conn.execute(
        "SELECT event_id, title, occurred_at, merge_state, merged_into "
        "FROM events WHERE event_id IN (?, ?)",
        (left_id, right_id),
    ).fetchall()
    by_id = {str(row[0]): row for row in rows}
    if left_id not in by_id or right_id not in by_id:
        raise LookupError("possible-same event row is missing")
    sides: list[dict[str, Any]] = []
    for event_id in (left_id, right_id):
        row = by_id[event_id]
        sides.append(
            {
                "event_id": str(row[0]),
                "title": str(row[1]),
                "occurred_at": int(row[2]),
                "merge_state": str(row[3]),
                "merged_into": row[4],
                "source_uris": _source_uris(conn, event_id),
            }
        )
    return qualify_possible_same_pair(
        sides[0],
        sides[1],
        window_seconds=window_seconds,
    )


def possible_same_evidence_fingerprint(
    qualification: PossibleSameQualification,
) -> str:
    """Return the SHA-256 digest of the qualification reasons and evidence."""
    payload = {
        "method_version": qualification.method_version,
        "reason_codes": list(qualification.reason_codes),
        "evidence": dict(qualification.evidence),
    }
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def record_possible_same(
    conn,
    left_event_id: object,
    right_event_id: object,
    *,
    actor: str = "system",
    now: int | None = None,
    window_seconds: int = MAX_OCCURRED_AT_GAP_SECONDS,
):
    """Qualify and, when accepted, persist the shadow edge.

    The phase-1 storage schema must be initialized first with
    ``init_event_possible_same_schema``.  Returns
    ``(qualification, relation_key_or_none)``.  A rejected pair writes nothing.
    Event identity rows are never modified.
    """
    from db.event_possible_same import upsert_possible_same

    qualification = qualify_possible_same_events(
        conn,
        left_event_id,
        right_event_id,
        window_seconds=window_seconds,
    )
    if not qualification.qualified:
        return qualification, None
    key = upsert_possible_same(
        conn,
        left_event_id,
        right_event_id,
        reason_codes=qualification.reason_codes,
        evidence_fingerprint=possible_same_evidence_fingerprint(qualification),
        actor=actor,
        now=now,
    )
    return qualification, key


__all__ = [
    "MAX_OCCURRED_AT_GAP_SECONDS",
    "METHOD_VERSION",
    "PossibleSameQualification",
    "REGISTERED_CLAIM_EQUIVALENCES",
    "possible_same_evidence_fingerprint",
    "qualify_possible_same_events",
    "qualify_possible_same_pair",
    "record_possible_same",
]
