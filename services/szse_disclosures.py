"""Read only the SZSE listed-company catalogue. No PDFs, feeds or model calls."""
from __future__ import annotations

import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import httpx

BEIJING = timezone(timedelta(hours=8))
ENDPOINT = "https://www.szse.cn/api/disc/announcement/annList"
DETAIL = "https://www.szse.cn/disclosure/listed/bulletinDetail/index.html?"
SIZE = 50
MAX_PAGES = 200
MAX_BYTES = 1024 * 1024


class Incomplete(Exception):
    """Stable, non-sensitive reasons. Never store response bodies on failure."""


def _announcement(item, day):
    if not isinstance(item, dict):
        raise Incomplete("invalid_entry")
    uid, title, stamp = (item.get(key) for key in ("id", "title", "publishTime"))
    if not (isinstance(uid, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", uid)):
        raise Incomplete("invalid_id")
    try:
        if str(UUID(uid)) != uid.lower():
            raise ValueError
    except ValueError:
        raise Incomplete("invalid_id") from None
    if not isinstance(title, str) or not title.strip() or len(title) > 2048 or "\ufffd" in title:
        raise Incomplete("invalid_title")
    try:
        parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        raise Incomplete("invalid_time") from None
    if parsed.date() != day or parsed.isoformat(sep=" ") != stamp:
        raise Incomplete("wrong_day")
    codes = item.get("secCode")
    codes = [] if codes is None else codes
    if not isinstance(codes, list) or not all(isinstance(v, str) and re.fullmatch(r"[0-9]{6}", v) for v in codes):
        raise Incomplete("invalid_issuer")
    return {"id": uid.lower(), "title": title.strip(), "source_time": stamp, "codes": sorted(set(codes))}


def page_count(total):
    return max(1, (total + SIZE - 1) // SIZE)


def decode_page(raw, day, number, expected=None):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise Incomplete("oversized_page")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Incomplete("invalid_json") from None
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise Incomplete("missing_data")
    total = data.get("announceCount")
    if type(total) is not int or total < 0 or total > SIZE * MAX_PAGES:
        raise Incomplete("invalid_total")
    if expected is not None and total != expected:
        raise Incomplete("total_changed")
    size = min(SIZE, total - (number - 1) * SIZE)
    if not 1 <= number <= page_count(total) or len(data["data"]) != size:
        raise Incomplete("short_page")
    items = [_announcement(row, day) for row in data["data"]]
    if len({row["id"] for row in items}) != len(items):
        raise Incomplete("duplicate_id")
    return total, items


def frozen_reader(root: Path):
    def read(day: date, page: int):
        path = root / day.isoformat() / f"page-{page:04d}.json"
        try:
            with path.open("rb") as f:
                return f.read(MAX_BYTES + 1)
        except OSError:
            raise Incomplete("missing_page") from None

    return read


class Catalogue:
    """One fixed public origin. Throttle attempts, including retries and head checks."""

    def __init__(self, client, *, interval=1.5, seconds=180):
        self.client = client
        self.next_at = 0
        self.interval = interval
        self.deadline = time.monotonic() + seconds

    def __call__(self, day: date, page: int):
        today = day.isoformat()
        body = {"stock": [], "seDate": [today, today], "channelCode": ["listedNotice_disc"],
                "pageSize": SIZE, "pageNum": page}
        if max(time.monotonic(), self.next_at) >= self.deadline:
            raise Incomplete("time_budget")
        time.sleep(max(0.0, self.next_at - time.monotonic()))
        self.next_at = time.monotonic() + self.interval
        try:
            with self.client.stream("POST", ENDPOINT, json=body, follow_redirects=False) as response:
                if response.status_code == 429:
                    raise Incomplete("rate_limited")
                if response.status_code != 200:
                    raise Incomplete(f"http_{response.status_code}")
                raw = bytearray()
                for part in response.iter_bytes(chunk_size=65536):
                    if time.monotonic() >= self.deadline:
                        raise Incomplete("time_budget")
                    if len(raw) + len(part) > MAX_BYTES:
                        raise Incomplete("oversized_page")
                    raw.extend(part)
                return bytes(raw)
        except httpx.HTTPError:
            raise Incomplete("network") from None


def client():
    return httpx.Client(timeout=10.0, trust_env=False, headers={"Accept-Encoding": "identity"})
