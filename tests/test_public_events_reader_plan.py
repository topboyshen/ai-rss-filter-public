"""In-memory regression checks for the pinned public reader's event-first joins."""
import sqlite3
import unittest

from ops.public_events.radar_plan import RadarConnection, event_first


GROUP = (
    "WITH RECURSIVE event_group(event_id) AS ("
    " SELECT ? UNION SELECT child.event_id FROM events AS child"
    " JOIN event_group AS parent ON child.merged_into = parent.event_id) "
)
RANKED = (
    GROUP + ", ranked AS (SELECT outcome.id FROM event_outcomes AS outcome JOIN event_group "
    " ON event_group.event_id = outcome.event_id WHERE outcome.is_current = 1 "
    "AND outcome.measured_at <= ?) SELECT id FROM ranked ORDER BY id"
)
KEYS = (
    GROUP + "SELECT outcome.id FROM event_outcomes AS outcome JOIN event_group "
    "ON event_group.event_id = outcome.event_id WHERE outcome.is_current = 1 "
    "AND outcome.measured_at <= ? ORDER BY outcome.id"
)
REFS = (
    GROUP + "SELECT mapping.id FROM event_group AS grouped JOIN event_securities AS mapping "
    " ON mapping.event_id = grouped.event_id WHERE mapping.is_current = 1 "
    "AND lower(mapping.relation_type) = 'market_reference' ORDER BY mapping.id"
)


class TestPlans(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", factory=RadarConnection)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE events(event_id TEXT PRIMARY KEY, merged_into TEXT);
            INSERT INTO events VALUES ('a',NULL),('b','a'),('c','b'),('d',NULL);
            CREATE TABLE event_outcomes(id INTEGER PRIMARY KEY, event_id, is_current, measured_at);
            CREATE INDEX by_event ON event_outcomes(event_id, measured_at);
            INSERT INTO event_outcomes VALUES
              (1,'a',1,1),(2,'b',0,1),(3,'c',1,2),(4,'c',1,3),(5,'d',1,1);
            CREATE TABLE event_securities(id INTEGER PRIMARY KEY, event_id, is_current, relation_type);
            CREATE INDEX by_mapping ON event_securities(event_id);
            INSERT INTO event_securities VALUES
              (1,'a',1,'direct'),(2,'b',1,'market_reference'),(3,'c',1,'MARKET_REFERENCE'),
              (4,'c',0,'market_reference'),(5,'d',1,'market_reference');
            PRAGMA query_only=ON;
        """)

    def test_identical_merged_result_and_indexed_reads(self):
        for sql, args, expected, table in (
            (RANKED, ("a", 2), [(1,), (3,)], "outcome"),
            (KEYS, ("a", 2), [(1,), (3,)], "outcome"),
            (REFS, ("a",), [(2,), (3,)], "mapping"),
        ):
            with self.subTest(table=table, sql=sql):
                self.assertEqual(sqlite3.Connection.execute(self.db, sql, args).fetchall(), expected)
                self.assertEqual(self.db.execute(sql, args).fetchall(), expected)
                self.assertEqual(self.db.execute(sql, ("absent", *args[1:])).fetchall(), [])
                tuned = event_first(sql)
                self.assertIn("CROSS JOIN", tuned)
                self.assertEqual(event_first(tuned), tuned)
                plan = self.db.execute("EXPLAIN QUERY PLAN " + tuned, args)
                self.assertTrue(any(f"SEARCH {table} USING" in row[3] for row in plan))

    def test_unrelated_sql_and_bindings(self):
        for sql in (REFS.replace("market_reference", "direct"),
                    KEYS.replace("is_current = 1", "is_current = 0"),
                    "SELECT ?", "SELECT 1"):
            self.assertEqual(sql, event_first(sql))
        self.assertEqual(self.db.execute("SELECT ?", (RANKED,)).fetchone(), (RANKED,))
        with self.assertRaises(sqlite3.OperationalError):
            self.db.execute("DELETE FROM events")


if __name__ == "__main__":
    unittest.main()
