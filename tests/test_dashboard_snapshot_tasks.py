import sqlite3

import pytest


def _public_quality_payload(contract):
    return {
        "overview": {
            "available": False, "hours": 24, "strategy_version": contract[0],
            "observed_at": None, "transport_attempts": None,
            "transport_succeeded": None, "transport_failed": None,
            "validation_attempts": None, "final_paths": {},
        },
        "explanation_quality": {
            "status": "not_evaluated", "label": "尚未评估",
            "note": "公开页未接入人工核对结果。",
        },
        "score_backtest": {
            "strategy_version": contract[0], "mapping_version": contract[1],
        },
        "mapping_validation": {
            "strategy_version": contract[0], "mapping_version": contract[1],
        },
    }


def _quality_snapshot_env(monkeypatch, tmp_path, contract):
    from services import dashboard_snapshots as snapshots
    from services import public_quality as pq

    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "release-one")
    monkeypatch.setenv("AI_FILTER_REVISION", "rev-one")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "14400")
    directory = tmp_path / "cards"
    database = tmp_path / "cache.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE observations (value TEXT)")
    monkeypatch.setattr(snapshots, "_current_model_quality_contract", lambda: contract)
    clock = ["2026-12-11T08:00:00Z"]
    monkeypatch.setattr(snapshots, "_utc_now", lambda: clock[0])
    monkeypatch.setattr(
        pq, "_clock",
        lambda: snapshots._parse_timestamp(clock[0], "now").timestamp(),
    )
    return snapshots, pq, directory, database, clock


def test_hourly_quality_reuse_preserves_each_reading_refresh(monkeypatch, tmp_path):
    from home_contract_fixture import VALID_URL, projection_sources
    from services import dashboard_snapshots as snapshots, home_snapshots, webhook_queue

    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "release-one")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "14400")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(tmp_path / "cards"))
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setattr("services.ingestion_status.read_refresh_coverage", lambda: ("complete", ""))
    sources = {card: source for card, source, _ in projection_sources(VALID_URL).values()}
    from db import database

    database.init_db()
    contract = ("score:v1", "mapping:v1")
    monkeypatch.setattr(snapshots, "_current_model_quality_contract", lambda: contract)
    rendered = []

    def render(card):
        rendered.append(card)
        return snapshots._RenderedCard(
            None if card == "realtime" else f"<p>{card}</p>", snapshots._utc_now(), *contract,
            home_source=sources.get(card),
            public_quality=_public_quality_payload(contract) if card == "model_quality" else None,
        )

    monkeypatch.setattr(snapshots, "_render_card", render)
    full = {"task_type": "dashboard_snapshot_refresh", "snapshot_version": 1}
    live = {"task_type": "dashboard_realtime_refresh", "snapshot_version": 1}
    path = tmp_path / "cards" / "model_quality.json"
    for index, (clock, task) in enumerate([
        ("08:00:00", full), ("08:00:30", live), ("08:30:00", full),
        ("08:59:59", full), ("09:00:00", full),
    ]):
        now = f"2026-12-11T{clock}Z"
        monkeypatch.setattr(snapshots, "_utc_now", lambda: now)
        rendered.clear()
        assert webhook_queue._execute_spooled_task(task) is True
        assert rendered[:3] == ["briefing", "realtime", "event_radar"]
        news = home_snapshots.read_home_module_snapshot("news")
        assert news["module_payload"]["generated_at"] == now
        assert not (path.parent / "realtime.json").exists()
        for card in ("briefing", "event_radar"):
            assert snapshots.read_dashboard_snapshot(card)["generated_at"] == now
        if index in (0, 4):
            assert rendered[3:] == ["model_quality"]
            assert snapshots.read_dashboard_snapshot("model_quality")["generated_at"] == now
            original = path.read_bytes()
        else:
            assert len(rendered) == 3
            assert path.read_bytes() == original


