"""Phase 1A Scrapling static listing probe tests (synthetic fixtures only)."""
from __future__ import annotations

import ast
from dataclasses import replace
import io
import json
import logging
import os
from pathlib import Path
import socket
import xml.etree.ElementTree as ET

import feedparser
import pytest

from scripts import probe_scrapling_feed as probe
from services.publisher_feeds import publisher_source_coverage

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "scrapling"
CONFIG = FIXTURES / "sources.example.yaml"

EDGE_LINKS = [
    "https://news.example.com/articles/1.html?article=1",
    "https://news.example.com/articles/2.html",
    "https://news.example.com/articles/3.html?article=3&token=SECRET_TOKEN_VALUE",
    "https://news.example.com/articles/10.html?article=10",
]
EDGE_TITLE = '公司发布 新产品 & <测试> "引号" \'单引号\''


def _sources():
    return {source.name: source for source in probe.load_sources(CONFIG)}


def _source(**overrides):
    mapping = {
        "name": "unit",
        "listing_url": "https://news.example.com/news/index.html",
        "sample_html": "listing_edge_cases.html",
        "encoding": "utf-8",
        "timezone": "Asia/Shanghai",
        "item_selector": "ul.story-list > li.story",
        "title_selector": "h3.story-title",
        "link_selector": "a.story-link",
        "time_selector": "time",
        "time_attribute": "datetime",
        "time_format": "%Y-%m-%d %H:%M:%S",
        "channel_title": "测试列表",
        "channel_description": "合成样本",
    }
    mapping.update(overrides)
    return probe.source_from_mapping(mapping, FIXTURES)


