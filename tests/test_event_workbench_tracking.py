"""Tracking uses browser identity and confirmed event identities only."""

import sqlite3
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

import pytest
from redis.exceptions import RedisError, WatchError
from werkzeug.datastructures import MultiDict

import test_dashboard_browser_auth as browser_auth_tests
from test_event_radar import _cache_evidence_source, _event, _evidence, _security


dashboard_browser = browser_auth_tests.dashboard_browser
TRACKING = "/dashboard/events/tracking"
BASE_URL = "https://dashboard.example.invalid"
SECRET = "tracking-test-secret-in-an-isolated-database"


class TrackingRedis:
    """In-memory Redis transaction boundary for route tests."""

    def __init__(self):
        self.sets = {}
        self.contention = False

    def close(self):
        pass

    def zrevrange(self, key, start, end, *, withscores=False):
        members = sorted(self.sets.get(key, {}).items(), key=lambda item: (item[1], item[0]), reverse=True)
        members = members[start:end + 1]
        return members if withscores else [item for item, _ in members]

    def pipeline(self):
        return TrackingPipeline(self)


class TrackingPipeline:
    def __init__(self, store):
        self.store = store
        self.updates = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def watch(self, _key):
        pass

    def multi(self):
        pass

    def zrevrange(self, *args, **kwargs):
        return self.store.zrevrange(*args, **kwargs)

    def zrem(self, key, *members):
        self.updates.append(("remove", key, members))

    def zadd(self, key, members):
        self.updates.append(("add", key, members))

    def expire(self, _key, _seconds):
        pass

    def execute(self):
        if self.store.contention:
            self.store.contention -= 1
            raise WatchError("concurrent change")
        for action, key, members in self.updates:
            current = self.store.sets.setdefault(key, {})
            if action == "add":
                current.update(members)
            else:
                for member in members:
                    current.pop(member, None)


@pytest.fixture
def setup_tracking(monkeypatch):
    import app
    import db.database as database
    from routes import browser_auth, event_radar_routes, event_workbench_tracking_routes, security
    from services import event_workbench_tracking

    database.init_db()
    store = TrackingRedis()
    monkeypatch.setattr(event_workbench_tracking, "redis_client", lambda: store)
    monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "preview")
    monkeypatch.setattr(event_workbench_tracking_routes, "dashboard_session_secret", lambda: SECRET)
    monkeypatch.setattr(browser_auth, "_security_cfg", lambda: {"api_key": "tracking-test-key"})
    auth = {
        "value": browser_auth.DashboardAuth(kind="session", csrf_token="test-csrf", session_id="a" * 40),
    }
    monkeypatch.setattr(event_workbench_tracking_routes, "get_dashboard_auth", lambda: auth["value"])
    monkeypatch.setattr(event_radar_routes, "get_dashboard_auth", lambda: auth["value"])
    with security._rate_limit_lock:
        security._rate_limit_store.clear()
    return app.app, database, store, auth


def _follow(client, event_id, *, action="follow", return_to="tracking", csrf="test-csrf"):
    return client.post(
        TRACKING + "/follow",
        base_url=BASE_URL,
        data={"event_id": event_id, "action": action, "csrf_token": csrf, "return_to": return_to},
    )


def _page(client, query=""):
    return client.get(TRACKING + query, base_url=BASE_URL)


def test_tracking_uses_public_evidence_company_and_industry(setup_tracking):
    app, database, _store, _auth = setup_tracking
    event = _event(database, "test-follow", title="电池厂扩产")
    direct, _ = _security(database, event, "600101", name="甲甲科技")
    concept, _ = _security(database, event, "600102", name="乙乙科技", relation_type="concept")
    _evidence(database, event, "https://news.example/1", "甲甲科技公布投资意向")
    _evidence(database, event, "https://news.example/2", "甲甲科技更正投资金额", observed_at=600, stance="contradicts")
    _evidence(database, event, "https://news.example/internal", "不可展示的材料", observed_at=900)
    _cache_evidence_source(database, "https://news.example/internal", "quality_quarantine")
    with app.test_client() as client:
        assert _follow(client, event).status_code == 303
        page = _page(client)
        rendered = page.get_data(as_text=True)
        assert page.status_code == 200 and "no-store" in page.headers["Cache-Control"]
        assert "甲甲科技更正投资金额" in rendered and "https://news.example/2" in rendered
        assert "不可展示的材料" not in rendered and "乙乙科技" not in rendered
        assert "另有 1 项主题或规则关联" in rendered
        assert f'data-event-id="{event}"' in _page(client, f"?company={direct}").get_data(as_text=True)
        assert f'data-event-id="{event}"' not in _page(client, f"?company={concept}").get_data(as_text=True)
        assert f'data-event-id="{event}"' in _page(
            client, "?industry=%E6%B5%8B%E8%AF%95%E8%A1%8C%E4%B8%9A",
        ).get_data(as_text=True)
        assert f'data-event-id="{event}"' not in _page(client, "?industry=%3Aunknown").get_data(as_text=True)


