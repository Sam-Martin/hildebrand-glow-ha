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
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.hildebrand_glow import coordinator as coord_mod
from custom_components.hildebrand_glow.api import UK_TZ, DailyReading

CLASSIFIER = "electricity.consumption"
ENTITY_ID = "sensor.smart_meter_electricity_consumption"


class FakeRecorder:
    def __init__(self, five_minute_sum: float | None):
        self.hourly: dict[datetime, float] = {}
        self.five_minute_sum = five_minute_sum

    # --- replacements for the functions coordinator.py imports ---
    def async_import_statistics(self, hass, metadata, stats):
        for row in stats:
            self.hourly[row["start"]] = row["sum"]

    def statistics_during_period(self, hass, start, end, ids, period, units, types):
        if period == "5minute":
            if self.five_minute_sum is None:
                return {}
            return {ENTITY_ID: [{"sum": self.five_minute_sum}]}
        rows = [{"start": s, "sum": v} for s, v in sorted(self.hourly.items()) if start <= s < end]
        return {ENTITY_ID: rows}

    def get_instance(self, hass):
        recorder = self

        class _Instance:
            async def async_add_executor_job(self, func, *args):
                return func(*args)

        return _Instance()


class FakeRegistry:
    def async_get_entity_id(self, domain, platform, unique_id):
        return ENTITY_ID


class FakeApi:
    """Serves one DailyReading per completed UK day; `days` maps date -> kWh."""

    def __init__(self, days: dict):
        self.days = days

    async def get_day_reading(self, resource_id, day):
        kwh = self.days.get(day)
        if kwh is None:
            return None
        start = datetime(day.year, day.month, day.day, tzinfo=UK_TZ).astimezone(timezone.utc)
        per_slot = kwh / 48
        intervals = [(start + timedelta(minutes=30 * i), per_slot) for i in range(48)]
        return DailyReading(day=day.isoformat(), value=kwh, intervals=intervals)


@pytest.fixture
def setup(monkeypatch):
    def _make(days: dict, five_minute_sum: float | None):
        recorder = FakeRecorder(five_minute_sum)
        monkeypatch.setattr(coord_mod, "async_import_statistics", recorder.async_import_statistics)
        monkeypatch.setattr(coord_mod, "statistics_during_period", recorder.statistics_during_period)
        monkeypatch.setattr(coord_mod, "get_instance", recorder.get_instance)
        monkeypatch.setattr(coord_mod.er, "async_get", lambda hass: FakeRegistry())
        api = FakeApi(days)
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

    api.days[yesterday] = 7.25  # yesterday's data arrives
    _sync(coordinator, recheck=False, latest=DailyReading(day=yesterday.isoformat(), value=7.25, intervals=[]))

    assert _cumulative(coordinator) == pytest.approx(before + 7.25)

    _sync(coordinator)  # and the next hourly recheck does not add it again
    assert _cumulative(coordinator) == pytest.approx(before + 7.25)


def test_first_import_starts_from_recorder_total_when_no_history(setup):
    today = _today()
    days = {today - timedelta(days=1): 5.0}
    coordinator, recorder, _ = setup(days, five_minute_sum=None)

    _sync(coordinator)

    # No prior statistics at all: the running total is just the one day.
    assert _cumulative(coordinator) == pytest.approx(5.0)
    hourly_sums = [v for _, v in sorted(recorder.hourly.items())]
    assert hourly_sums == sorted(hourly_sums), "hourly statistics sum must never decrease"


def test_upgrade_from_store_without_last_running_settles_after_one_sync(setup):
    """An install that ran the old code has a stored cumulative but no
    last_running. The first sync after upgrading may apply one correction;
    after that, rechecks must leave the value alone."""
    today = _today()
    days = {today - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    coordinator, _, _ = setup(days, five_minute_sum=4.55)
    coordinator._cumulative = {CLASSIFIER: {"day": None, "cumulative": 24.005}}

    _sync(coordinator)
    settled = _cumulative(coordinator)
    for _ in range(5):
        _sync(coordinator)

    assert _cumulative(coordinator) == pytest.approx(settled)
