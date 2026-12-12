"""A private throwaway PG15 socket only, including an unfinished sender transaction."""
import os
from types import SimpleNamespace

import pytest

from scripts import legacy_capture_route as routing
from scripts import legacy_feed_guard as feeds
from scripts import legacy_original_ingress as original
from services import admission_fence as gate
from tests.test_legacy_capture_route import ORIGINAL, SECRET
from tests.test_legacy_feed_guard import OP, OTHER
from tests.test_legacy_feed_guard import database, pg_cluster_fixture  # noqa: F401


@pytest.fixture
def window(database, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(original.legacy, "ROOT_UID", os.geteuid())

    def record(name, data):
        path = tmp_path / name
        path.write_bytes(data)
        path.chmod(0o400)
        return original.legacy._record(path)[0]

    with database() as conn:
        conn.execute("ALTER TABLE feeds ADD user_id int DEFAULT 1, ADD webhook_url text")
        conn.execute("""CREATE TABLE integrations(user_id int PRIMARY KEY, webhook_url text,
                     webhook_secret text, webhook_enabled boolean)""")
        conn.execute("INSERT INTO integrations VALUES(1,%s,%s,true)", (routing._url(ORIGINAL), SECRET.decode()))
        # Deliberately omit the capture listener, journal and client list.
        return SimpleNamespace(p={"operation_id": OP, "dsn": record("dsn", conn.info.dsn.encode()),
                                  "key": record("key", SECRET), "capture": {"receiver_port": ORIGINAL}})


def test_frozen_writer_and_busy_sessions_do_not_block_withdrawal(window, database):  # noqa: F811
    import psycopg

    digest = original.verify(window)
    assert gate.HEX64.fullmatch(digest)
    with database() as sender, database() as other:
        sender.execute("BEGIN")
        sender.execute("SELECT 1")
        with pytest.raises(feeds.GuardError, match="busy"):
            feeds.inspect(other)
        assert original.verify(window) == digest
        sender.execute("UPDATE feeds SET disabled=true WHERE id=1")
        sender.execute("UPDATE integrations SET webhook_enabled=false")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            feeds.inspect(other)
        assert original.verify(window) == digest
        assert sender.execute("SELECT disabled FROM feeds WHERE id=1").fetchone() == (True,)
        sender.execute("ROLLBACK")
        sender.execute("UPDATE feeds SET parsing_error_count=parsing_error_count+1, next_check_at=now()")
        assert original.verify(window) == digest
        sender.execute("UPDATE feeds SET disabled=false WHERE id=3")
        assert original.verify(window) != digest


def test_one_read_only_snapshot_even_if_a_flag_commits_mid_read(window, database, monkeypatch):  # noqa: F811
    before = original.verify(window)
    identity = feeds._identity
    with database() as writer:
        def interleave(conn):
            result = identity(conn)
            assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
            assert conn.execute("SHOW transaction_isolation").fetchone() == ("repeatable read",)
            writer.execute("UPDATE feeds SET disabled=true WHERE id=1")
            return result

        with monkeypatch.context() as context:
            context.setattr(feeds, "_identity", interleave)
            assert original.verify(window) == before
        assert original.verify(window) != before


@pytest.mark.parametrize("change", [
    "UPDATE integrations SET webhook_enabled=false",
    "UPDATE integrations SET webhook_url='http://127.0.0.1:19001/webhook'",
    "UPDATE integrations SET webhook_secret='changed'",
    "UPDATE feeds SET webhook_url='http://127.0.0.1:19002/webhook' WHERE id=1",
    "UPDATE feeds SET user_id=2 WHERE id=1",
    "UPDATE schema_version SET version='132'",
    "CREATE SCHEMA rss_fg_" + OP[:48],
    "CREATE SCHEMA rss_route_" + OP[:48],
    "CREATE TRIGGER unexpected BEFORE DELETE ON integrations FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()",
    "CREATE TRIGGER unexpected BEFORE UPDATE ON feeds FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()",
])
def test_route_schema_or_trigger_drift_blocks_verification(window, database, change):  # noqa: F811
    with database() as conn:
        conn.execute(change)
        with pytest.raises(gate.AdmissionError):
            original.verify(window)


def test_recreated_relation_and_other_operation_have_different_digests(window, database):  # noqa: F811
    digest = original.verify(window)
    window.p["operation_id"] = OTHER
    assert original.verify(window) != digest
    window.p["operation_id"] = OP
    with database() as conn:
        conn.execute("ALTER TABLE integrations RENAME TO old; CREATE TABLE integrations AS SELECT * FROM old")
        assert original.verify(window) != digest