def test_tracking_browser_session_isolation_and_csrf(setup_tracking, monkeypatch):
    from routes.browser_auth import DashboardAuth

    app, database, store, auth = setup_tracking
    event = _event(database, "test-browser-tracking")
    with app.test_client() as first:
        assert _follow(first, event, csrf="invalid").status_code == 403
        assert not store.sets
        store.contention = True
        saved = _follow(first, event)
        assert saved.status_code == 303
        assert "Secure" in saved.headers["Set-Cookie"] and "HttpOnly" in saved.headers["Set-Cookie"]
        auth["value"] = DashboardAuth(kind="session", csrf_token="test-csrf", session_id="b" * 40)
        with app.test_client() as second:
            assert f'data-event-id="{event}"' not in _page(second).get_data(as_text=True)
        assert f'data-event-id="{event}"' in _page(first).get_data(as_text=True)
        assert _follow(first, event, action="unfollow").status_code == 303
        assert f'data-event-id="{event}"' not in _page(first).get_data(as_text=True)
        auth["value"] = DashboardAuth(kind="header")
        assert _page(first).status_code == 403
        assert _follow(first, event).status_code == 403
        monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "off")
        assert _page(first).status_code == 404


def test_tracking_merges_only_confirmed_aliases(setup_tracking):
    from db.event_core import merge_events
    from db.event_possible_same import init_event_possible_same_schema, upsert_possible_same

    app, database, _store, _auth = setup_tracking
    root = _event(database, "tracked-root", title="正式归并后的事件")
    child = _event(database, "tracked-child", title="原来关注的事件")
    peer = _event(database, "tracked-independent", title="另一条事件")
    with app.test_client() as client:
        assert _follow(client, child).status_code == 303
        assert _follow(client, peer).status_code == 303
        with database.get_connection() as conn:
            merge_events(conn, child, root, reason="confirmed identity", now=601)
            init_event_possible_same_schema(conn)
            upsert_possible_same(
                conn, root, peer, reason_codes=["test_relation"], evidence_fingerprint="a" * 64,
                actor="tracking-test", now=602,
            )
        rendered = _page(client).get_data(as_text=True)
        assert f'data-event-id="{root}"' in rendered and f'data-event-id="{peer}"' in rendered
        assert f'data-event-id="{child}"' not in rendered
        result = _follow(client, child, return_to="radar")
        assert result.status_code == 303 and root in urlsplit(result.location).query
        detail = client.get(result.location, base_url=BASE_URL)
        assert detail.status_code == 200
        assert 'name="action" value="unfollow"' in detail.get_data(as_text=True)
        assert _page(client).get_data(as_text=True).count(f'data-event-id="{root}"') == 1
        assert _follow(client, root, action="unfollow").status_code == 303
        assert f'data-event-id="{peer}"' in _page(client).get_data(as_text=True)
        assert f'data-event-id="{root}"' not in _page(client).get_data(as_text=True)


def test_tracking_requires_browser_login_and_disables_writes_when_off(setup_tracking, monkeypatch):
    app, database, store, auth = setup_tracking
    event = _event(database, "tracking-login")
    auth["value"] = None
    with app.test_client() as client:
        login = client.get(TRACKING, base_url=BASE_URL, headers={"Accept": "text/html"})
        target = urlsplit(login.location)
        assert login.status_code == 302 and target.path == "/dashboard/login"
        assert parse_qs(target.query) == {"next": [TRACKING]}
        denied = client.get(
            TRACKING, base_url=BASE_URL, headers={"Accept": "text/html", "X-API-Key": "invalid"},
        )
        assert denied.status_code == 401 and "no-store" in denied.headers["Cache-Control"]
        assert _follow(client, event).status_code == 401
        monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "off")
        assert _follow(client, event).status_code == 404
        assert not store.sets


@pytest.mark.parametrize("query", [
    "?unexpected=1",
    "?company=&company=",
    "?industry=%01x",
    "?industry=" + "a" * 256,
    "?company=invalid",
])
def test_tracking_rejects_invalid_filters(setup_tracking, query):
    app, _database, store, _auth = setup_tracking
    with app.test_client() as client:
        response = _page(client, query)
        assert response.status_code == 400 and "no-store" in response.headers["Cache-Control"]
        assert not store.sets


