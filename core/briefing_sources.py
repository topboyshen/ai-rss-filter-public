"""Publisher identity shared by digest deduplication and presentation."""

import re
from typing import Any, Dict
from urllib.parse import urlsplit


_SOURCE_PROVIDERS = (
    ("gelonghui", "格隆汇", ("gelonghui.com",), ("/gelonghui/",)),
    ("wallstreetcn", "华尔街见闻", ("wallstreetcn.com",), ("/wallstreetcn/",)),
    ("cls", "财联社", ("cls.cn",), ("/cls/",)),
    ("eastmoney", "东方财富", ("eastmoney.com",), ("/eastmoney/",)),
    ("10jqka", "同花顺", ("10jqka.com.cn", "10jqka.com"), ("/10jqka/",)),
    ("jin10", "金十数据", ("jin10.com",), ("/jin10/",)),
    ("caixin", "财新", ("caixin.com",), ("/caixin/",)),
)
_INTERNAL_RSS_HOSTS = {"rsshub", "127.0.0.1", "localhost", "::1"}


def article_source_key(article: Dict[str, Any]) -> str:
    """Return a stable publisher key across RSSHub host aliases."""
    feed_url = str(article.get("feed_url") or "").strip()
    link = str(article.get("link") or "").strip()
    parsed_candidates = []
    for candidate in (link, feed_url):
        try:
            parsed_candidates.append((candidate, urlsplit(candidate)))
        except (TypeError, ValueError):
            continue
    for _candidate, parsed in parsed_candidates:
        hostname = (parsed.hostname or "").lower().removeprefix("www.")
        for key, _label, domains, _routes in _SOURCE_PROVIDERS:
            if any(hostname == domain or hostname.endswith(f".{domain}") for domain in domains):
                return key

    try:
        parsed_feed = urlsplit(feed_url)
        feed_host = (parsed_feed.hostname or "").lower()
        feed_path = f"/{(parsed_feed.path or '').strip('/').lower()}/"
        is_rss_aggregator = feed_host in _INTERNAL_RSS_HOSTS or "rsshub" in feed_host
        if is_rss_aggregator:
            for key, _label, _domains, routes in _SOURCE_PROVIDERS:
                if any(route in feed_path for route in routes):
                    return key
    except (TypeError, ValueError):
        pass

    for _candidate, parsed in parsed_candidates:
        hostname = (parsed.hostname or "").lower().removeprefix("www.")
        if hostname and hostname not in _INTERNAL_RSS_HOSTS:
            return hostname

    # The same internal RSS route may be addressed as rsshub:1200 or through
    # loopback. Normalize by route so those aliases cannot fake source diversity.
    try:
        parsed_feed = urlsplit(feed_url)
        route = re.sub(r"/+", "/", parsed_feed.path or "").rstrip("/").lower()
        if route:
            return f"rss-route:{route}"
    except (TypeError, ValueError):
        pass
    return f"{feed_url} {link}".lower().strip()


def _briefing_source_label(article: Dict[str, Any]) -> str:
    source_key = article_source_key(article)
    for key, label, _domains, _routes in _SOURCE_PROVIDERS:
        if source_key == key:
            return label
    try:
        return urlsplit(str(article.get("link") or "")).hostname or ""
    except (TypeError, ValueError):
        return ""