def _write_temp_config(tmp_path, html_bytes, **overrides):
    (tmp_path / "sample.html").write_bytes(html_bytes)
    mapping = {
        "name": "cli-test",
        "listing_url": "https://news.example.com/sample/index.html",
        "sample_html": "sample.html",
        "encoding": "utf-8",
        "timezone": "UTC",
        "item_selector": "li",
        "title_selector": "h3",
        "link_selector": "a",
        "time_selector": "",
        "channel_title": "CLI",
        "channel_description": "CLI",
    }
    mapping.update(overrides)
    config_path = tmp_path / "sources.yaml"
    config_path.write_text(
        json.dumps({"version": 1, "sources": [mapping]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return config_path


def test_example_config_declares_local_samples_and_public_endpoints():
    sources = probe.load_sources(CONFIG)
    assert [source.name for source in sources] == [
        "example-edge-cases",
        "example-gb18030",
        "example-over-limit",
        "example-empty",
    ]
    for source in sources:
        assert source.listing_url.startswith("https://")
        assert source.sample_path.is_file()


def test_probe_uses_real_scrapling_selector_with_adaptive_and_huge_tree_off(
    monkeypatch,
):
    from scrapling.parser import Selector as real_selector

    seen = {}

    def recording_selector(*args, **kwargs):
        seen.update(kwargs)
        return real_selector(*args, **kwargs)

    monkeypatch.setattr(probe, "Selector", recording_selector)
    source = _sources()["example-edge-cases"]
    result = probe.parse_listing(source.sample_path.read_bytes(), source)
    assert seen["adaptive"] is False
    assert seen["huge_tree"] is False
    assert seen["encoding"] == "utf-8"
    assert result.matched == 12


def test_edge_sample_parses_and_builds_verified_rss():
    source = _sources()["example-edge-cases"]
    result = probe.parse_listing(source.sample_path.read_bytes(), source)

    assert result.matched == 12
    assert result.valid == 4
    assert result.duplicate == 1
    assert result.unrecognized == 7
    assert result.over_limit == 0
    assert result.missing_time == 1
    assert [item.link for item in result.items] == EDGE_LINKS
    assert result.items[0].title == EDGE_TITLE
    assert result.items[0].published.isoformat() == "2026-12-22T09:30:00+08:00"
    assert result.items[1].title == "第二条新闻"
    assert result.items[1].published is None
    assert result.items[2].published.isoformat() == "2026-12-21T18:05:00+08:00"
    assert result.items[3].published.isoformat() == "2026-12-20T07:00:00+08:00"

    rss = probe.build_rss(source, result)
    assert rss.startswith(b"<?xml version='1.0' encoding='utf-8'?>")
    assert b"<rss version=\"2.0\">" in rss
    assert b"&lt;\xe6\xb5\x8b\xe8\xaf\x95&gt;" in rss
    assert "<测试>".encode() not in rss

    root = ET.fromstring(rss)
    channel = root.find("channel")
    assert channel.findtext("ai_filter_source_unrecognized") == "7"
    items = channel.findall("item")
    assert len(items) == 4
    assert [item.findtext("guid") for item in items] == EDGE_LINKS
    assert all(item.find("guid").attrib["isPermaLink"] == "true" for item in items)
    assert items[1].find("pubDate") is None
    assert items[0].findtext("title") == EDGE_TITLE

    parsed = feedparser.parse(rss)
    assert parsed.feed.title == "示例新闻列表"
    assert publisher_source_coverage(parsed) == {
        "source_unrecognized": 7,
        "source_excluded_ads": 0,
        "source_excluded_deleted": 0,
    }
    assert len(parsed.entries) == 4
    assert [entry.link for entry in parsed.entries] == EDGE_LINKS
    assert [entry.id for entry in parsed.entries] == EDGE_LINKS
    assert parsed.entries[0].title == EDGE_TITLE
    assert parsed.entries[0].published == "Tue, 22 Dec 2026 09:30:00 +0800"
    # feedparser normalizes parsed tuples to UTC; 09:30 +08:00 is 01:30 UTC.
    assert parsed.entries[0].published_parsed[:6] == (2026, 12, 22, 1, 30, 0)
    assert not parsed.entries[1].get("published")


def test_gb18030_sample_decodes_with_explicit_encoding_and_timezone():
    source = _sources()["example-gb18030"]
    payload = source.sample_path.read_bytes()
    with pytest.raises(UnicodeDecodeError):
        payload.decode("utf-8")

    result = probe.parse_listing(payload, source)
    assert result.matched == 2
    assert result.valid == 2
    assert [item.title for item in result.items] == [
        "央行发布最新报告",
        "市场快讯",
    ]
    assert [item.link for item in result.items] == [
        "https://news.example.com/gb-articles/1.html?page=2",
        "https://news.example.com/gb-articles/2.html",
    ]
    assert result.items[0].published.isoformat() == "2026-12-22T08:15:00+08:00"
    assert result.items[1].published.isoformat() == "2026-12-21T16:45:00+08:00"

    parsed = feedparser.parse(probe.build_rss(source, result))
    assert parsed.entries[0].title == "央行发布最新报告"
    assert parsed.entries[0].published.endswith("+0800")
    assert parsed.entries[1].link == "https://news.example.com/gb-articles/2.html"


def test_over_limit_keeps_first_eight_unique_items():
    source = _sources()["example-over-limit"]
    result = probe.parse_listing(source.sample_path.read_bytes(), source)
    assert (
        result.matched,
        result.valid,
        result.duplicate,
        result.unrecognized,
        result.over_limit,
        result.missing_time,
    ) == (10, 8, 0, 0, 2, 0)
    assert [item.link.rsplit("/", 1)[-1] for item in result.items] == [
        f"{number}.html" for number in range(101, 109)
    ]
    rss = probe.build_rss(source, result)
    root = ET.fromstring(rss)
    assert root.findtext("channel/ai_filter_source_unrecognized") == "0"
    parsed = feedparser.parse(rss)
    assert len(parsed.entries) == 8
    assert publisher_source_coverage(parsed) == {
        "source_unrecognized": 0,
        "source_excluded_ads": 0,
        "source_excluded_deleted": 0,
    }
    assert parsed.entries[0].published.endswith("+0000")


def test_duplicate_after_limit_is_duplicate_not_over_limit():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
        timezone="UTC",
    )
    rows = "".join(
        f'<li><a href="/a/{number}.html">{number}</a></li>' for number in range(10)
    )
    rows += '<li><a href="/a/0.html">dup-first</a></li>'
    rows += '<li><a href="/a/9.html">dup-beyond</a></li>'
    result = probe.parse_listing(f"<ul>{rows}</ul>", source)
    assert result.matched == 12
    assert result.valid == 8
    assert result.over_limit == 2
    assert result.duplicate == 2
    assert result.unrecognized == 0
    assert result.missing_time == 8


def test_empty_page_and_all_invalid_rows_raise_no_valid_articles():
    empty_source = _sources()["example-empty"]
    empty = probe.parse_listing(empty_source.sample_path.read_bytes(), empty_source)
    assert empty.matched == 0 and empty.valid == 0
    with pytest.raises(probe.ProbeError, match="no valid articles"):
        probe.build_rss(empty_source, empty)
    bad_source = _source(item_selector="li", title_selector="h3", link_selector="a")
    bad = probe.parse_listing(
        '<ul><li><h3>x</h3><a href="https://evil.test/x">x</a></li></ul>',
        bad_source,
    )
    assert bad.matched == 1 and bad.valid == 0 and bad.unrecognized == 1
    with pytest.raises(probe.ProbeError, match="no valid articles"):
        probe.build_rss(bad_source, bad)


@pytest.mark.parametrize(
    "overrides",
    [
        {"item_selector": "ul >"},
        {"title_selector": "["},
        {"link_selector": "a[href="},
    ],
)
def test_invalid_css_selector_fails_without_echoing_html(overrides):
    source = _source(**overrides)
    with pytest.raises(probe.ProbeError, match="invalid CSS selector") as exc:
        probe.parse_listing(
            b'<ul class="story-list"><li class="story"><h3 class="story-title">T</h3>'
            b'<a class="story-link" href="/a/1.html">x</a>RAW_HTML_MARKER</li></ul>',
            source,
        )
    assert "RAW_HTML_MARKER" not in str(exc.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"listing_url": "http://news.example.com/news/index.html"},
        {"listing_url": "https://user:CONFIG_SECRET@news.example.com/news/index.html"},
        {"listing_url": "https://news.example.com:8443/news/index.html"},
        {"listing_url": "https://news.example.com/news/index.html#frag"},
        {"sample_html": "/etc/passwd"},
        {"sample_html": "../outside.html"},
        {"encoding": "no-such-codec"},
        {"timezone": "Not/AZone"},
        {"timezone": ""},
        {"item_selector": ""},
        {"link_selector": "   "},
        {"time_selector": "", "time_attribute": "datetime"},
        {"name": 123},
    ],
)
def test_invalid_source_config_is_rejected_without_echoing_values(overrides):
    with pytest.raises(
        probe.ProbeError, match="invalid source configuration"
    ) as exc:
        _source(**overrides)
    assert "CONFIG_SECRET" not in str(exc.value)
    assert "no-such-codec" not in str(exc.value)


