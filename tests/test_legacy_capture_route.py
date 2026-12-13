import pytest

from scripts import legacy_capture_route as routing
from scripts import legacy_feed_guard as feeds
from services.admission_fence import AdmissionError
from tests.test_legacy_feed_guard import OP, OTHER, temporary_postgres
from tests.test_legacy_feed_guard import pg_cluster_fixture, stock_binary_fixture  # noqa: F401


SECRET = b"isolated-stock-signing-key"
ORIGINAL = 18082
CAPTURE = 18083


def call(conn, action, binding, *, key=SECRET, operation=OP):
    return routing.route(conn, action, operation, binding, key, ORIGINAL, CAPTURE)


def seed_stock_route(cluster, stock_fixture):
    with cluster("postgres") as admin:
        admin.execute("CREATE DATABASE synthetic_capture")
        stock_fixture(admin.info.host, "synthetic_capture")
    with cluster("synthetic_capture") as conn:
        user = conn.execute("INSERT INTO users(username) VALUES ('synthetic') RETURNING id").fetchone()[0]
        cat = conn.execute("INSERT INTO categories(user_id,title) VALUES(%s,'synthetic') RETURNING id", (user,)).fetchone()[0]
        conn.execute("""INSERT INTO feeds(user_id,category_id,title,feed_url,site_url,webhook_url)
            VALUES (%s,%s,'synthetic','http://127.0.0.1:18081/feed','http://127.0.0.1:18081',NULL)""", (user, cat))
        conn.execute("""INSERT INTO integrations(user_id,webhook_enabled,webhook_url,webhook_secret,pinboard_tags)
            VALUES(%s,true,%s,%s,'preserve exact integration settings')""",
                     (user, routing._url(ORIGINAL), SECRET.decode()))


@pytest.mark.parametrize("schema", ["synthetic", "stock"])
def test_route_transaction_on_pg15(cluster, request, schema):
    import psycopg

    if schema == "stock":
        seed_stock_route(cluster, request.getfixturevalue("stock_fixture"))
    else:
        _seed_identical(cluster, "synthetic_capture")
    with cluster("postgres") as admin:
        with cluster("synthetic_capture") as conn:
            original = conn.execute("SELECT to_jsonb(i) FROM integrations i").fetchone()[0]
            binding = feeds.inspect(conn)["binding"]
            assert call(conn, "inspect", binding) == "open"
            with pytest.raises(AdmissionError):
                call(conn, "arm", binding, key=b"wrong-key")
            conn.execute("UPDATE feeds SET webhook_url='http://127.0.0.1:18084/webhook'")
            with pytest.raises(AdmissionError):
                call(conn, "arm", feeds.inspect(conn)["binding"])
            conn.execute("UPDATE feeds SET webhook_url=NULL")
            assert call(conn, "arm", binding) == "held"
            assert feeds.arm(conn, OP, binding)["state"] == "held"
        with cluster("synthetic_capture") as conn:
            assert call(conn, "query", binding) == "held"
            assert conn.execute("SELECT to_jsonb(i) FROM integrations i").fetchone()[0] == dict(original, webhook_url=routing._url(CAPTURE))
            for command in ("UPDATE integrations SET webhook_enabled=false", "DELETE FROM integrations",
                            "INSERT INTO integrations DEFAULT VALUES", "TRUNCATE integrations"):
                with pytest.raises(psycopg.errors.RaiseException, match="held"):
                    conn.execute(command)
            for other in (dict(key=b"wrong-key"), dict(operation=OTHER), dict(operation=OP[:48] + "0" * 16)):
                with pytest.raises(AdmissionError):
                    call(conn, "restore", binding, **other)
            assert call(conn, "query", binding) == "held"
            assert call(conn, "restore", binding) == "restored"
            assert feeds.restore(conn, OP, binding)["state"] == "restored"
        with cluster("synthetic_capture") as conn:
            assert call(conn, "query", binding) == "restored"
            assert conn.execute("SELECT to_jsonb(i) FROM integrations i").fetchone()[0] == original
            with pytest.raises(AdmissionError):
                call(conn, "restore", binding)
        admin.execute("DROP DATABASE synthetic_capture")


def _seed_identical(cluster, db="synthetic_twins"):
    from psycopg import sql

    with cluster("postgres") as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    with cluster(db) as conn:
        conn.execute("CREATE TABLE schema_version(version text); INSERT INTO schema_version VALUES ('131')")
        conn.execute("CREATE TABLE feeds(id bigint PRIMARY KEY, user_id int, disabled boolean, webhook_url text)")
        conn.execute("INSERT INTO feeds VALUES(1,1,false,NULL)")
        conn.execute("CREATE TABLE integrations(user_id int PRIMARY KEY, webhook_url text, webhook_secret text, webhook_enabled boolean)")
        conn.execute("INSERT INTO integrations VALUES(1,%s,%s,true)", (routing._url(ORIGINAL), SECRET.decode()))


def test_reject_identical_feeds_on_another_cluster(cluster):
    # Independent initdb, identical database name, table shape, key and original rows.
    with temporary_postgres() as other_cluster:
        for make_conn in (cluster, other_cluster):
            _seed_identical(make_conn)
        with cluster("synthetic_twins") as a, other_cluster("synthetic_twins") as b:
            assert feeds._rows(a) == feeds._rows(b)
            assert feeds._identity(a)[0] != feeds._identity(b)[0]
            binding = feeds.inspect(a)["binding"]
            for action in ("inspect", "arm", "query", "restore"):
                with pytest.raises(AdmissionError):
                    call(b, action, binding)
            assert b.execute("SELECT webhook_url FROM integrations").fetchall() == [(routing._url(ORIGINAL),)]
            assert not routing._triggers(b)
