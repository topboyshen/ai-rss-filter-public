"""Revalidate the last complete week's overview in one fresh read transaction."""
import copy
import hashlib
import marshal
import sqlite3
from datetime import datetime


def _digest(cursor):
    # Version 2 has no object sharing. Only encode SQLite scalar tuples, never
    # decode external bytes. Keep row boundaries, types and selected columns.
    names = tuple(col[0] for col in cursor.description)
    return hashlib.sha256(marshal.dumps(names, 2))


class _Reads:
    """The pinned builder reads via execute() and also asks for getlimit()."""

    def __init__(self, conn):
        self.conn = conn
        self.getlimit = conn.getlimit
        self.queries = []
        self.bindings = 0
        self.complete = True

    def execute(self, sql, parameters=()):
        try:
            cursor = self.conn.execute(sql, parameters)
        except sqlite3.Error:
            # A missing optional table may be handled by the stock builder.
            # Its degraded result must never become reusable.
            self.complete = False
            raise
        self.bindings += len(parameters)
        if (not self.complete or len(self.queries) >= 160 or self.bindings > 65_536
                or not sql.lstrip().upper().startswith("SELECT ")
                or cursor.row_factory is not sqlite3.Row):
            self.complete = False
            return cursor
        signature = _digest(cursor)
        self.queries.append((sql, tuple(parameters), signature))

        def row_factory(cur, row):
            signature.update(marshal.dumps(row, 2))
            return sqlite3.Row(cur, row)

        cursor.row_factory = row_factory
        return cursor


def _unchanged(conn, queries, check_deadline, deadline):
    # Recheck the small display/relationship reads first. An edited mapping
    # should not require scanning the entire week twice.
    for sql, args, prior in queries:
        check_deadline(deadline)
        cursor = conn.execute(sql, args)
        cursor.row_factory = None
        current = _digest(cursor)
        for row in cursor:
            current.update(marshal.dumps(row, 2))
        if current.digest() != prior:
            return False
    return True


def validated_overview(weekly):
    """One bounded entry, local to this worker. The reader gate serializes builds.

    Run inside the stock builder's deadline and the caller's BEGIN. No open
    handle or snapshot survives the request. Do not infer validity from times,
    counts or append-only markers. Re-read even visibility and relation inputs.
    """
    build = weekly._build_weekly_report
    entry = None

    def overview(conn, week_start, now, deadline, *, block=None, page=1, workbench=False):
        nonlocal entry
        args = (week_start, now, deadline)
        if workbench:
            return build(conn, *args, block=block, page=page, workbench=True)
        if (block is not None or page != 1 or not conn.in_transaction
                or week_start != weekly.parse_report_week(None, now=now)):
            return build(conn, *args, block=block, page=page)

        key = (week_start, datetime.fromtimestamp(now, weekly.daily.REPORT_TZ).date())
        if entry and entry[0] == key:
            try:
                same = _unchanged(conn, entry[1], weekly._check_deadline, deadline)
            except sqlite3.Error:
                # Rebuild once under the original deadline. Only the pinned
                # builder decides whether an optional read can be omitted.
                entry = None
                if not conn.in_transaction:
                    raise
                weekly._check_deadline(deadline)
                same = False
            if same:
                result = copy.deepcopy(entry[2])
                window = weekly.report_window(week_start, now)
                result.update(weekly._header(week_start, window, now))
                return result

        entry = None
        reads = _Reads(conn)
        result = build(reads, *args, block=block, page=page)
        if reads.complete and reads.queries:
            signatures = [(sql, params, h.digest()) for sql, params, h in reads.queries]
            small = ("FROM event_securities ", "FROM securities", "FROM sqlite_master ",
                     "FROM event_possible_same_relations ")
            signatures.sort(key=lambda q: not any(part in q[0] for part in small))
            entry = key, signatures, copy.deepcopy(result)
        return result

    return overview
