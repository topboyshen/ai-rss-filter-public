"""Shared pure parsing, config and RSS core for Scrapling feed support.

This module is intentionally free of top-level Scrapling imports so production
worker imports stay unchanged when the optional scrapling package is absent.
Phase 1A's probe script and the Phase 1B adapter both use this single parser.
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from email.utils import format_datetime
import re
from urllib.parse import unquote_plus, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from core.article_identity import canonical_article_url

LISTING_TIMEOUT_SECONDS = 6
LISTING_MAX_ATTEMPTS = 1
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 8
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_OFFSET_TZ = re.compile(r"([+-])(\d{2}):?(\d{2})\Z")
_TIME_DIRECTIVE = re.compile(r"%(?:[-_0^#]*\d*)?([A-Za-z%])")
_TEXT_WITH_BREAK_XPATH = (
    ".//text()[not(ancestor::script) and not(ancestor::style)] "
    "| .//br[not(ancestor::script) and not(ancestor::style)]"
)


class ProbeError(Exception):
    """Safe, fixed failure that never contains page or URL content."""


@dataclass(frozen=True)
class SourceConfig:
    name: str
    listing_url: str
    allowed_host: str
    sample_path: object
    encoding: str
    tz: tzinfo
    item_selector: str
    title_selector: str
    link_selector: str
    time_selector: str = ""
    time_attribute: str = ""
    time_format: str = ""
    channel_title: str = ""
    channel_description: str = ""
    enabled: bool = False
    listing_date_selector: str = ""
    listing_date_format: str = ""


@dataclass(frozen=True)
class ListingItem:
    title: str
    link: str
    published: datetime | None
    source_date: date | None = None
    date_status: str = ""


@dataclass(frozen=True)
class ParseResult:
    matched: int
    items: tuple[ListingItem, ...]
    duplicate: int
    unrecognized: int
    over_limit: int
    missing_time: int

    @property
    def valid(self) -> int:
        return len(self.items)


@dataclass(frozen=True)
class FullParseResult:
    matched: int
    items: tuple[ListingItem, ...]
    duplicate: int
    unrecognized: int


def _invalid_config():
    return ProbeError("invalid source configuration")


def _parse_timezone(value: object) -> tzinfo:
    if not isinstance(value, str) or not value.strip():
        raise _invalid_config()
    name = value.strip()
    if name.upper() in {"UTC", "Z", "GMT"}:
        return timezone.utc
    match = _OFFSET_TZ.fullmatch(name)
    if match:
        hours, minutes = int(match.group(2)), int(match.group(3))
        if hours > 23 or minutes > 59:
            raise _invalid_config()
        delta = timedelta(hours=hours, minutes=minutes)
        if match.group(1) == "-":
            delta = -delta
        return timezone(delta)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise _invalid_config() from None


def _host_netloc(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _listing_url_parts(value: object) -> tuple[str, str]:
    if not isinstance(value, str) or not value or "\\" in value:
        raise _invalid_config()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _invalid_config()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _invalid_config() from None
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or not host
        or ":" in host
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise _invalid_config()
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise _invalid_config()
    netloc = _host_netloc(host)
    return urlunsplit(("https", netloc, path, parsed.query, "")), host


def _sample_path(base_dir, value: object):
    from pathlib import Path

    if not isinstance(value, str) or not value or "\\" in value:
        raise _invalid_config()
    relative = Path(value)
    if relative.is_absolute() or any(
        part in {"", ".", ".."} for part in relative.parts
    ):
        raise _invalid_config()
    return base_dir / relative


def _required_text(entry: dict, key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _invalid_config()
    return value.strip()


def _optional_text(entry: dict, key: str) -> str:
    value = entry.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _invalid_config()
    return value.strip()


def source_from_mapping(entry: object, base_dir) -> SourceConfig:
    """Validate one source mapping and return its immutable configuration."""
    if not isinstance(entry, dict):
        raise _invalid_config()
    name = _required_text(entry, "name")
    listing_url, host = _listing_url_parts(entry.get("listing_url"))
    sample_path = _sample_path(base_dir, entry.get("sample_html"))
    encoding_value = entry.get("encoding", "utf-8")
    if not isinstance(encoding_value, str) or not encoding_value.strip():
        raise _invalid_config()
    try:
        encoding = codecs.lookup(encoding_value.strip()).name
    except LookupError:
        raise _invalid_config() from None
    tz = _parse_timezone(entry.get("timezone"))
    item_selector = _required_text(entry, "item_selector")
    title_selector = _required_text(entry, "title_selector")
    link_selector = _required_text(entry, "link_selector")
    time_selector = _optional_text(entry, "time_selector")
    time_attribute = _optional_text(entry, "time_attribute")
    time_format = _optional_text(entry, "time_format")
    if (time_attribute or time_format) and not time_selector:
        raise _invalid_config()
    if "enabled" in entry and type(entry["enabled"]) is not bool:
        raise _invalid_config()
    enabled = entry.get("enabled", False)
    listing_date_selector = _optional_text(entry, "listing_date_selector")
    listing_date_format = _optional_text(entry, "listing_date_format")
    if bool(listing_date_selector) != bool(listing_date_format):
        raise _invalid_config()
    return SourceConfig(
        name=name,
        listing_url=listing_url,
        allowed_host=host,
        sample_path=sample_path,
        encoding=encoding,
        tz=tz,
        item_selector=item_selector,
        title_selector=title_selector,
        link_selector=link_selector,
        time_selector=time_selector,
        time_attribute=time_attribute,
        time_format=time_format,
        channel_title=_optional_text(entry, "channel_title"),
        channel_description=_optional_text(entry, "channel_description"),
        enabled=enabled,
        listing_date_selector=listing_date_selector,
        listing_date_format=listing_date_format,
    )


def load_sources(config_path) -> list[SourceConfig]:
    """Read an independent YAML/JSON source configuration."""
    from pathlib import Path

    path = Path(config_path)
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise ProbeError("configuration could not be read") from None
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload.get("version") != 1
    ):
        raise _invalid_config()
    entries = payload.get("sources")
    if not isinstance(entries, list) or not entries:
        raise _invalid_config()
    base_dir = path.resolve().parent
    sources = [source_from_mapping(entry, base_dir) for entry in entries]
    names = [source.name for source in sources]
    if len(set(names)) != len(names):
        raise _invalid_config()
    return sources


def select_source(sources: list[SourceConfig], name: str | None = None) -> SourceConfig:
    if not sources:
        raise ProbeError("source not found")
    if name is None:
        return sources[0]
    for source in sources:
        if source.name == name:
            return source
    raise ProbeError("source not found")


def _css(element, selector: str):
    try:
        return element.css(selector, adaptive=False)
    except Exception:
        raise ProbeError("invalid CSS selector") from None


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def _query_has_sensitive_parameter(query: str) -> bool:
    markers = (
        "token", "secret", "signature", "credential", "password", "passwd",
        "api_key", "apikey", "access_key", "private_key", "session",
        "cookie", "jwt", "auth",
    )
    for part in query.split("&"):
        if not part:
            continue
        key = unquote_plus(part.split("=", 1)[0]).strip().lower().replace("-", "_")
        if not key:
            continue
        if key in {"key", "sig", "sign"}:
            return True
        if any(marker in key for marker in markers):
            return True
        if any(segment in {"key", "sig", "sign"} for segment in key.split("_")):
            return True
    return False


def _stable_article_url(
    raw: object, listing_url: str, allowed_host: str, *,
    reject_sensitive: bool = False,
) -> str:
    if not isinstance(raw, str):
        raise ValueError("article link invalid")
    value = raw.strip()
    if (
        not value
        or value.startswith("#")
        or "\\" in value
        or "\ufffd" in value
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise ValueError("article link invalid")
    try:
        raw_parts = urlsplit(value)
        raw_port = raw_parts.port
    except ValueError:
        raise ValueError("article link invalid") from None
    if raw_parts.scheme:
        if (
            raw_parts.scheme != "https"
            or not raw_parts.hostname
            or raw_port not in {None, 443}
            or raw_parts.username is not None
            or raw_parts.password is not None
        ):
            raise ValueError("article link invalid")
    elif value.startswith("//") and not raw_parts.hostname:
        raise ValueError("article link invalid")
    try:
        parsed = urlsplit(urljoin(listing_url, value))
        port = parsed.port
    except ValueError:
        raise ValueError("article link invalid") from None
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or not host
        or host != allowed_host
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("article link invalid")
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise ValueError("article link invalid")
    if reject_sensitive and _query_has_sensitive_parameter(parsed.query):
        raise ValueError("article link sensitive")
    netloc = _host_netloc(allowed_host)
    validated = urlunsplit(("https", netloc, path, parsed.query, ""))
    if canonical_article_url(validated) == canonical_article_url(listing_url):
        raise ValueError("article link invalid")
    return canonical_article_url(validated)


def _element_text(element) -> str:
    if getattr(element, "tag", "") == "#text":
        return _clean_text(element.get())
    pieces = []
    for node in element.xpath(_TEXT_WITH_BREAK_XPATH):
        if node.tag == "br":
            pieces.append(" ")
        else:
            pieces.append(str(node.get()))
    return _clean_text("".join(pieces))


def _extract_title(row, source: SourceConfig) -> str:
    candidates = _css(row, source.title_selector)
    if not candidates:
        raise ValueError("article title missing")
    title = _element_text(candidates[0])
    if not title or "\ufffd" in title:
        raise ValueError("article title missing")
    return title


def _extract_link(
    row, source: SourceConfig, *, reject_sensitive: bool = False
) -> str:
    candidates = _css(row, source.link_selector)
    if not candidates:
        raise ValueError("article link missing")
    href = candidates[0].attrib.get("href")
    if href is None:
        raise ValueError("article link missing")
    return _stable_article_url(
        str(href), source.listing_url, source.allowed_host,
        reject_sensitive=reject_sensitive,
    )


def _extract_source_date(row, source: SourceConfig) -> tuple[date | None, str]:
    if not source.listing_date_selector:
        return None, "missing"
    candidates = _css(row, source.listing_date_selector)
    if not candidates:
        return None, "missing"
    text = _element_text(candidates[0])
    if not text:
        return None, "missing"
    try:
        return datetime.strptime(text, source.listing_date_format).date(), "ok"
    except (ValueError, TypeError):
        return None, "invalid"


def _format_has_complete_date(time_format: str) -> bool:
    tokens = [match.group(1) for match in _TIME_DIRECTIVE.finditer(time_format)]
    has_year = any(token in {"Y", "y", "G", "g"} for token in tokens)
    has_month = any(token in {"m", "b", "B"} for token in tokens)
    has_day = "d" in tokens
    has_day_of_year = "j" in tokens
    has_iso_week = "V" in tokens and ("u" in tokens or "w" in tokens)
    has_locale_date = any(token in {"c", "x"} for token in tokens)
    return has_locale_date or (
        has_year
        and ((has_month and has_day) or has_day_of_year or has_iso_week)
    )


def _format_has_time_of_day(time_format: str) -> bool:
    tokens = [match.group(1) for match in _TIME_DIRECTIVE.finditer(time_format)]
    has_hour = any(token in {"H", "I"} for token in tokens)
    has_minute = "M" in tokens
    return has_hour and has_minute


def _has_iso_time_of_day(raw: str) -> bool:
    return re.search(r"[T ]\d{2}:\d{2}", raw) is not None


def _parse_article_datetime(
    raw: str, tz: tzinfo, time_format: str, *,
    require_time_of_day: bool = False,
) -> datetime | None:
    try:
        if time_format:
            if not _format_has_complete_date(time_format):
                return None
            if require_time_of_day and not _format_has_time_of_day(time_format):
                return None
            value = datetime.strptime(raw, time_format)
        else:
            if require_time_of_day and not _has_iso_time_of_day(raw):
                return None
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    return value


def _extract_time(
    row, source: SourceConfig, *, require_time_of_day: bool = False
) -> datetime | None:
    if not source.time_selector:
        return None
    candidates = _css(row, source.time_selector)
    if not candidates:
        return None
    element = candidates[0]
    if source.time_attribute:
        text = _clean_text(element.attrib.get(source.time_attribute))
    else:
        text = _element_text(element)
    if not text:
        return None
    return _parse_article_datetime(
        text, source.tz, source.time_format,
        require_time_of_day=require_time_of_day,
    )


def _validate_listing_input(html: bytes | str, source: SourceConfig) -> bytes | str:
    if isinstance(html, (bytes, bytearray)):
        payload = bytes(html)
        if len(payload) > MAX_HTML_BYTES:
            raise ProbeError("listing response exceeds size limit")
        try:
            payload.decode(source.encoding, errors="strict")
        except (UnicodeDecodeError, LookupError):
            raise ProbeError("listing encoding invalid") from None
        return payload
    if isinstance(html, str):
        try:
            size = len(html.encode(source.encoding, errors="strict"))
        except (UnicodeEncodeError, LookupError):
            raise ProbeError("listing encoding invalid") from None
        if size > MAX_HTML_BYTES:
            raise ProbeError("listing response exceeds size limit")
        return html
    raise ProbeError("listing HTML could not be parsed")


def _selector_class():
    from scrapling.parser import Selector

    return Selector


def parse_listing_full(
    html: bytes | str, source: SourceConfig, *, selector_cls=None,
    reject_sensitive_links: bool = False, require_time_of_day: bool = False,
) -> FullParseResult:
    """Parse every unique valid row; no output cap is applied here."""
    checked_html = _validate_listing_input(html, source)
    selector_cls = _selector_class() if selector_cls is None else selector_cls
    try:
        document = selector_cls(
            content=checked_html,
            url=source.listing_url,
            encoding=source.encoding,
            adaptive=False,
            huge_tree=False,
        )
    except Exception:
        raise ProbeError("listing HTML could not be parsed") from None
    rows = _css(document, source.item_selector)
    items: list[ListingItem] = []
    seen: set[str] = set()
    duplicate = unrecognized = 0
    for row in rows:
        try:
            title = _extract_title(row, source)
            link = _extract_link(
                row, source, reject_sensitive=reject_sensitive_links
            )
        except ValueError:
            unrecognized += 1
            continue
        if link in seen:
            duplicate += 1
            continue
        seen.add(link)
        source_date, date_status = _extract_source_date(row, source)
        published = _extract_time(
            row, source, require_time_of_day=require_time_of_day
        )
        items.append(
            ListingItem(
                title=title,
                link=link,
                published=published,
                source_date=source_date,
                date_status=date_status,
            )
        )
    return FullParseResult(
        matched=len(rows),
        items=tuple(items),
        duplicate=duplicate,
        unrecognized=unrecognized,
    )


def parse_listing(
    html: bytes | str, source: SourceConfig, *, selector_cls=None,
    reject_sensitive_links: bool = False, require_time_of_day: bool = False,
) -> ParseResult:
    """Parse one listing page into the bounded Phase 1A result shape."""
    full = parse_listing_full(
        html, source, selector_cls=selector_cls,
        reject_sensitive_links=reject_sensitive_links,
        require_time_of_day=require_time_of_day,
    )
    items = full.items[:MAX_ITEMS]
    over_limit = max(0, len(full.items) - MAX_ITEMS)
    missing_time = sum(1 for item in items if item.published is None)
    return ParseResult(
        matched=full.matched,
        items=items,
        duplicate=full.duplicate,
        unrecognized=full.unrecognized,
        over_limit=over_limit,
        missing_time=missing_time,
    )


def _xml_safe(value: object) -> str:
    return _XML_INVALID.sub("", "" if value is None else str(value))


def _add_text(parent: ET.Element, tag: str, value: object, **attrs) -> ET.Element:
    child = ET.SubElement(parent, tag, **attrs)
    child.text = _xml_safe(value)
    return child


def build_rss(source: SourceConfig, result: ParseResult) -> bytes:
    """Build UTF-8 RSS 2.0 from a non-empty parse result."""
    if not result.items:
        raise ProbeError("no valid articles")
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    _add_text(channel, "title", source.channel_title or source.name)
    _add_text(channel, "link", source.listing_url)
    _add_text(channel, "description", source.channel_description or source.name)
    _add_text(channel, "ai_filter_source_unrecognized", str(result.unrecognized))
    for entry in result.items:
        item = ET.SubElement(channel, "item")
        _add_text(item, "title", entry.title)
        _add_text(item, "link", entry.link)
        _add_text(item, "description", entry.title)
        _add_text(item, "guid", entry.link, isPermaLink="true")
        if entry.published is not None:
            _add_text(item, "pubDate", format_datetime(entry.published))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def fetch_listing_raw(url: str, fetch_func) -> bytes:
    """One bounded fetch using the shared pinned fetcher."""
    cfg = {"feeds": [{"url": url}]}
    payload = fetch_func(
        url,
        LISTING_TIMEOUT_SECONDS,
        max_attempts=LISTING_MAX_ATTEMPTS,
        cfg=cfg,
    )
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("listing fetch failed")
    if len(payload) > MAX_HTML_BYTES:
        raise ValueError("listing response exceeds size limit")
    return bytes(payload)


def fetch_listing(url: str, *, fetch_func) -> bytes:
    """Fetch one configured HTTPS listing page, mapping failures safely."""
    from urllib.error import HTTPError, URLError

    try:
        return fetch_listing_raw(url, fetch_func)
    except PermissionError:
        raise ProbeError("listing fetch rejected") from None
    except TimeoutError:
        raise ProbeError("listing fetch timed out") from None
    except HTTPError as exc:
        code = exc.code if type(exc.code) is int and 100 <= exc.code <= 599 else 0
        message = f"listing fetch failed with HTTP {code}" if code else "listing fetch failed"
        raise ProbeError(message) from None
    except URLError:
        raise ProbeError("listing fetch failed") from None
    except TypeError:
        raise ProbeError("listing fetch failed") from None
    except ValueError:
        raise ProbeError("listing response exceeds size limit") from None
    except Exception:
        raise ProbeError("listing fetch failed") from None