@pytest.mark.parametrize("override", [
    [("unexpected", "1")],
    [("event_id", "invalid"), ("event_id", "another")],
    [("event_id", "invalid")],
    [("action", "replace")],
    [("return_to", "https://redirect.example")],
    [("industry", "\x01x")],
])
def test_tracking_rejects_invalid_forms(setup_tracking, override):
    app, _database, store, _auth = setup_tracking
    override_names = {key for key, _value in override}
    form = {
        "event_id": str(UUID(int=1)), "csrf_token": "test-csrf",
        "action": "follow", "return_to": "tracking",
    }
    payload = MultiDict([(key, value) for key, value in form.items() if key not in override_names] + override)
    with app.test_client() as client:
        response = client.post(TRACKING + "/follow", base_url=BASE_URL, data=payload)
        assert response.status_code == 400 and "no-store" in response.headers["Cache-Control"]
        assert not store.sets


def test_tracking_capacity_preserves_current_follows(setup_tracking, monkeypatch):
    from services import event_workbench_tracking

    app, database, _store, _auth = setup_tracking
    first = _event(database, "tracking-capacity-first")
    second = _event(database, "tracking-capacity-second")
    monkeypatch.setattr(event_workbench_tracking, "MAX_FOLLOWS", 1)
    with app.test_client() as client:
        missing = _follow(client, str(UUID(int=1)))
        assert missing.status_code == 404 and "Set-Cookie" not in missing.headers
        assert _follow(client, first).status_code == 303
        assert _follow(client, first).status_code == 303
        limited = _follow(client, second)
        assert limited.status_code == 409 and "Set-Cookie" not in limited.headers
        assert f'data-event-id="{first}"' in _page(client).get_data(as_text=True)
        assert f'data-event-id="{second}"' not in _page(client).get_data(as_text=True)
        assert _follow(client, first, action="unfollow").status_code == 303
        assert _follow(client, second).status_code == 303


def test_tracking_invalid_browser_cookie_cannot_load_another_profile(setup_tracking):
    from routes.browser_auth import DashboardAuth

    app, database, _store, auth = setup_tracking
    event = _event(database, "tracking-cookie")
    host = urlsplit(BASE_URL).hostname
    with app.test_client() as client:
        assert _follow(client, event).status_code == 303
        cookie_name = "__Host-ai-filter-event-tracking"
        genuine = client.get_cookie(cookie_name, domain=host).value
        auth["value"] = DashboardAuth(kind="session", csrf_token="test-csrf", session_id="b" * 40)
        client.set_cookie(cookie_name, genuine + "invalid", domain=host)
        assert f'data-event-id="{event}"' not in _page(client).get_data(as_text=True)
        client.set_cookie(cookie_name, genuine, domain=host)
        assert f'data-event-id="{event}"' in _page(client).get_data(as_text=True)


def test_tracking_store_failure_keeps_radar_usable(setup_tracking, monkeypatch):
    from services import event_workbench_tracking

    app, database, store, _auth = setup_tracking
    event = _event(database, "tracking-store")
    with app.test_client() as client:
        assert _follow(client, event).status_code == 303
        monkeypatch.setattr(event_workbench_tracking, "redis_client", lambda: None)
        assert _page(client).status_code == 503
        write_failure = _follow(client, event, action="unfollow")
        assert write_failure.status_code == 503 and "Set-Cookie" not in write_failure.headers
        radar = client.get(
            f"/dashboard/events?event_id={event}&view=workbench", base_url=BASE_URL,
        )
        assert radar.status_code == 200 and TRACKING + "/follow" not in radar.get_data(as_text=True)
        monkeypatch.setattr(event_workbench_tracking, "redis_client", lambda: store)
        store.contention = event_workbench_tracking.MAX_UPDATE_ATTEMPTS
        assert _follow(client, event, action="unfollow").status_code == 503

        def failed_write():
            raise RedisError("write connection lost")

        monkeypatch.setattr(store, "pipeline", failed_write)
        assert _follow(client, event, action="unfollow").status_code == 503
        assert f'data-event-id="{event}"' in _page(client).get_data(as_text=True)

        def failed_read(*_args, **_kwargs):
            raise RedisError("read connection lost")

        monkeypatch.setattr(store, "zrevrange", failed_read)
        assert _page(client).status_code == 503


