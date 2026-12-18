from scripts import simulate_archive_separation as sim


def test_separated_tombstones_fit_2gib_for_365_days_at_peak_rate():
    report = sim.simulate(daily_rows=4000)
    day365 = report["horizons"]["365"]
    assert day365["rows"] == 1_460_000
    assert day365["tombstone_fits_2gib"] is True
    assert day365["tombstone_pct_of_2gib"] < 50
    assert day365["monolithic_fits_2gib"] is False
    assert report["monolithic_days_to_2gib"] < 90
    assert report["days_to_tombstone_catalog_2gib"] > 1000


def test_current_rate_and_all_horizons_present():
    report = sim.simulate(daily_rows=1500)
    assert set(report["horizons"]) == {"90", "180", "365"}
    for day in report["horizons"].values():
        assert day["tombstone_fits_2gib"] is True
        assert day["total_separated_bytes"] > day["body_shard_bytes"] > 0
