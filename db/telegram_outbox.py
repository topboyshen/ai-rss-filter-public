"""Durable intent for eligible article notifications, in the news transaction."""

import hashlib
import json


def article_key(link, strategy):
    fields = json.dumps([link, strategy], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(fields.encode()).hexdigest()


def init_storage(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS telegram_article_outbox (
            article_key TEXT PRIMARY KEY,
            destination TEXT NOT NULL,
            message TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN
                ('pending','delivery_unknown','confirmed','throttled','rejected')),
            ready_at INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            message_id INTEGER,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS telegram_article_due "
                 "ON telegram_article_outbox(state, ready_at, updated_at)")


def enqueue(conn, link, strategy, notice, now):
    destination, message = notice
    conn.execute(
        "INSERT INTO telegram_article_outbox(article_key,destination,message,updated_at) "
        "VALUES(?,?,?,?) ON CONFLICT(article_key) DO NOTHING",
        (article_key(link, strategy), destination, message, now),
    )


def hold_restored_notices(conn):
    """Hold replayable articles in the caller's offline recovery transaction."""
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_article_outbox'").fetchone()
    if table is None:
        return 0  # Backup predates article notifications.
    return conn.execute(
        "UPDATE telegram_article_outbox SET state='delivery_unknown', updated_at=CAST(strftime('%s','now') AS INTEGER) "
        "WHERE state IN ('pending', 'throttled')"
    ).rowcount


def claim(conn, key, destination, now):
    # Persist ambiguity before sending. A crash after provider acceptance must
    # not convert a possibly delivered alert back into an automatic retry.
    row = conn.execute(
        "UPDATE telegram_article_outbox SET state='delivery_unknown', "
        "destination=?, attempts=attempts+1, updated_at=? WHERE article_key=? "
        "AND destination IN ('',?) AND state IN ('pending','throttled') AND ready_at<=? "
        "AND NOT EXISTS (SELECT 1 FROM telegram_article_outbox AS limited "
        "WHERE limited.destination=? AND limited.state='throttled' AND limited.ready_at>?) "
        "RETURNING message",
        (destination, now, key, destination, now, destination, now),
    ).fetchone()
    conn.commit()
    return row[0] if row else None


def finish(conn, key, state, message_id, ready_at, now):
    conn.execute(
        "UPDATE telegram_article_outbox SET state=?, message_id=?, ready_at=?, updated_at=?, "
        "message=CASE WHEN ?='confirmed' THEN '' ELSE message END "
        "WHERE article_key=? AND state='delivery_unknown'",
        (state, message_id, ready_at, now, state, key),
    )
    conn.commit()


def due_keys(conn, destination, now, limit=5):
    rows = conn.execute(
        "SELECT article_key FROM telegram_article_outbox WHERE state IN ('pending','throttled') "
        "AND destination IN ('',?) AND ready_at<=? ORDER BY ready_at,updated_at,article_key LIMIT ?",
        (destination, now, limit),
    )
    return [row[0] for row in rows]