def test_tracking_identity_failure_keeps_radar_usable(setup_tracking, monkeypatch):
    from services import event_workbench_tracking

    app, database, _store, _auth = setup_tracking
    first = _event(database, "tracking-identity-first")
    second = _event(database, "tracking-identity-second")
    with app.test_client() as client:
        assert _follow(client, first).status_code == 303

        def broken_snapshot():
            raise sqlite3.OperationalError("unable to open tracking snapshot")

        monkeypatch.setattr(event_workbench_tracking, "get_read_only_connection", broken_snapshot)
        assert _page(client).status_code == 503
        assert _follow(client, second).status_code == 503
        radar = client.get(
            f"/dashboard/events?event_id={second}&view=workbench", base_url=BASE_URL,
        )
        assert radar.status_code == 200 and TRACKING + "/follow" not in radar.get_data(as_text=True)


def test_tracking_company_and_industry_filters_match_same_company(setup_tracking):
    app, database, _store, _auth = setup_tracking
    event = _event(database, "tracking-intersect")
    first, _ = _security(database, event, "600111", name="甲甲科技")
    second, _ = _security(database, event, "600112", name="乙乙材料")
    _evidence(database, event, "https://news.example/joint", "甲甲科技与乙乙材料签订协议")
    with database.get_connection() as conn:
        conn.execute("UPDATE securities SET industry = '' WHERE security_id = ?", (second,))
        conn.commit()
    with app.test_client() as client:
        assert _follow(client, event).status_code == 303
        matched = urlencode({"company": second, "industry": ":unknown"})
        disjoint = urlencode({"company": first, "industry": ":unknown"})
        assert f'data-event-id="{event}"' in _page(client, "?" + matched).get_data(as_text=True)
        assert f'data-event-id="{event}"' not in _page(client, "?" + disjoint).get_data(as_text=True)


def test_confirmed_merge_frees_capacity_for_an_independent_follow(setup_tracking, monkeypatch):
    from db.event_core import merge_events
    from services import event_workbench_tracking as tracking

    app, database, store, _auth = setup_tracking
    monkeypatch.setattr(tracking, "MAX_FOLLOWS", 2)
    root = _event(database, "capacity-merged-root")
    child = _event(database, "capacity-merged-child")
    new = _event(database, "capacity-independent")
    with app.test_client() as client:
        assert _follow(client, root).status_code == 303
        assert _follow(client, child).status_code == 303
        scores = next(iter(store.sets.values()))
        most_recent = max(scores[root], scores[child])
        with database.get_connection() as conn:
            merge_events(conn, child, root, reason="confirmed", now=800)
        assert _follow(client, new).status_code == 303
        assert set(scores) == {root, new}
        assert scores[root] == most_recent
        assert _page(client).get_data(as_text=True).count('data-event-id="') == 2


def test_relogin_restores_tracking_and_accepts_only_the_new_session_csrf(dashboard_browser, monkeypatch):
    import db.database as database
    from services import event_workbench_tracking

    client, _auth, _settings = dashboard_browser
    store = TrackingRedis()
    monkeypatch.setattr(event_workbench_tracking, "redis_client", lambda: store)
    monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "on")
    base = browser_auth_tests.BASE_URL
    event = _event(database, "tracking-relogin", title="甲甲科技项目公告")
    direct, _ = _security(database, event, "600121", name="甲甲科技")
    _evidence(database, event, "https://news.example/follow", "甲甲科技披露项目进展")
    assert browser_auth_tests._login(client, next_path=TRACKING).status_code == 303
    page = client.get(f"/dashboard/events?view=workbench&event_id={event}", base_url=base)
    assert page.status_code == 200 and 'name="action" value="follow"' in page.get_data(as_text=True)
    csrf = browser_auth_tests._csrf_from_login(page)
    form = {"event_id": event, "action": "follow", "csrf_token": csrf}
    assert client.post(TRACKING + "/follow", base_url=base, data=form).status_code == 303
    assert client.post("/dashboard/logout", base_url=base, data={"csrf_token": csrf}).status_code == 303
    assert client.get(TRACKING, base_url=base, headers={"Accept": "text/html"}).status_code == 302

    assert browser_auth_tests._login(client, next_path=TRACKING).status_code == 303
    reopened = client.get(TRACKING, base_url=base, query_string={"company": direct})
    assert reopened.status_code == 200 and f'data-event-id="{event}"' in reopened.get_data(as_text=True)
    form["action"] = "unfollow"
    assert client.post(TRACKING + "/follow", base_url=base, data=form).status_code == 403
    form["csrf_token"] = browser_auth_tests._csrf_from_login(reopened)
    assert client.post(TRACKING + "/follow", base_url=base, data=form).status_code == 303
    assert f'data-event-id="{event}"' not in client.get(TRACKING, base_url=base).get_data(as_text=True)