@pytest.mark.parametrize(
    "content",
    [
        "not: [valid",
        "version: 1\nsources: []\n",
        "version: 2\nsources: []\n",
        (
            "version: 1\nsources:\n"
            "- name: dup\n  listing_url: https://news.example.com/a\n"
            "  sample_html: a.html\n  timezone: UTC\n  item_selector: li\n"
            "  title_selector: h3\n  link_selector: a\n"
            "- name: dup\n  listing_url: https://news.example.com/b\n"
            "  sample_html: b.html\n  timezone: UTC\n  item_selector: li\n"
            "  title_selector: h3\n  link_selector: a\n"
        ),
    ],
)
def test_invalid_config_files_raise_safe_error(tmp_path, content):
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(probe.ProbeError) as exc:
        probe.load_sources(path)
    assert str(path) not in str(exc.value)


def test_select_source_uses_first_or_named_entry():
    sources = probe.load_sources(CONFIG)
    assert probe.select_source(sources, None).name == "example-edge-cases"
    assert probe.select_source(sources, "example-gb18030").name == "example-gb18030"
    with pytest.raises(probe.ProbeError, match="source not found"):
        probe.select_source(sources, "missing")


@pytest.mark.parametrize(
    ("timezone_name", "time_format", "time_text", "expected_iso"),
    [
        ("Asia/Shanghai", "%Y-%m-%d %H:%M", "2026-12-22 09:30", "2026-12-22T09:30:00+08:00"),
        ("-05:00", "%Y-%m-%d %H:%M", "2026-12-22 09:30", "2026-12-22T09:30:00-05:00"),
        ("UTC", "", "2026-12-22T09:30:00Z", "2026-12-22T09:30:00+00:00"),
        ("+08:00", "", "2026-12-22T09:30:00-05:00", "2026-12-22T09:30:00-05:00"),
    ],
)
def test_explicit_timezone_and_iso_time_parsing(
    timezone_name, time_format, time_text, expected_iso
):
    source = _source(
        item_selector="li",
        title_selector="h3",
        link_selector="a",
        time_selector="time",
        time_attribute="",
        time_format=time_format,
        timezone=timezone_name,
    )
    html = (
        "<ul><li><h3>标题</h3><a href=\"/a/1.html\">x</a>"
        f"<time>{time_text}</time></li></ul>"
    )
    result = probe.parse_listing(html, source)
    assert result.valid == 1
    assert result.items[0].published.isoformat() == expected_iso


