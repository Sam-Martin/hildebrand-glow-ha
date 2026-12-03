"""Tests for the coordinator's polling (_async_update_data), cost maths, and
one-time history backfill."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from conftest import UpdateFailed, run
from custom_components.hildebrand_glow import coordinator as coord_mod
from custom_components.hildebrand_glow.api import UK_TZ, GlowmarktApiError, GlowmarktAuthError
from fakes import FakeApi, FakeRecorder, FakeRegistry, day_reading, entity_id_for

TARIFF = {"electricity_rate": 0.25, "electricity_standing_charge": 0.5, "gas_rate": 0.07, "gas_standing_charge": 0.3}
ELEC, GAS = "electricity.consumption", "gas.consumption"


class FakeHass:
    def __init__(self):
        self.tasks = []

    def async_create_task(self, coro, name=None):
        self.tasks.append(coro)


@pytest.fixture
def make(monkeypatch):
    def _make(registered=True, five_minute_sum=None):
        recorder = FakeRecorder(five_minute_sum)
        monkeypatch.setattr(coord_mod, "async_import_statistics", recorder.async_import_statistics)
        monkeypatch.setattr(coord_mod, "statistics_during_period", recorder.statistics_during_period)
        monkeypatch.setattr(coord_mod, "get_instance", recorder.get_instance)
        registry = FakeRegistry(registered)
        monkeypatch.setattr(coord_mod.er, "async_get", lambda hass: registry)
        hass, api = FakeHass(), FakeApi()
        coordinator = coord_mod.GlowmarktDataUpdateCoordinator(hass=hass, api_client=api, tariff_config=dict(TARIFF), entry_id="entry1")
        return coordinator, api, recorder, hass, registry

    return _make


def _close_tasks(hass):
    for task in hass.tasks:
        task.close()
    hass.tasks.clear()


def _yesterday():
    return datetime.now(UK_TZ).date() - timedelta(days=1)


# --- polling and costs -------------------------------------------------------

def test_update_reports_readings_and_costs(make):
    coordinator, api, _, hass, _ = make()
    y = _yesterday()
    api.latest[ELEC] = day_reading(y, 10.0)
    api.latest[GAS] = day_reading(y, 20.0)
    api.latest["electricity.consumption.cost"] = day_reading(y, 250.0)
    api.days[ELEC][y] = 10.0
    api.days[GAS][y] = 20.0

    data = run(coordinator._async_update_data())
    _close_tasks(hass)

    assert data["readings"][ELEC] == 10.0
    assert data["costs"]["electricity"] == pytest.approx(10 * 0.25 + 0.5)
    assert data["costs"]["gas"] == pytest.approx(20 * 0.07 + 0.3)
    assert data["costs"]["total"] == pytest.approx(3.0 + 1.7)
    assert data["costs"]["standing_charges_total"] == pytest.approx(0.8)
    # Imported into the hourly statistics straight away; the sensor itself reports
    # 0 until Home Assistant's compiler has recorded it (see test_dashboard_accounting).
    assert data["cumulative_readings"] == {ELEC: 0.0, GAS: 0.0}


def test_update_keeps_last_good_reading_when_api_returns_none(make):
    coordinator, api, _, hass, _ = make()
    api.latest[ELEC] = day_reading(_yesterday(), 10.0)
    run(coordinator._async_update_data())
    api.latest[ELEC] = None
    data = run(coordinator._async_update_data())
    _close_tasks(hass)
    assert data["readings"][ELEC] == 10.0


def test_update_without_any_readings_has_zero_total_and_no_per_fuel_cost(make):
    coordinator, api, _, hass, _ = make()
    data = run(coordinator._async_update_data())
    _close_tasks(hass)
    assert "electricity" not in data["costs"] and "gas" not in data["costs"]
    assert data["costs"]["total"] == 0
    assert data["cumulative_readings"] == {ELEC: None, GAS: None}


def test_cost_falls_back_to_zero_tariff_when_tariff_missing(make):
    coordinator, api, _, hass, _ = make()
    coordinator.update_tariff_config({})
    api.latest[ELEC] = day_reading(_yesterday(), 10.0)
    data = run(coordinator._async_update_data())
    _close_tasks(hass)
    assert data["costs"]["electricity"] == 0


@pytest.mark.parametrize("error, message", [
    (GlowmarktAuthError("bad password"), "Authentication error"),
    (GlowmarktApiError("down"), "API error"),
])
def test_update_raises_update_failed_on_api_errors(make, error, message):
    coordinator, api, _, hass, _ = make()
    api.raise_on_readings = error
    with pytest.raises(UpdateFailed, match=message):
        run(coordinator._async_update_data())
    _close_tasks(hass)


def test_resources_discovered_once_and_backfill_scheduled_once(make):
    coordinator, api, _, hass, _ = make()
    calls = []
    original = api.discover_resources

    async def counting():
        calls.append(1)
        return await original()

    api.discover_resources = counting
    run(coordinator._async_update_data())
    run(coordinator._async_update_data())
    assert len(calls) == 1
    assert len(hass.tasks) == 1
    assert set(coordinator.resources) == set(api.resources)
    _close_tasks(hass)


def test_recheck_happens_at_most_hourly(make, monkeypatch):
    coordinator, api, _, hass, _ = make()
    seen = []

    async def spy(classifier, recheck, latest):
        seen.append(recheck)

    monkeypatch.setattr(coordinator, "_sync_recent_days", spy)
    run(coordinator._async_update_data())
    run(coordinator._async_update_data())
    coordinator._last_recent_check -= timedelta(hours=1, minutes=1)
    run(coordinator._async_update_data())
    _close_tasks(hass)
    assert seen == [True, True, False, False, True, True]  # two classifiers per poll


def test_clear_daily_cache(make):
    coordinator, api, _, hass, _ = make()
    api.latest[ELEC] = day_reading(_yesterday(), 10.0)
    run(coordinator._async_update_data())
    coordinator.clear_daily_cache()
    api.latest[ELEC] = None
    data = run(coordinator._async_update_data())
    _close_tasks(hass)
    assert data["readings"][ELEC] is None


# --- one-time history backfill -----------------------------------------------

def test_backfill_imports_history_as_a_running_total(make):
    coordinator, api, recorder, _, _ = make()
    today = datetime.now(UK_TZ).date()
    api.history = {
        ELEC: [day_reading(today - timedelta(days=n), 10.0) for n in (3, 2, 1)],
        GAS: [day_reading(today - timedelta(days=1), 4.0)],
    }
    run(coordinator._async_backfill_history())

    assert coordinator._cumulative["_backfilled"] is True
    sums = [v for _, v in sorted(recorder.hourly[entity_id_for(ELEC)].items())]
    assert sums == sorted(sums), "hourly statistics sum must never decrease"
    assert sums[-1] == pytest.approx(30.0)
    gas = [v for _, v in sorted(recorder.hourly[entity_id_for(GAS)].items())]
    assert gas[-1] == pytest.approx(4.0)
    # the sensors' values are left to _sync_recent_days
    assert ELEC not in coordinator._cumulative and GAS not in coordinator._cumulative


def test_backfill_runs_only_once(make):
    coordinator, api, recorder, _, _ = make()
    api.history = {ELEC: [day_reading(_yesterday(), 1.0)], GAS: []}
    run(coordinator._async_backfill_history())
    imports = len(recorder.imports)
    run(coordinator._async_backfill_history())
    assert len(recorder.imports) == imports


def test_backfill_with_no_history_still_marks_done(make):
    coordinator, api, recorder, _, _ = make()
    api.history = {}
    run(coordinator._async_backfill_history())
    assert coordinator._cumulative["_backfilled"] is True
    assert ELEC not in coordinator._cumulative


@pytest.mark.xfail(strict=True, reason=(
    "Edge case: if the sensor entities are not registered yet when the backfill task "
    "runs, it returns early intending to 'retry the whole backfill next poll', but "
    "_backfill_started is already True, so the history import never runs again."
))
def test_backfill_is_retried_after_entities_register(make):
    coordinator, api, recorder, hass, registry = make(registered=False)
    api.history = {ELEC: [day_reading(_yesterday(), 1.0)], GAS: []}

    run(coordinator._async_update_data())
    for task in hass.tasks:  # the scheduled backfill runs while entities are missing
        asyncio.run(task)
    hass.tasks.clear()

    registry.registered = True
    run(coordinator._async_update_data())
    for task in hass.tasks:
        asyncio.run(task)
    assert coordinator._cumulative.get("_backfilled") is True


# --- the older once-per-day accumulator --------------------------------------

def test_accumulate_adds_each_day_once(make):
    """_accumulate is no longer called by the coordinator (superseded by
    _sync_recent_days) but still guards against counting a day twice."""
    coordinator, api, recorder, _, registry = make(registered=False)
    y = _yesterday()
    assert run(coordinator._accumulate(ELEC, day_reading(y, 5.0))) == pytest.approx(5.0)
    assert run(coordinator._accumulate(ELEC, day_reading(y, 5.0))) == pytest.approx(5.0)
    registry.registered = True
    assert run(coordinator._accumulate(ELEC, day_reading(y + timedelta(days=1), 2.0))) == pytest.approx(7.0)
    assert recorder.imports, "with the entity registered, the day's hours are imported"
