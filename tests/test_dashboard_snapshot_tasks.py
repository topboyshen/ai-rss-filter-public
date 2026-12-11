import sqlite3

import pytest


def test_hourly_quality_reuse_preserves_each_reading_refresh(monkeypatch, tmp_path):
    from services import dashboard_snapshots as snapshots, webhook_queue

    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "release-one")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "14400")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(tmp_path / "cards"))
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    from db import database

    database.init_db()
    contract = ("score:v1", "mapping:v1")
    monkeypatch.setattr(snapshots, "_current_model_quality_contract", lambda: contract)
    rendered = []

    def render(card):
        rendered.append(card)
        return snapshots._RenderedCard(f"<p>{card}</p>", snapshots._utc_now(), *contract)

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
        for card in rendered[:3]:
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