def test_unparseable_time_is_omitted_not_invented():
    source = _source(
        item_selector="li",
        title_selector="h3",
        link_selector="a",
        time_selector="time",
        time_attribute="",
        time_format="%Y-%m-%d",
    )
    html = (
        "<ul><li><h3>标题</h3><a href=\"/a/1.html\">x</a>"
        "<time>not-a-date</time></li></ul>"
    )
    result = probe.parse_listing(html, source)
    assert result.valid == 1 and result.missing_time == 1
    assert result.items[0].published is None
    parsed = feedparser.parse(probe.build_rss(source, result))
    assert not parsed.entries[0].get("published")


def test_tracking_variants_share_identity_and_do_not_consume_limit():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    variants = "".join(
        f'<li><a href="/post?id=1&amp;utm_source={number}">Article one</a></li>'
        for number in range(8)
    )
    page = f'<ul>{variants}<li><a href="/post?id=2">Article two</a></li></ul>'
    result = probe.parse_listing(page.encode(), source)
    assert (result.valid, result.duplicate, result.over_limit) == (2, 7, 0)
    entries = feedparser.parse(probe.build_rss(source, result)).entries
    expected = [
        "https://news.example.com/post?id=1",
        "https://news.example.com/post?id=2",
    ]
    assert [entry.link for entry in entries] == expected
    assert [entry.id for entry in entries] == expected


def test_identity_preserves_path_case_and_non_tracking_query():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    page = (
        '<ul><li><a href="/Story/AbC?ID=9&amp;utm_medium=x&amp;from=feed">One</a></li>'
        '<li><a href="/story/abc?ID=9">Two</a></li></ul>'
    )
    result = probe.parse_listing(page.encode(), source)
    assert result.valid == 2 and result.duplicate == 0
    assert [item.link for item in result.items] == [
        "https://news.example.com/Story/AbC?ID=9",
        "https://news.example.com/story/abc?ID=9",
    ]


@pytest.mark.parametrize(
    ("time_format", "raw"),
    [("%H:%M", "12:30"), ("%m-%d %H:%M", "12-22 09:30")],
)
def test_partial_timestamp_is_omitted_not_1900(time_format, raw):
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="time",
        time_attribute="",
        time_format=time_format,
    )
    page = f'<ul><li><a href="/article">News</a><time>{raw}</time></li></ul>'
    result = probe.parse_listing(page.encode(), source)
    xml = ET.fromstring(probe.build_rss(source, result))
    assert xml.find("channel/item/pubDate") is None
    assert result.valid == result.missing_time == 1