@pytest.mark.parametrize("change", [
    "feedback", "score", "mapping", "release", "corrupt", "missing", "future", "short_max_age",
])
def test_quality_rebuilds_inside_refresh_window_when_required(monkeypatch, tmp_path, change):
    from services import dashboard_snapshots as snapshots

    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "release-one")
    directory = tmp_path / "cards"
    database = tmp_path / "cache.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE observations (value TEXT)")
    paths = {"snapshot_dir": directory, "db_path": database}
    contract = ("score:v1", "mapping:v1")
    monkeypatch.setattr(snapshots, "_current_model_quality_contract", lambda: contract)
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-11T08:00:00Z")
    snapshots.write_dashboard_snapshot(
        "model_quality", "<p>old</p>", strategy_version=contract[0],
        mapping_version=contract[1], data_version="1", **paths,
    )
    path = directory / "model_quality.json"
    now = "2026-12-11T08:10:00Z"
    if change == "feedback":
        with snapshots.model_quality_feedback_invalidation(**paths) as marker:
            marker.keep_invalidated()
    elif change == "score":
        contract = ("score:v2", contract[1])
    elif change == "mapping":
        contract = (contract[0], "mapping:v2")
    elif change == "release":
        monkeypatch.setenv("AI_FILTER_VERSION", "release-two")
    elif change == "corrupt":
        path.write_bytes(path.read_bytes().replace(b"old", b"bad"))
    elif change == "missing":
        path.unlink()
    elif change == "future":
        now = "2026-12-11T07:59:59Z"
    elif change == "short_max_age":
        monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "1200")
    monkeypatch.setattr(snapshots, "_utc_now", lambda: now)
    monkeypatch.setattr(snapshots, "_render_model_quality_card",
                        lambda: snapshots._RenderedCard("<p>rebuilt</p>", now, *contract))
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    published = snapshots.read_dashboard_snapshot("model_quality", expected_contract=contract, **paths)
    assert published["html"] == "<p>rebuilt</p>"
    assert published["generated_at"] == now


def test_dashboard_snapshot_task_requires_all_four_cards(monkeypatch):
    from services import webhook_queue
    import services.dashboard_snapshots as snapshots

    monkeypatch.setattr(
        snapshots,
        "build_all_dashboard_snapshots",
        lambda: {
            "ok": ["briefing", "realtime", "event_radar", "model_quality"],
            "failed": [],
        },
    )
    task = {"task_type": "dashboard_snapshot_refresh", "snapshot_version": 1}
    assert webhook_queue._execute_spooled_task(task) is True

    monkeypatch.setattr(
        snapshots,
        "build_all_dashboard_snapshots",
        lambda: {
            "ok": ["briefing", "realtime", "event_radar"],
            "failed": ["model_quality"],
        },
    )
    assert webhook_queue._execute_spooled_task(task) is False

    monkeypatch.setattr(
        snapshots,
        "build_all_dashboard_snapshots",
        lambda: {
            "ok": ["briefing", "realtime", "event_radar"],
            "failed": [],
            "deferred": ["model_quality"],
        },
    )
    assert (
        webhook_queue._execute_spooled_task(task)
        == webhook_queue._DASHBOARD_SNAPSHOT_INPUTS_CHANGED
    )


def test_build_all_classifies_superseded_cards_as_deferred(
    monkeypatch, tmp_path
):
    import services.dashboard_snapshots as snapshots

    monkeypatch.setenv("AI_FILTER_ROLE", "worker")

    def build_one(card, *_args, **_kwargs):
        if card == "model_quality":
            raise snapshots.DashboardSnapshotSupersededError("inputs changed")

    monkeypatch.setattr(snapshots, "_build_one_dashboard_snapshot", build_one)
    result = snapshots.build_all_dashboard_snapshots(
        snapshot_dir=tmp_path / "snapshots", db_path=tmp_path / "cache.db"
    )

    assert result["ok"] == ["briefing", "realtime", "event_radar"]
    assert result["failed"] == []
    assert result["deferred"] == ["model_quality"]
    assert "DashboardSnapshotSupersededError" in result["errors"]["model_quality"]


