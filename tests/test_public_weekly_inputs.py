"""Run with the pinned image's services. All test data lives in memory."""
import datetime
import sqlite3
import unittest
from unittest.mock import Mock, patch

from services import event_weekly_report as stock
from ops.public_events.weekly_reader import weekly_reader
from ops.public_events.weekly_inputs import validated_overview


class WeeklyInputsTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
          CREATE TABLE events(event_id TEXT PRIMARY KEY,title,event_type,priority);
          CREATE TABLE event_evidence(evidence_id TEXT PRIMARY KEY,event_id,source_uri,source_name,
            claim_text,stance,announcement_at,observed_at,mapping_id);
          CREATE INDEX idx_event_evidence_unbound_observed
            ON event_evidence(observed_at,evidence_id) WHERE mapping_id IS NULL;
          CREATE INDEX idx_event_evidence_unbound_event_observed
            ON event_evidence(event_id,observed_at,evidence_id) WHERE mapping_id IS NULL;
          CREATE TABLE event_merge_history(source_event_id,target_event_id,merged_at);
          CREATE TABLE news_cache(link,score_path);
          CREATE TABLE event_securities(event_id,security_id,relation_type,created_at,revision);
          CREATE TABLE securities(security_id,asset_type,name);
          INSERT INTO events VALUES('a','甲公司公布业绩','policy',8),('b','乙公司发布公告','policy',7);
        """)
        self.reader = weekly_reader(stock)
        self.full = Mock(wraps=self.reader._build_weekly_report)
        self.reader._build_weekly_report = self.full
        self.reader._build_weekly_report = validated_overview(self.reader)
        self.now = int(datetime.datetime(2026, 12, 11, 13, tzinfo=stock.daily.REPORT_TZ).timestamp())
        self.week = stock.parse_report_week(None, now=self.now)
        self.start = stock.report_window(self.week, self.now)["start"]
        self.add("one", "a", "甲公司公布业绩", 1)
        self.add("two", "b", "乙公司发布公告", 2)

    def add(self, key, event, headline, offset):
        self.conn.execute("INSERT INTO event_evidence VALUES(?,?,?,'测试',?,'supports',NULL,?,NULL)",
                          (key, event, "https://example.com/" + key, headline, self.start + offset))

    def read(self, *, now=None, week=None, **kwargs):
        now, week = now or self.now, week or self.week
        self.conn.execute("BEGIN")
        try:
            report = self.reader.build_weekly_report(self.conn, week, now, **kwargs)
            expected = stock.build_weekly_report(self.conn, week, now, **kwargs)
            self.assertEqual(report, expected)
            self.assertEqual(report["generated_at"], now)
            return report
        finally:
            self.conn.rollback()

    def test_verified_reuse_and_input_changes(self):
        report = self.read()
        report["blocks"].clear()
        self.read(now=self.now + 80)
        self.assertEqual(self.full.call_count, 1)
        self.conn.execute("UPDATE events SET title='更名后的标题',priority=9 WHERE event_id='a'")
        self.read()
        self.assertEqual(self.full.call_count, 2)
        self.conn.execute("INSERT INTO news_cache VALUES('https://example.com/one','not_public')")
        self.assertEqual(self.read()["evidence_count"], 1)
        self.conn.execute("UPDATE news_cache SET score_path=?", (stock.daily._PUBLIC_SCORE_PATH_VALUES[0],))
        self.assertEqual(self.read()["evidence_count"], 2)
        self.add("late", "b", "乙公司否认消息", 10)
        self.assertEqual(self.read()["evidence_count"], 3)
        self.conn.execute("UPDATE event_evidence SET claim_text='乙公司澄清事项' WHERE evidence_id='late'")
        self.read()
        self.add("older", "b", "乙公司更早公告", -9 * 86400)
        self.read()
        self.conn.execute("INSERT INTO event_merge_history VALUES('b','a',?)", (self.start + 100,))
        self.assertEqual(self.read()["event_group_count"], 1)
        self.assertEqual(self.full.call_count, 8)

    def test_late_dependency_and_day_boundary(self):
        self.read()
        self.conn.execute("INSERT INTO securities VALUES('s','equity','甲公司')")
        self.conn.execute("INSERT INTO event_securities VALUES('a','s','direct',?,1)", (self.start,))
        self.read()
        self.conn.execute("UPDATE securities SET name='甲公司新名'")
        self.read()
        self.assertEqual(self.full.call_count, 3)
        self.read(now=self.now + 86400)
        self.assertEqual(self.full.call_count, 4)
        for _ in range(2):
            self.read(week=self.week + datetime.timedelta(days=7))
            self.read(week=self.week - datetime.timedelta(days=7))
            self.read(block="new", page=1)
        self.assertEqual(self.full.call_count, 10)

    def test_validation_error_rebuilds_once(self):
        self.read()
        with patch("ops.public_events.weekly_inputs._unchanged",
                   side_effect=sqlite3.OperationalError("unavailable")):
            self.read(now=self.now + 1)
        self.assertEqual(self.full.call_count, 2)
        self.read(now=self.now + 2)
        self.assertEqual(self.full.call_count, 2)

    def test_missing_dependency_never_serves_cached_result(self):
        self.read()
        self.conn.execute("DROP TABLE news_cache")
        with self.assertRaises(sqlite3.OperationalError):
            self.read()


if __name__ == "__main__":
    unittest.main()