def test_wrong_declared_encoding_fails_instead_of_valid_replacement_text():
    gb = _sources()["example-gb18030"]
    bad = replace(gb, encoding="utf-8")
    with pytest.raises(probe.ProbeError, match="encoding invalid"):
        probe.run_probe(bad)


def test_inline_formatting_keeps_words_and_significant_spaces():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    html = (
        '<li><a href="/story">中<span>国</span>银行 2<em>0</em>26 '
        '<b>AI</b> news</a></li>'
    )
    result = probe.parse_listing(html.encode(), source)
    assert result.items[0].title == "中国银行 2026 AI news"


def test_explicit_line_breaks_preserve_word_and_datetime_boundaries():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="time",
        time_attribute="",
        time_format="%Y-%m-%d %H:%M",
    )
    html = (
        '<ul><li><a href="/article">AI<br>news</a>'
        '<time>2026-12-22<br>09:30</time></li></ul>'
    )
    result = probe.parse_listing(html.encode(), source)
    assert result.valid == 1 and result.missing_time == 0
    assert result.items[0].title == "AI news"
    assert result.items[0].published.isoformat() == "2026-12-22T09:30:00+08:00"


def test_ipv6_literal_listing_url_is_rejected_explicitly():
    with pytest.raises(probe.ProbeError, match="invalid source configuration"):
        _source(listing_url="https://[2001:db8::1]/news/index.html")


def test_ipv6_article_link_is_unrecognized_for_domain_listing():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    html = (
        '<ul><li><a href="https://[2001:db8::1]/article?id=2">'
        "IPv6 article</a></li></ul>"
    )
    result = probe.parse_listing(html.encode(), source)
    assert result.valid == 0 and result.unrecognized == 1


def test_listing_self_link_and_broken_absolute_link_are_unrecognized():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    html = (
        '<ul><li><a href="./index.html#top">Top</a></li>'
        '<li><a href="https://">Broken</a></li>'
        '<li><a href="/article">Story</a></li></ul>'
    )
    result = probe.parse_listing(html.encode(), source)
    assert (result.valid, result.unrecognized, result.duplicate) == (1, 2, 0)
    assert result.items[0].link == "https://news.example.com/article"


def test_same_listing_path_with_article_identity_query_is_kept():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    html = '<ul><li><a href="/news/index.html?article=7">Story</a></li></ul>'
    result = probe.parse_listing(html.encode(), source)
    assert result.valid == 1 and result.unrecognized == 0
    assert result.items[0].link == (
        "https://news.example.com/news/index.html?article=7"
    )


def test_direct_string_input_obeys_two_mib_limit():
    source = _source(
        item_selector="li",
        title_selector="a",
        link_selector="a",
        time_selector="",
        time_attribute="",
        time_format="",
    )
    page = '<ul><li><a href="/a">x</a></li></ul>'
    oversized = page + " " * (probe.MAX_HTML_BYTES + 1)
    with pytest.raises(probe.ProbeError, match="exceeds size limit"):
        probe.parse_listing(oversized, source)


def test_cli_reports_counts_writes_rss_and_keeps_logs_safe(tmp_path, capsys, caplog):
    output = tmp_path / "feed.xml"
    with caplog.at_level(logging.INFO, logger=probe.__name__):
        code = probe.main(
            [
                "--config",
                str(CONFIG),
                "--source",
                "example-edge-cases",
                "--output",
                str(output),
            ]
        )
    captured = capsys.readouterr()
    assert code == 0
    assert json.loads(captured.out) == {
        "source": "example-edge-cases",
        "matched": 12,
        "valid": 4,
        "duplicate": 1,
        "unrecognized": 7,
        "over_limit": 0,
        "missing_time": 1,
    }
    assert captured.err == ""
    rss = output.read_bytes()
    parsed = feedparser.parse(rss)
    assert len(parsed.entries) == 4
    assert publisher_source_coverage(parsed)["source_unrecognized"] == 7
    logs = caplog.text + captured.out + captured.err
    for forbidden in (
        "SECRET_TOKEN_VALUE",
        "CRED_MARKER",
        "RAW_HTML_MARKER",
        "HTML_ATTRIBUTE_SECRET",
        "article=1",
        "utm_source",
        "news.example.com",
    ):
        assert forbidden not in logs
    assert "matched=12" in caplog.text
    assert "valid=4" in caplog.text


