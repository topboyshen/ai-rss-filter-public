#!/usr/bin/env python3
"""Bounded Scrapling probe for static HTML listing pages.

The CLI keeps the Phase 1A stateless interface. Parsing and RSS generation
are shared with the incremental adapter in utils.scrapling_feed_core.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Preserve the canonical URL helper exported by the original probe.
from core.article_identity import canonical_article_url as canonical_article_url  # noqa: E402
from scrapling.parser import Selector  # noqa: E402
from utils import scrapling_feed_core as _core  # noqa: E402
from utils.helpers import fetch_feed  # noqa: E402

LOGGER = logging.getLogger(__name__)
LISTING_TIMEOUT_SECONDS = _core.LISTING_TIMEOUT_SECONDS
LISTING_MAX_ATTEMPTS = _core.LISTING_MAX_ATTEMPTS
MAX_HTML_BYTES = _core.MAX_HTML_BYTES
MAX_ITEMS = _core.MAX_ITEMS
DEFAULT_CONFIG = (
    Path(__file__).resolve().parents[1]
    / "tests"
    / "fixtures"
    / "scrapling"
    / "sources.example.yaml"
)

ProbeError = _core.ProbeError
SourceConfig = _core.SourceConfig
ListingItem = _core.ListingItem
ParseResult = _core.ParseResult
FullParseResult = _core.FullParseResult
source_from_mapping = _core.source_from_mapping
load_sources = _core.load_sources
select_source = _core.select_source
build_rss = _core.build_rss


def parse_listing(html: bytes | str, source: SourceConfig) -> ParseResult:
    return _core.parse_listing(html, source, selector_cls=Selector)


def parse_listing_full(html: bytes | str, source: SourceConfig) -> FullParseResult:
    return _core.parse_listing_full(html, source, selector_cls=Selector)


def fetch_listing(url: str) -> bytes:
    return _core.fetch_listing(url, fetch_func=fetch_feed)


def load_listing_html(source: SourceConfig, *, live: bool = False) -> bytes:
    if live:
        return fetch_listing(source.listing_url)
    try:
        payload = source.sample_path.read_bytes()
    except OSError:
        raise ProbeError("local sample could not be read") from None
    if len(payload) > MAX_HTML_BYTES:
        raise ProbeError("local sample exceeds size limit")
    return payload


def report_for(source: SourceConfig, result: ParseResult) -> dict[str, object]:
    return {
        "source": source.name,
        "matched": result.matched,
        "valid": result.valid,
        "duplicate": result.duplicate,
        "unrecognized": result.unrecognized,
        "over_limit": result.over_limit,
        "missing_time": result.missing_time,
    }


def run_probe(
    source: SourceConfig, *, live: bool = False
) -> tuple[ParseResult, bytes]:
    html = load_listing_html(source, live=live)
    result = parse_listing(html, source)
    rss = build_rss(source, result)
    LOGGER.info(
        "scrapling probe source=%s matched=%d valid=%d duplicate=%d "
        "unrecognized=%d over_limit=%d missing_time=%d",
        source.name,
        result.matched,
        result.valid,
        result.duplicate,
        result.unrecognized,
        result.over_limit,
        result.missing_time,
    )
    return result, rss


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe one static HTML listing page with Scrapling and emit RSS 2.0."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="Independent source configuration file (YAML or JSON).",
    )
    parser.add_argument(
        "--source",
        help="Source name declared in the config; defaults to the first source.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Fetch the declared public listing URL with fetch_feed instead of the local sample.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write generated RSS 2.0 XML to this path.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _argument_parser().parse_args(argv)
    try:
        sources = load_sources(args.config)
        source = select_source(sources, args.source)
        result, rss = run_probe(source, live=args.live)
        if args.output is not None:
            try:
                args.output.write_bytes(rss)
            except OSError:
                raise ProbeError("could not write RSS output") from None
        print(json.dumps(report_for(source, result), ensure_ascii=False, sort_keys=True))
        return 0
    except ProbeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: probe failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    raise SystemExit(main())