@pytest.mark.parametrize("drift", ["data_version", "live_contract", "invalidation"])
def test_model_quality_live_drift_is_superseded(monkeypatch, tmp_path, drift):
    import services.dashboard_snapshots as snapshots

    directory = tmp_path / drift / "snapshots"
    database = tmp_path / drift / "cache.db"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE observations (value TEXT NOT NULL)")

    if drift == "live_contract":
        contracts = iter(
            [("score:v1", "asset-map:v1"), ("score:v2", "asset-map:v1")]
        )
        monkeypatch.setattr(
            snapshots, "_current_model_quality_contract", lambda: next(contracts)
        )
    else:
        monkeypatch.setattr(
            snapshots,
            "_current_model_quality_contract",
            lambda: ("score:v1", "asset-map:v1"),
        )

    def render_with_drift(card):
        assert card == "model_quality"
        if drift == "data_version":
            with sqlite3.connect(database) as writer:
                writer.execute("INSERT INTO observations (value) VALUES ('changed')")
        elif drift == "invalidation":
            with snapshots.model_quality_feedback_invalidation(
                snapshot_dir=directory, db_path=database
            ) as invalidation:
                invalidation.keep_invalidated()
        return snapshots._RenderedCard(
            html="<section>quality</section>",
            generated_at="2000-01-01T01:00:00Z",
            strategy_version="score:v1",
            mapping_version="asset-map:v1",
        )

    monkeypatch.setattr(snapshots, "_render_card", render_with_drift)
    with pytest.raises(snapshots.DashboardSnapshotSupersededError):
        snapshots._build_one_dashboard_snapshot(
            "model_quality", snapshot_dir=directory, db_path=database
        )


def test_stable_computed_contract_mismatch_remains_hard_failure(
    monkeypatch, tmp_path
):
    import services.dashboard_snapshots as snapshots

    directory = tmp_path / "snapshots"
    database = tmp_path / "cache.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE observations (value TEXT NOT NULL)")
    monkeypatch.setattr(
        snapshots,
        "_current_model_quality_contract",
        lambda: ("score:v1", "asset-map:v1"),
    )
    monkeypatch.setattr(
        snapshots,
        "_render_card",
        lambda _card: snapshots._RenderedCard(
            html="<section>wrong contract</section>",
            generated_at="2000-01-01T01:00:00Z",
            strategy_version="score:v2",
            mapping_version="asset-map:v1",
        ),
    )

    with pytest.raises(
        snapshots.DashboardSnapshotBuildError, match="does not match"
    ) as raised:
        snapshots._build_one_dashboard_snapshot(
            "model_quality", snapshot_dir=directory, db_path=database
        )
    assert not isinstance(raised.value, snapshots.DashboardSnapshotSupersededError)


def test_successful_refresh_queues_snapshot_after_refresh(monkeypatch):
    from services import webhook_queue
    import services.refresh as refresh

    submitted = []
    monkeypatch.setattr(refresh, "run_refresh_command", lambda: True)
    monkeypatch.setattr(
        webhook_queue,
        "submit_background_task",
        lambda task: submitted.append(task) or "stored",
    )

    assert webhook_queue._execute_spooled_task({"task_type": "refresh"}) is True
    assert len(submitted) == 1
    assert submitted[0]["task_type"] == "dashboard_snapshot_refresh"
    assert submitted[0]["snapshot_version"] == 1
    assert isinstance(submitted[0]["request_window"], int)


def test_dashboard_snapshot_tasks_coalesce_in_durable_spool(
    monkeypatch, tmp_path
):
    from services import webhook_queue

    monkeypatch.setattr(webhook_queue, "_webhook_spool_dir", tmp_path / "spool")
    monkeypatch.setattr(webhook_queue, "_webhook_spool_max_tasks", 8)
    if not hasattr(webhook_queue.os, "fchmod"):
        monkeypatch.setattr(
            webhook_queue.os, "fchmod", lambda *_args: None, raising=False
        )

    first = {
        "task_type": "dashboard_snapshot_refresh",
        "snapshot_version": 1,
        "request_window": 1,
    }
    second = {**first, "request_window": 2}
    assert webhook_queue._persist_webhook_task(first) == "stored"
    assert webhook_queue._persist_webhook_task(second) == "duplicate"


