"""Fixed production Scrapling source profiles and strict feed validation.

The registry is deliberately code-owned: private runtime YAML appends only the
reviewed feed entries and enables them, while endpoints and selectors stay
fixed here. This module is stdlib-only and safe to import from core.config.
"""
from __future__ import annotations

from urllib.parse import urlsplit

FIXED_SOURCES = {
    "safe-data": {
        "listing_url": "https://www.safe.gov.cn/safe/sjjd/index.html",
        "channel_title": "国家外汇管理局 · 数据解读",
        "channel_description": "公开列表，发布日期精度为日",
        "timezone": "Asia/Shanghai",
        "encoding": "utf-8",
        "item_selector": "div.list_conr > ul > li",
        "title_selector": ":scope > dt > a",
        "link_selector": ":scope > dt > a",
        "time_selector": "",
        "listing_date_selector": ":scope > dd",
        "listing_date_format": "%Y-%m-%d",
    },
    "ndrc-notices": {
        "listing_url": "https://www.ndrc.gov.cn/xxgk/zcfb/tz/index.html",
        "channel_title": "国家发展改革委 · 政策通知",
        "channel_description": "公开列表，发布日期精度为日",
        "timezone": "Asia/Shanghai",
        "encoding": "utf-8",
        "item_selector": "div.list > ul.u-list > li:not(.empty)",
        "title_selector": ":scope > a",
        "link_selector": ":scope > a",
        "time_selector": "",
        "listing_date_selector": ":scope > span",
        "listing_date_format": "%Y/%m/%d",
    },
}
FIXED_URLS = frozenset(profile["listing_url"] for profile in FIXED_SOURCES.values())
_SENSITIVE_MARKERS = (
    "token", "secret", "signature", "credential", "password", "passwd",
    "api_key", "apikey", "access_key", "private_key", "session",
    "cookie", "jwt", "auth",
)


def _query_has_sensitive_parameter(query: str) -> bool:
    from urllib.parse import unquote_plus

    for part in str(query or "").split("&"):
        if not part:
            continue
        key = unquote_plus(part.split("=", 1)[0]).strip().lower().replace("-", "_")
        if not key:
            continue
        if key in {"key", "sig", "sign"}:
            return True
        if any(marker in key for marker in _SENSITIVE_MARKERS):
            return True
        if any(segment in {"key", "sig", "sign"} for segment in key.split("_")):
            return True
    return False


_FIXED_ENDPOINT_BASES = (
    ("www.safe.gov.cn", "/safe/sjjd/"),
    ("www.ndrc.gov.cn", "/xxgk/zcfb/tz/"),
)


def is_scrapling_feed_config(feed: object) -> bool:
    """True when a feed entry declares or targets the Scrapling integration."""
    if not isinstance(feed, dict):
        return False
    if "scrapling" in feed:
        return True
    if feed.get("type") == "scrapling":
        return True
    return is_scrapling_endpoint_url(feed.get("url"))


def is_scrapling_endpoint_url(url: object) -> bool:
    """True for fixed endpoints and path variants that must stay Worker-only."""
    if isinstance(url, str) and url in FIXED_URLS:
        return True
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme.casefold() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.fragment
    ):
        return False
    host = (parsed.hostname or "").casefold()
    path = parsed.path or "/"
    return any(host == base_host and path.startswith(base_path) for base_host, base_path in _FIXED_ENDPOINT_BASES)


def is_scrapling_feed_url(cfg: object, url: object) -> bool:
    feeds = (cfg or {}).get("feeds") if isinstance(cfg, dict) else None
    if not isinstance(feeds, list):
        return False
    return any(
        isinstance(feed, dict) and feed.get("url") == url
        and is_scrapling_feed_config(feed)
        for feed in feeds
    )


def is_scrapling_url(cfg: object, url: object) -> bool:
    return is_scrapling_feed_url(cfg, url) or is_scrapling_endpoint_url(url)


def profile_for_source(source_id: object) -> dict | None:
    if not isinstance(source_id, str) or source_id not in FIXED_SOURCES:
        return None
    return dict(FIXED_SOURCES[source_id])


