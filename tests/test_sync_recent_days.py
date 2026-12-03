"""Tests for GlowmarktDataUpdateCoordinator._sync_recent_days.

These cover how the consumption sensor's value (the persisted "cumulative"
that a total_increasing sensor reports) moves when days of half-hourly data
are imported into the long-term statistics.

FakeRecorder models the one behaviour that matters here: async_import_statistics
rewrites *hourly* statistics, while the *5-minute* statistics are compiled by
Home Assistant from the sensor's own state and are not touched by the import.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from custom_components.hildebrand_glow import coordinator as coord_mod
from custom_components.hildebrand_glow.api import UK_TZ, DailyReading
from fakes import FakeApi, FakeRecorder, FakeRegistry

CLASSIFIER = "electricity.consumption"


@pytest.fixture
def setup(monkeypatch):
    def _make(days: dict, five_minute_sum: float | None):
        recorder = FakeRecorder(five_minute_sum)
        monkeypatch.setattr(coord_mod, "async_import_statistics", recorder.async_import_statistics)
        monkeypatch.setattr(coord_mod, "statistics_during_period", recorder.statistics_during_period)
        monkeypatch.setattr(coord_mod, "get_instance", recorder.get_instance)
        monkeypatch.setattr(coord_mod.er, "async_get", lambda hass: FakeRegistry())
        api = FakeApi({CLASSIFIER: "res1"})
        api.days[CLASSIFIER] = days
        coordinator = coord_mod.GlowmarktDataUpdateCoordinator(
            hass=object(), api_client=api, tariff_config={}, entry_id="entry1"
        )
        coordinator._resources = {CLASSIFIER: {"resource_id": "res1"}}
        return coordinator, recorder, api

    return _make


def _today():
    return datetime.now(UK_TZ).date()


def _cumulative(coordinator) -> float:
    return coordinator._cumulative[CLASSIFIER]["cumulative"]


def _sync(coordinator, recheck=True, latest=None):
    asyncio.run(coordinator._sync_recent_days(CLASSIFIER, recheck, latest))


def test_hourly_recheck_with_no_new_data_leaves_sensor_unchanged(setup):
    """Regression: each hourly recheck re-imports days already imported. The
    sensor must not move, even though the 5-minute statistics sum (which the
    import never rewrites) differs from the imported running total. Before the
    fix this walked the sensor by the same gap every hour (seen live: -19.455
    kWh per hour down to -233 kWh)."""
    today = _today()
    days = {today - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    coordinator, recorder, _ = setup(days, five_minute_sum=4.55)

    _sync(coordinator)
    _sync(coordinator)  # the first sync reports 0 until the compiler has seen the sensor
    after_first = _cumulative(coordinator)

    for _ in range(12):  # twelve hourly rechecks, nothing new from the API
        _sync(coordinator)

    assert _cumulative(coordinator) == pytest.approx(after_first)


def test_sensor_never_goes_negative_over_a_day_of_rechecks(setup):
    today = _today()
    days = {today - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    coordinator, _, _ = setup(days, five_minute_sum=24.005)

    for _ in range(24):
        _sync(coordinator)
        assert _cumulative(coordinator) >= 0


def test_new_day_moves_sensor_by_exactly_that_days_usage(setup):
    today = _today()
    yesterday = today - timedelta(days=1)
    days = {today - timedelta(days=n): 10.0 for n in (3, 2)}  # yesterday not available yet
    coordinator, _, api = setup(days, five_minute_sum=0.0)

    _sync(coordinator)
    _sync(coordinator)  # a recheck in between changes nothing
    before = _cumulative(coordinator)

    api.days[CLASSIFIER][yesterday] = 7.25  # yesterday's data arrives
    _sync(coordinator, recheck=False, latest=DailyReading(day=yesterday.isoformat(), value=7.25, intervals=[]))

    assert _cumulative(coordinator) == pytest.approx(before + 7.25)

    _sync(coordinator)  # and the next hourly recheck does not add it again
    assert _cumulative(coordinator) == pytest.approx(before + 7.25)


def test_first_import_starts_from_recorder_total_when_no_history(setup):
    today = _today()
    days = {today - timedelta(days=1): 5.0}
    coordinator, recorder, _ = setup(days, five_minute_sum=None)

    _sync(coordinator)

    # No prior statistics at all: the imported running total is just the one day,
    # and the sensor waits at 0 until the compiler has recorded it.
    hourly_sums = [v for _, v in sorted(recorder.hourly["sensor.smart_meter_electricity_consumption"].items())]
    assert hourly_sums[-1] == pytest.approx(5.0)
    assert _cumulative(coordinator) == 0.0
    assert hourly_sums == sorted(hourly_sums), "hourly statistics sum must never decrease"


def test_upgrade_from_previous_version_store_settles_after_one_sync(setup):
    """An install that ran the old code has a stored cumulative from it. The
    first sync after upgrading may apply one correction; after that, rechecks
    must leave the value alone."""
    today = _today()
    days = {today - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    coordinator, _, _ = setup(days, five_minute_sum=4.55)
    coordinator._cumulative = {CLASSIFIER: {"day": None, "cumulative": 24.005}}

    _sync(coordinator)
    settled = _cumulative(coordinator)
    for _ in range(5):
        _sync(coordinator)

    assert _cumulative(coordinator) == pytest.approx(settled)


def test_missing_day_is_held_flat_then_filled_in_without_double_counting(setup):
    """A gap (e.g. a day Glowmarkt hasn't processed, or a 'Server disconnected')
    is held flat; when it arrives later the total rises by exactly that day."""
    today = _today()
    gap = today - timedelta(days=2)
    days = {today - timedelta(days=3): 10.0, today - timedelta(days=1): 10.0}
    coordinator, recorder, api = setup(days, five_minute_sum=0.0)

    _sync(coordinator)
    _sync(coordinator)  # the first sync reports 0 until the compiler has seen the sensor
    before = _cumulative(coordinator)
    sums = [v for _, v in sorted(recorder.hourly["sensor.smart_meter_electricity_consumption"].items())]
    assert sums == sorted(sums)

    api.days[CLASSIFIER][gap] = 6.0
    _sync(coordinator)
    assert _cumulative(coordinator) == pytest.approx(before + 6.0)
    _sync(coordinator)
    assert _cumulative(coordinator) == pytest.approx(before + 6.0)


def test_days_before_the_window_with_no_data_are_skipped(setup):
    today = _today()
    days = {today - timedelta(days=1): 3.0}  # nothing for the 13 days before
    coordinator, _, _ = setup(days, five_minute_sum=None)
    _sync(coordinator)
    assert list(coordinator._cumulative[f"{CLASSIFIER}_days"]) == [(today - timedelta(days=1)).isoformat()]


def test_bookkeeping_for_days_older_than_the_window_is_pruned(setup):
    today = _today()
    days = {today - timedelta(days=1): 3.0}
    coordinator, _, _ = setup(days, five_minute_sum=None)
    stale = (today - timedelta(days=40)).isoformat()
    coordinator._cumulative = {f"{CLASSIFIER}_days": {stale: {"start": 0.0, "end": 1.0}}}
    _sync(coordinator)
    assert stale not in coordinator._cumulative[f"{CLASSIFIER}_days"]