def test_snapshot_successor_is_bounded(monkeypatch, tmp_path):
    from services import webhook_queue

    monkeypatch.setattr(webhook_queue, "_webhook_spool_dir", tmp_path / "spool")
    monkeypatch.setattr(webhook_queue, "_webhook_spool_max_tasks", 8)
    if not hasattr(webhook_queue.os, "fchmod"):
        monkeypatch.setattr(
            webhook_queue.os, "fchmod", lambda *_args: None, raising=False
        )

    first = {
        "task_type": "dashboard_snapshot_refresh",
        "snapshot_version": 1,
        "invalidation_token": "first",
    }
    second = {**first, "invalidation_token": "second"}
    third = {**first, "invalidation_token": "third"}
    assert webhook_queue._persist_webhook_task(first) == "stored"
    claimed_path, claimed = webhook_queue._claim_next_spooled_task()
    assert claimed_path is not None
    assert claimed["task"]["invalidation_token"] == "first"

    assert webhook_queue._persist_webhook_task(second) == "stored"
    assert webhook_queue._persist_webhook_task(third) == "duplicate"
    directory = webhook_queue.Path(webhook_queue._webhook_spool_dir)
    assert len(webhook_queue._inflight_paths_unlocked(directory)) == 1
    assert len(webhook_queue._pending_paths_unlocked(directory)) == 1

    second_path, second_claim = webhook_queue._claim_next_spooled_task()
    assert second_path is not None
    assert second_claim["task"]["invalidation_token"] == "second"
    assert webhook_queue._persist_webhook_task(third) == "duplicate"
    assert len(webhook_queue._inflight_paths_unlocked(directory)) == 2
    assert len(webhook_queue._pending_paths_unlocked(directory)) == 0

    assert webhook_queue._defer_spooled_task_without_attempt(
        claimed_path,
        claimed["digest"],
        claimed["owner"],
        webhook_queue._DASHBOARD_SNAPSHOT_INPUTS_CHANGED,
    )
    assert len(webhook_queue._inflight_paths_unlocked(directory)) == 1
    assert len(webhook_queue._pending_paths_unlocked(directory)) == 1
    assert webhook_queue._persist_webhook_task(third) == "duplicate"


def test_quality_reuse_requires_valid_twin_public_artifact(monkeypatch, tmp_path):
    contract = ("score:v1", "mapping:v1")
    snapshots, pq, directory, database, clock = _quality_snapshot_env(
        monkeypatch, tmp_path, contract
    )
    paths = {"snapshot_dir": directory, "db_path": database}
    rendered = []
    def render(card):
        rendered.append(card)
        return snapshots._RenderedCard(
            "<p>fresh</p>", snapshots._utc_now(), *contract,
            public_quality=_public_quality_payload(contract),
        )
    monkeypatch.setattr(snapshots, "_render_card", render)

    # 1. Recent HTML without any public JSON must not be reused.
    snapshots.write_dashboard_snapshot(
        "model_quality", "<p>html-only</p>",
        generated_at=clock[0], strategy_version=contract[0],
        mapping_version=contract[1], data_version="1", **paths,
    )
    clock[0] = "2026-12-11T08:00:30Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]
    html = snapshots.read_dashboard_snapshot("model_quality", expected_contract=contract, **paths)
    assert html["html"] == "<p>fresh</p>" and html["generated_at"] == clock[0]
    json_dir = pq.public_quality_dir(db_path=database)
    twin = pq.read_public_quality(
        directory=json_dir, expected_release_version="release-one",
        expected_revision="rev-one",
    )
    assert twin["status"] == 200 and twin["body"]["generated_at"] == clock[0]

    # 2. Both artifacts valid and matching: keep reusing without a render.
    rendered.clear()
    clock[0] = "2026-12-11T08:01:00Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == []
    assert snapshots.read_dashboard_snapshot(
        "model_quality", expected_contract=contract, **paths
    )["generated_at"] == "2026-12-11T08:00:30Z"

    # 3. A valid but older public JSON is not the twin of newer HTML: repair.
    clock[0] = "2026-12-11T08:02:00Z"
    snapshots.write_dashboard_snapshot(
        "model_quality", "<p>newer-html-only</p>",
        generated_at="2026-12-11T08:02:00Z", strategy_version=contract[0],
        mapping_version=contract[1], data_version="1", **paths,
    )
    clock[0] = "2026-12-11T08:02:30Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]
    twin = pq.read_public_quality(
        directory=json_dir, expected_release_version="release-one",
        expected_revision="rev-one",
    )
    assert twin["body"]["generated_at"] == clock[0]

    # 4. A matching artifact for a different revision is not reusable.
    rendered.clear()
    monkeypatch.setenv("AI_FILTER_REVISION", "rev-two")
    clock[0] = "2026-12-11T08:03:00Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]
    twin = pq.read_public_quality(
        directory=json_dir, expected_release_version="release-one",
        expected_revision="rev-two",
    )
    assert twin["status"] == 200 and twin["body"]["generated_at"] == clock[0]

    # 5. A corrupt JSON artifact forces repair, and invalidated public state
    # blocks reuse even when only its own marker is present.
    rendered.clear()
    target = json_dir / pq.PUBLIC_QUALITY_FILENAME
    target.write_bytes(b"{broken")
    clock[0] = "2026-12-11T08:04:00Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]
    rendered.clear()
    pq.write_invalidation_marker(json_dir, b'{"token":"x"}')
    clock[0] = "2026-12-11T08:05:00Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]
    assert pq.read_invalidation_marker(json_dir) is None