_APPROVED_SOURCE_NAMES = {
    "safe-data": "国家外汇管理局·数据解读",
    "ndrc-notices": "国家发改委·政策通知",
}
_APPROVED_FEED_FIELDS = frozenset({
    "name", "url", "enabled", "max_entries", "pass_threshold",
    "aggregation_threshold", "notify_threshold", "irrelevance_floor",
    "prompt", "tier", "type", "scrapling",
})
_APPROVED_TEXT = {"prompt": "macro", "tier": "official"}
_APPROVED_NUMBERS = {
    "pass_threshold": 5.0, "aggregation_threshold": 6.2,
    "notify_threshold": 7.8, "irrelevance_floor": 6.5,
}


def validate_scrapling_feed(feed: object, *, require_enabled: bool = False) -> str:
    """Validate one fixed-template Scrapling feed and return its source id."""
    if not isinstance(feed, dict):
        raise ValueError("scrapling feed must be a mapping")
    if set(feed) != _APPROVED_FEED_FIELDS:
        raise ValueError("scrapling feed fields differ from approved template")
    if feed.get("type") != "scrapling":
        raise ValueError("scrapling feed type must be scrapling")
    scrapling = feed.get("scrapling")
    if not isinstance(scrapling, dict) or set(scrapling) != {"source"}:
        raise ValueError("scrapling feed options must contain only source")
    source_id = scrapling.get("source")
    profile = profile_for_source(source_id)
    if profile is None:
        raise ValueError("unknown scrapling source")
    url = feed.get("url")
    if not isinstance(url, str) or url != profile["listing_url"]:
        raise ValueError("scrapling feed endpoint mismatch")
    if _query_has_sensitive_parameter(urlsplit(url).query):
        raise ValueError("scrapling feed endpoint not allowed")
    if "enabled" not in feed or type(feed["enabled"]) is not bool:
        raise ValueError("scrapling feed enabled must be a boolean")
    if require_enabled and feed["enabled"] is not True:
        raise ValueError("scrapling feed is not enabled")
    if feed.get("name") != _APPROVED_SOURCE_NAMES[source_id]:
        raise ValueError("scrapling feed name differs from approved template")
    if type(feed.get("max_entries")) is not int or feed["max_entries"] != 8:
        raise ValueError("scrapling feed max_entries must be 8")
    for key, expected in _APPROVED_TEXT.items():
        if feed.get(key) != expected:
            raise ValueError("scrapling feed policy differs from approved template")
    for key, expected in _APPROVED_NUMBERS.items():
        value = feed.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or float(value) != expected):
            raise ValueError("scrapling feed policy differs from approved template")
    return source_id


def validate_scrapling_config(cfg: object) -> None:
    """Reject duplicate source ids, endpoint collisions and malformed entries."""
    feeds = (cfg or {}).get("feeds") if isinstance(cfg, dict) else None
    if not isinstance(feeds, list):
        return
    scrapling_names: set[str] = set()
    scrapling_urls: set[str] = set()
    sources: set[str] = set()
    for index, feed in enumerate(feeds):
        if not isinstance(feed, dict) or not is_scrapling_feed_config(feed):
            continue
        try:
            source_id = validate_scrapling_feed(feed)
        except ValueError as exc:
            raise ValueError(f"feeds[{index}]: {exc}") from None
        name, url = feed["name"], feed["url"]
        if source_id in sources:
            raise ValueError(f"feeds[{index}]: duplicate scrapling source")
        if name in scrapling_names:
            raise ValueError(f"feeds[{index}]: duplicate feed name")
        if url in scrapling_urls:
            raise ValueError(f"feeds[{index}]: duplicate feed endpoint")
        sources.add(source_id)
        scrapling_names.add(name)
        scrapling_urls.add(url)
    for index, feed in enumerate(feeds):
        if not isinstance(feed, dict) or is_scrapling_feed_config(feed):
            continue
        if isinstance(feed.get("name"), str) and feed["name"] in scrapling_names:
            raise ValueError(f"feeds[{index}]: duplicate feed name")
        if isinstance(feed.get("url"), str) and feed["url"] in scrapling_urls:
            raise ValueError(f"feeds[{index}]: duplicate feed endpoint")
