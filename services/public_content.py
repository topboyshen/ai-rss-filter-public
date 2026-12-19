"""Shared strict public article-link and source-label boundaries.

One rule set is used when the worker projects public JSON, when the reader
validates stored artifacts, and by the existing event home card.  No DNS or
network lookup occurs.  Legitimate business query parameters stay intact.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit

from services.event_radar_query import _safe_external_url


_SENSITIVE_WORDS = (
    "apikey", "accesskey", "token", "authorization", "password", "passwd",
    "secret", "signature", "credential", "session", "jwt", "bearer",
)
_PRIVATE_SOURCE_HOSTS = {
    "localhost", "rsshub", "ai-filter-web", "127.0.0.1", "::1",
}
_PRIVATE_SOURCE_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*\s*:\s*[/\\]{2}|^\s*[/\\]{2}|"
    r"^\s*[a-z][a-z0-9+.-]*:\S|"
    r"\b(?:api[-_ ]?key|access[-_ ]?token|authorization|password|secret|token|key|"
    r"bearer|cookie|session(?:id)?|jwt)\s*[=:]|(?:密钥|密码|令牌)\s*[=:：]|"
    r"\bbearer\s+\S+|"
    r"(?:\b(?:[a-z0-9-]+\.)+[a-z]{2,63}|\b\d{1,3}(?:\.\d{1,3}){3})"
    r"(?::\d+)?[/?:#]|%[0-9a-f]{2}|[\x00-\x1f\x7f])",
    re.IGNORECASE,
)


def sensitive_query_key(key: str) -> bool:
    # parse_qsl decodes one layer already. Reject still-encoded keys after a
    # bounded extra decode instead of risking disclosure through odd encodings.
    for _ in range(3):
        decoded = unquote(key)
        if decoded == key:
            break
        key = decoded
    if "%" in key:
        return True
    normalized = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", key).casefold())
    return normalized in {"key", "sig", "auth"} or any(
        word in normalized for word in _SENSITIVE_WORDS
    )


def public_article_url(
    value: object, *, normalize_scheme: bool = False, reject_whitespace: bool = False,
) -> str:
    """Return one safe public article URL or an empty string.

    Rejects private address literals, local hostnames, URL credentials and
    sensitive query/fragment parameters.  Safe query identities remain intact.
    JSON boundaries additionally reject literal Unicode whitespace so stored
    URLs always satisfy the frontend contract; percent-encoded values such as
    ``Annual%20Report.pdf`` remain valid.
    """
    url = _safe_external_url(value)
    if not url:
        return ""
    if reject_whitespace and any(char.isspace() or char == "\ufeff" for char in url):
        return ""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if "%" in host or not host:
            return ""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if (
                "." not in host
                or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".localdomain"))
                or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host)
            ):
                return ""
        else:
            if not address.is_global:
                return ""
        for component in (parsed.query, parsed.fragment):
            parameters = parse_qsl(
                component.replace(";", "&"), keep_blank_values=True, max_num_fields=256
            )
            if any(sensitive_query_key(key) for key, _value in parameters):
                return ""
    except (ValueError, UnicodeError):
        return ""
    if normalize_scheme:
        scheme = parsed.scheme.lower()
        url = scheme + url[len(parsed.scheme):]
    return url


def is_public_json_url(value: object) -> bool:
    """Contract form: lower-case http(s) URL that passes the strict public rule."""
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return False
    return public_article_url(value, reject_whitespace=True) == value


def public_source_name(value: object) -> str:
    """Return a safe public source label, or an empty string when unsafe."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    lowered = raw.casefold()
    if lowered in _PRIVATE_SOURCE_HOSTS:
        return ""
    decoded = unquote(unquote(raw))
    if _PRIVATE_SOURCE_RE.search(decoded):
        return ""
    return raw[:200]


def is_public_source_name(value: object) -> bool:
    if not isinstance(value, str) or value != value.strip():
        return False
    name = public_source_name(value)
    return bool(name) and name == value
