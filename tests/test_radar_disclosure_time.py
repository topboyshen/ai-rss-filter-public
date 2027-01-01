"""An exchange disclosure date must not displace later news or leak into trading clocks."""
from datetime import datetime
import uuid

import pytest

from db.event_core import resolve_or_create_event, upsert_event_evidence, verify_event_core_schema
from services import event_radar_query as radar

MIDNIGHT = int(datetime.fromisoformat("2025-01-03T00:00:00+08:00").timestamp())
READ = MIDNIGHT - 300
PREFIX = "https://www.szse.cn/disclosure/listed/bulletinDetail/index.html?"


def add(conn, name, at, occurred=MIDNIGHT, url=PREFIX, *, offset=0, priority=7):
    ident = resolve_or_create_event(
        conn, {"case": name}, title=name, event_type="公告", direction="中性",
        priority=priority, occurred_at=occurred, available_at=at, now=at,
    )
    if url:
        upsert_event_evidence(
            conn, ident, source_uri=url + str(uuid.uuid4()), source_name="深交所",
            claim_key=name, claim_text=name, announcement_at=occurred,
            observed_at=at + offset, now=at + offset,
        )
    return ident


def test_paging_with_more_disclosures_than_fold_window(database):
    with database.get_connection() as conn:
        expected = []
        for i in range(126):
            at = READ - 180 - i // 6
            ident = add(conn, f"编号紧凑的公告第{i}号", at, priority=6 + i % 3)
            expected.append((at, 6 + i % 3, ident))
        for i, at in enumerate([READ - 10, READ - 181, READ - 194, READ - 540]):
            ident = add(conn, f"新闻第{i}条", at, at, None)
            expected.append((at, 7, ident))
        add(conn, "尚未收录", READ + 1)
        found, cursor = [], None
        for _ in range(6):
            items, raw, more = radar._load_event_page(conn, cursor, 30, False, READ)
            visible, folded, again = radar._fold_event_page_items(items, limit=30, sql_has_more=more)
            assert (raw, more) == (folded, again)
            found.extend(x["event_id"] for x in visible)
            if not more:
                break
            last = visible[-1]
            cursor = radar._decode_cursor(raw)
            assert cursor[0] == last.get("radar_at", last["occurred_at"])
        assert found == [key for _, _, key in sorted(expected, reverse=True)]
        assert len(found) == len(set(found)) == 130


def test_correction_is_frozen_and_labelled_across_midnight(database):
    from routes.event_radar_routes import _event_view, _similarity_views
    with database.get_connection() as conn:
        at = READ - 3600
        key = add(conn, "提前出现的上市公司公告", at)
        for when in (READ, MIDNIGHT, MIDNIGHT + 86_400):
            items, _, _ = radar._load_event_page(conn, None, 30, False, when)
            event = items[0]
            assert event["event_id"] == key and event["occurred_at"] == MIDNIGHT
            assert event["radar_at"] == at
            _, detail = radar._load_detail(conn, key, "overview", when)
            view = _event_view(detail["event"])
            assert view["occurred_at_label"] == "2025-01-02 22:55 收录 · 公告日期 2025-01-03"
            assert view["occurred_at_iso"] == "2025-01-02T22:55:00+08:00"
            assert _similarity_views([{"event": event}])[0]["occurred_at_label"] == view["occurred_at_label"]
        assert conn.execute("SELECT occurred_at FROM events WHERE event_id=?", (key,)).fetchone()[0] == MIDNIGHT


@pytest.mark.parametrize(("occurred", "url", "offset"), [
    (MIDNIGHT, None, 0),
    (MIDNIGHT, "https://other.test/disclosure/listed/bulletinDetail/index.html?", 0),
    (MIDNIGHT, PREFIX + "bad-prefix-", 0),
    (MIDNIGHT, PREFIX, 3),
    (MIDNIGHT + 1, PREFIX, 0),
    (MIDNIGHT - 86_400, PREFIX, 0),
])
def test_no_clock_substitution_for_unrelated_or_late_evidence(database, occurred, url, offset):
    with database.get_connection() as conn:
        add(conn, "其他记录", READ - 45, occurred, url, offset=offset)
        items, _, _ = radar._load_event_page(conn, None, 30, False, READ)
        assert "radar_at" not in items[0]
        assert items[0]["occurred_at"] == occurred


def test_indexes_seek_on_each_clock_and_upgrade_without_rewriting(database):
    with database.get_connection() as conn:
        add(conn, "已存事件", READ - 90)
        source = tuple(conn.execute("SELECT * FROM events").fetchone())
        conn.execute("DROP INDEX idx_events_radar_early")
        verify_event_core_schema(conn)
        conn.commit()
    database.init_db()
    database.init_db()
    with database.get_connection() as conn:
        verify_event_core_schema(conn)
        assert tuple(conn.execute("SELECT * FROM events").fetchone()) == source
        filters, args = radar._page_filters(False, False, 6.5, ("other",))
        sql, values = radar._ordered_candidates(filters, args, (READ, 8.0, str(uuid.uuid4())), 30)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN WITH RECURSIVE read_boundary(read_at) AS (VALUES (?)) " + sql,
            (READ, *values),
        ).fetchall()
        description = " ".join(row[3] for row in plan)
        assert "idx_events_radar_order" in description
        assert "idx_events_radar_early" in description
        assert "USE TEMP B-TREE FOR ORDER BY" not in description


def test_fold_cursor_only_suppresses_observed_copies_on_unchanged_prefix():
    def event(title):
        return dict(title=title, event_id=str(uuid.uuid4()), occurred_at=READ, priority=7)
    a, b, c, d = [event(x) for x in ("事项甲", "事项乙", "事项丙", "事项丁")]
    copy_a, copy_b = event("事项甲！"), event("事项乙。")
    _, token, _ = radar._fold_event_page_items([a, b, c, copy_a, copy_b, d], limit=2, sql_has_more=False)
    prior = radar._decode_cursor(token)
    assert len(token) < 384 and prior.fold
    page, token, _ = radar._fold_event_page_items(
        [c, copy_a, copy_b, d], previous=prior, limit=1, sql_has_more=False
    )
    assert page[0]["title"] == "事项丙"
    page, _, _ = radar._fold_event_page_items(
        [copy_a, copy_b, d], previous=radar._decode_cursor(token), limit=1, sql_has_more=False
    )
    assert page[0]["title"] == "事项丁"
    changed, _, _ = radar._fold_event_page_items(
        [c, event("重要新增"), copy_b, d], previous=prior, limit=2, sql_has_more=False
    )
    assert changed[1]["title"] == "重要新增"


def test_clock_requires_a_real_uuid_shaped_exchange_identifier(database):
    with database.get_connection() as conn:
        eid = add(conn, "错误编号", READ - 45)
        conn.execute("UPDATE event_evidence SET source_uri=? WHERE event_id=?",
                     (PREFIX + "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz", eid))
        items, _, _ = radar._load_event_page(conn, None, 30, False, READ)
        assert "radar_at" not in items[0]