def test_cli_returns_nonzero_when_no_valid_articles(tmp_path, capsys):
    config_path = _write_temp_config(
        tmp_path, b"<html><body><ul></ul></body></html>"
    )
    assert probe.main(["--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no valid articles" in captured.err


def test_cli_returns_nonzero_for_invalid_selector_without_html(tmp_path, capsys):
    config_path = _write_temp_config(
        tmp_path,
        b'<html><body><ul><li><h3>T</h3><a href="/a/1.html">x</a></li></ul></body></html>',
        item_selector="ul >",
    )
    assert probe.main(["--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid CSS selector" in captured.err
    assert "<li>" not in captured.err


def test_cli_returns_nonzero_for_wrong_declared_encoding(tmp_path, capsys):
    gb = _sources()["example-gb18030"]
    config_path = _write_temp_config(
        tmp_path, gb.sample_path.read_bytes(), encoding="utf-8"
    )
    assert probe.main(["--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "encoding invalid" in captured.err


def test_run_probe_defaults_to_local_sample_and_live_uses_declared_endpoint(
    monkeypatch,
):
    source = _sources()["example-over-limit"]
    expected = source.sample_path.read_bytes()
    called = {}

    def fake_fetch(url, timeout, max_attempts=3, cfg=None):
        called.update(url=url, timeout=timeout, max_attempts=max_attempts, cfg=cfg)
        return expected

    monkeypatch.setattr(probe, "fetch_feed", fake_fetch)
    result, rss = probe.run_probe(source)
    assert called == {}
    assert result.matched == 10 and rss
    live_result, live_rss = probe.run_probe(source, live=True)
    assert called == {
        "url": source.listing_url,
        "timeout": 6,
        "max_attempts": 1,
        "cfg": {"feeds": [{"url": source.listing_url}]},
    }
    assert live_result == result
    assert live_rss == rss


def test_fetch_listing_keeps_feed_byte_environment_unchanged(monkeypatch):
    source = _sources()["example-gb18030"]
    monkeypatch.setenv("AI_FILTER_MAX_FEED_BYTES", "8388608")
    monkeypatch.setattr(
        probe, "fetch_feed", lambda *args, **kwargs: b"<html></html>"
    )
    assert probe.fetch_listing(source.listing_url) == b"<html></html>"
    assert os.environ["AI_FILTER_MAX_FEED_BYTES"] == "8388608"


def test_fetch_listing_rejects_payload_over_two_mib_before_parsing(monkeypatch):
    source = _sources()["example-gb18030"]
    monkeypatch.setattr(
        probe,
        "fetch_feed",
        lambda *args, **kwargs: b"x" * (probe.MAX_HTML_BYTES + 1),
    )
    with pytest.raises(probe.ProbeError, match="exceeds size limit"):
        probe.fetch_listing(source.listing_url)


def _addrinfo(address="93.184.216.34"):
    return [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
    ]


class _FakeSocket:
    def __init__(self, response):
        self.response = io.BytesIO(response)
        self.destination = None
        self.timeout = None
        self.sent = b""

    def connect(self, destination):
        self.destination = destination

    def settimeout(self, timeout):
        self.timeout = timeout

    def sendall(self, request):
        self.sent += request

    def makefile(self, *_args, **_kwargs):
        return self.response

    def close(self):
        pass


def _http_response(status, reason, body=b"", headers=b""):
    return (
        f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\n".encode()
        + headers
        + b"Connection: close\r\n\r\n"
        + body
    )


def _install_transport(monkeypatch, raw_responses):
    from routes import security

    sockets = []
    responses = iter(raw_responses)

    def socket_factory(family, kind):
        assert family == socket.AF_INET and kind == socket.SOCK_STREAM
        sock = _FakeSocket(next(responses))
        sockets.append(sock)
        return sock

    class Context:
        check_hostname = True
        verify_mode = security.ssl.CERT_REQUIRED

        def wrap_socket(self, sock, *, server_hostname):
            assert server_hostname == "news.example.com"
            return sock

    monkeypatch.setattr(
        security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: _addrinfo(),
    )
    monkeypatch.setattr(security.socket, "socket", socket_factory)
    monkeypatch.setattr(
        security.ssl,
        "create_default_context",
        lambda *_args, **_kwargs: Context(),
    )
    return sockets


def test_network_fetch_uses_pinned_fetch_feed_and_parses_mocked_response(
    monkeypatch,
):
    source = _sources()["example-edge-cases"]
    body = source.sample_path.read_bytes()
    sockets = _install_transport(monkeypatch, [_http_response(200, "OK", body)])

    payload = probe.fetch_listing(source.listing_url)

    assert payload == body
    assert len(sockets) == 1
    sock = sockets[0]
    assert sock.destination == ("93.184.216.34", 443)
    assert sock.sent.startswith(b"GET /news/index.html HTTP/1.1\r\n")
    assert b"Host: news.example.com\r\n" in sock.sent
    result = probe.parse_listing(payload, source)
    assert result.valid == 4


@pytest.mark.parametrize(
    "location",
    [
        b"https://169.254.169.254/private?token=SECRET_REDIRECT\r\n",
        b"https://news.example.com/other?token=SECRET_REDIRECT\r\n",
    ],
)
def test_network_redirect_is_rejected_by_single_endpoint_policy(
    monkeypatch, location
):
    source = _sources()["example-edge-cases"]
    sockets = _install_transport(
        monkeypatch,
        [_http_response(302, "Found", headers=b"Location: " + location)],
    )

    with pytest.raises(probe.ProbeError, match="listing fetch rejected") as exc:
        probe.fetch_listing(source.listing_url)

    assert len(sockets) == 1
    assert "SECRET_REDIRECT" not in str(exc.value)
    assert "169.254" not in str(exc.value)


def test_network_fetch_rejects_non_public_dns_answer_before_socket(monkeypatch):
    from routes import security

    source = _sources()["example-edge-cases"]
    monkeypatch.setattr(
        security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: _addrinfo("169.254.169.254"),
    )
    monkeypatch.setattr(
        security.socket,
        "socket",
        lambda *_args, **_kwargs: pytest.fail("socket must not be opened"),
    )
    with pytest.raises(probe.ProbeError, match="listing fetch rejected"):
        probe.fetch_listing(source.listing_url)


def test_network_fetch_rejects_response_over_two_mib(monkeypatch):
    source = _sources()["example-edge-cases"]
    body = b"x" * (probe.MAX_HTML_BYTES + 1)
    sockets = _install_transport(monkeypatch, [_http_response(200, "OK", body)])

    with pytest.raises(probe.ProbeError, match="exceeds size limit"):
        probe.fetch_listing(source.listing_url)

    assert len(sockets) == 1


def test_probe_script_avoids_pipeline_models_database_and_push_paths():
    source_path = ROOT / "scripts" / "probe_scrapling_feed.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    roots = set()
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
            modules.add(node.module)
            if node.module == "core":
                for alias in node.names:
                    modules.add(f"core.{alias.name}")
    assert roots.isdisjoint(
        {
            "db",
            "routes",
            "services",
            "flask",
            "openai",
            "httpx",
            "requests",
            "sqlite3",
            "subprocess",
        }
    )
    assert {name for name in modules if name == "core" or name.startswith("core.")} == {
        "core.article_identity"
    }
    assert "process_feed" not in source
    assert "git push" not in source
