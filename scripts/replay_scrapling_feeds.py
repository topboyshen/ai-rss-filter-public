#!/usr/bin/env python3
"""Replay local HTML rounds for one explicitly enabled Scrapling source.

The replay entry reads local manifest/sample files only.  It never calls the
network fetcher and writes RSS files only when the service delivers a batch.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import threading

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import scrapling_feeds as feeds  # noqa: E402

_OUTPUT_LOCKS: dict[str, threading.Lock] = {}
_OUTPUT_LOCKS_GUARD = threading.Lock()


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay local HTML listing rounds into an isolated Scrapling state DB."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    return parser


def _load_manifest(path: Path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise feeds.ProbeError("replay manifest could not be read") from None
    rounds = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise feeds.ProbeError("replay manifest invalid") from None
        if not isinstance(row, dict):
            raise feeds.ProbeError("replay manifest invalid")
        at, html = row.get("at"), row.get("html")
        if not isinstance(at, str) or not isinstance(html, str) or not html:
            raise feeds.ProbeError("replay manifest invalid")
        try:
            when = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            raise feeds.ProbeError("replay manifest invalid") from None
        if when.tzinfo is None:
            raise feeds.ProbeError("replay manifest invalid")
        html_path = Path(html)
        if not html_path.is_absolute():
            html_path = path.resolve().parent / html_path
        rounds.append((when, html_path))
    if not rounds:
        raise feeds.ProbeError("replay manifest empty")
    return rounds


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise feeds.ProbeError("could not write RSS output") from None


def _write_report_row(path: Path, row: dict) -> None:
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
    except OSError:
        raise feeds.ProbeError("could not write replay report") from None


def _report_has_source(report_path: Path, source_name: str) -> bool:
    if not report_path.exists():
        return False
    try:
        lines = report_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise feeds.ProbeError("replay report could not be read") from None
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise feeds.ProbeError("replay report invalid") from None
        if isinstance(row, dict) and row.get("source") == source_name:
            return True
    return False


@contextmanager
def _output_lock(output_dir: Path, source_name: str):
    key = str((Path(output_dir).resolve(), source_name))
    with _OUTPUT_LOCKS_GUARD:
        lock = _OUTPUT_LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        raise feeds.ProbeError("replay already in progress")
    fd = None
    try:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise feeds.ProbeError("could not create output directory") from None
        digest = hashlib.sha256(source_name.encode("utf-8")).hexdigest()[:16]
        lock_path = output_dir / f".replay-{digest}.lock"
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise feeds.ProbeError("replay already in progress") from None
        except OSError:
            raise feeds.ProbeError("could not lock output directory") from None
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        lock.release()


def _safe_source_name(source_name: str) -> str:
    import re

    if (
        not isinstance(source_name, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", source_name)
        or source_name in {".", ".."}
        or ".." in source_name
        or "/" in source_name
        or "\\" in source_name
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in source_name)
    ):
        raise feeds.ProbeError("invalid source name")
    return source_name


def run_replay(
    config_path: Path,
    source_name: str,
    state_path: Path,
    output_dir: Path,
    manifest_path: Path,
) -> int:
    source_name = _safe_source_name(source_name)
    output_dir = Path(output_dir)
    feeds.resolve_source(config_path, source_name, require_enabled=True)
    rounds = _load_manifest(Path(manifest_path))
    with _output_lock(output_dir, source_name):
        try:
            (output_dir / "rss").mkdir(parents=True, exist_ok=True)
        except OSError:
            raise feeds.ProbeError("could not create output directory") from None
        report_path = output_dir / "report.jsonl"
        if _report_has_source(report_path, source_name):
            raise feeds.ProbeError("output directory already contains source rows")
        for number, (at, html_path) in enumerate(rounds, 1):
            try:
                html = html_path.read_bytes()
            except OSError:
                raise feeds.ProbeError("replay sample could not be read") from None
            used = {"written": False}

            def write_batch(_batch_id, rss, round_number=number):
                dest = output_dir / "rss" / f"{source_name}-{round_number:02d}.xml"
                used["written"] = True
                if dest.exists():
                    try:
                        existing = dest.read_bytes()
                    except OSError:
                        raise feeds.ProbeError("could not read RSS output") from None
                    if existing == rss:
                        return
                    raise feeds.ProbeError("RSS output conflict")
                _atomic_write(dest, rss)

            result = feeds.process_round(
                config_path,
                source_name,
                html,
                now=at,
                state_path=state_path,
                write_batch=write_batch,
            )
            target = output_dir / "rss" / f"{source_name}-{number:02d}.xml"
            if target.exists() and not used["written"]:
                raise feeds.ProbeError("RSS output conflict")
            _write_report_row(report_path, result.report_row())
    return len(rounds)


def main(argv: list[str] | None = None) -> int:
    args = _argument_parser().parse_args(argv)
    try:
        rounds = run_replay(
            args.config, args.source, args.state, args.output_dir, args.manifest
        )
        print(json.dumps({"source": args.source, "rounds": rounds}))
        return 0
    except feeds.ProbeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: replay failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
