"""Connection and history filtering shared by independent database reads."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from core.relevance import is_explicitly_irrelevant


@contextmanager
def locked_read_connection():
    """Keep the existing lock order. Transactional reads use the caller's connection instead."""
    # Resolve the active database at call time, after the public DB facade is loaded.
    from db.database import db_lock, get_read_only_connection

    with db_lock, get_read_only_connection() as conn:
        yield conn


def database_file_missing(exc: sqlite3.OperationalError) -> bool:
    """Distinguish a first run from a broken or inaccessible existing database."""
    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CANTOPEN:
        return False
    from db.database import DB_PATH

    path = Path(DB_PATH)
    return not path.exists() and path.parent.is_dir()


def relevant_article_clause(conn: sqlite3.Connection) -> str:
    """Apply the shared exclusion before ranking and limiting candidate rows."""
    conn.create_function("is_explicitly_irrelevant", 2, is_explicitly_irrelevant, deterministic=True)
    relevant = "NOT is_explicitly_irrelevant(tag, logic)"
    # A rolling-upgrade replica may predate the immutable veto fields.
    ledger = {row[1] for row in conn.execute("PRAGMA table_info(backtest_signals)")}
    if not {"irrelevance_veto", "veto_tag", "veto_logic"} <= ledger:
        return relevant
    if not any(row[1] == "strategy_version" for row in conn.execute("PRAGMA table_info(news_cache)")):
        return relevant
    # Match get_latest_signal_veto exactly, including revisions. Use the
    # cache row's strategy even when the public view reads a strategy family.
    return relevant + (
        " AND NOT COALESCE(("
        "SELECT s.irrelevance_veto OR is_explicitly_irrelevant(s.veto_tag, s.veto_logic) "
        "FROM backtest_signals AS s "
        "WHERE s.strategy_version = news_cache.strategy_version AND s.link = news_cache.link "
        "ORDER BY s.available_at DESC, s.id DESC LIMIT 1), 0)"
    )


def article_source_clause(feed_urls: list[str], params: list) -> str:
    """Match the stable primary feed and later sightings, including legacy rows."""
    placeholders = ",".join("?" for _ in feed_urls)
    params.extend(feed_urls)
    params.extend(feed_urls)
    return (
        f"(feed_url IN ({placeholders}) OR EXISTS ("
        "SELECT 1 FROM article_sources AS source_sighting "
        "WHERE source_sighting.link = news_cache.link "
        f"AND source_sighting.feed_url IN ({placeholders})))"
    )