def test_quality_json_publish_failure_immediate_retry_repairs_both(monkeypatch, tmp_path):
    contract = ("score:v1", "mapping:v1")
    snapshots, pq, directory, database, clock = _quality_snapshot_env(
        monkeypatch, tmp_path, contract
    )
    paths = {"snapshot_dir": directory, "db_path": database}
    rendered = []
    def render(card):
        rendered.append(card)
        return snapshots._RenderedCard(
            "<p>repaired</p>", snapshots._utc_now(), *contract,
            public_quality=_public_quality_payload(contract),
        )
    monkeypatch.setattr(snapshots, "_render_card", render)
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert rendered == ["model_quality"]

    # First step of the next publication succeeds, the public JSON write fails.
    clock[0] = "2026-12-11T09:00:00Z"
    real_write = pq.write_public_quality_snapshot
    def fail_write(*args, **kwargs):
        raise RuntimeError("injected public JSON failure")
    monkeypatch.setattr(pq, "write_public_quality_snapshot", fail_write)
    with pytest.raises(RuntimeError, match="injected public JSON failure"):
        snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert len(rendered) == 2
    html_only = snapshots.read_dashboard_snapshot(
        "model_quality", expected_contract=contract, **paths
    )
    assert html_only["html"] == "<p>repaired</p>"
    assert html_only["generated_at"] == "2026-12-11T09:00:00Z"
    json_dir = pq.public_quality_dir(db_path=database)
    old_json = pq.read_public_quality(
        directory=json_dir, expected_release_version="release-one",
        expected_revision="rev-one",
    )
    assert old_json["body"]["generated_at"] == "2026-12-11T08:00:00Z"

    # Immediate retry must render again rather than reuse the newer HTML.
    monkeypatch.setattr(pq, "write_public_quality_snapshot", real_write)
    clock[0] = "2026-12-11T09:00:01Z"
    snapshots._build_one_dashboard_snapshot("model_quality", **paths)
    assert len(rendered) == 3
    html = snapshots.read_dashboard_snapshot(
        "model_quality", expected_contract=contract, **paths
    )
    twin = pq.read_public_quality(
        directory=json_dir, expected_release_version="release-one",
        expected_revision="rev-one",
    )
    assert html["generated_at"] == "2026-12-11T09:00:01Z"
    assert twin["status"] == 200 and twin["body"]["generated_at"] == "2026-12-11T09:00:01Z"
    assert twin["body"]["published_at"] == html["published_at"]
