"""Shared harness. Everything is real Home Assistant (pytest-homeassistant-custom-component):
the recorder and its statistics compiler, the entity registry, storage, config flows and
the coordinator's own scheduling. Only the Glowmarkt cloud is replaced, by FakeGlowmarkt
below at the client level (the HTTP layer itself is tested in test_api.py with the
harness's aioclient_mock)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.hildebrand_glow.api import UK_TZ, DailyReading
from custom_components.hildebrand_glow.const import DOMAIN

pytest_plugins = ["pytest_homeassistant_custom_component"]

ELEC, GAS = "electricity.consumption", "gas.consumption"
ELEC_COST, GAS_COST = "electricity.consumption.cost", "gas.consumption.cost"
ENTRY_ID = "test_entry"
ELEC_ENTITY = "sensor.smart_meter_electricity_consumption"
START = datetime(2026, 12, 3, 10, 2, tzinfo=timezone.utc)
TARIFF = {"electricity_rate": 0.25, "electricity_standing_charge": 0.5, "gas_rate": 0.07, "gas_standing_charge": 0.3}
ENERGY_ATTRS = {"state_class": "total_increasing", "device_class": "energy", "unit_of_measurement": "kWh"}


def today() -> date:
    return START.astimezone(UK_TZ).date()


def ago(n: int) -> date:
    return today() - timedelta(days=n)


def reading(day: date, kwh: float) -> DailyReading:
    start = datetime(day.year, day.month, day.day, tzinfo=UK_TZ).astimezone(timezone.utc)
    return DailyReading(day.isoformat(), kwh, [(start + timedelta(minutes=30 * i), kwh / 48) for i in range(48)])


class FakeGlowmarkt:
    """Stands in for GlowmarktApiClient. Tests set `days[classifier][date] = kWh`
    (what the API has per day), `history` (what the backfill finds) and `error`."""

    days: dict[str, dict[date, float]]
    history: dict[str, list[DailyReading]]
    error: Exception | None
    calls: list[str]
    connection: object

    @classmethod
    def reset(cls) -> None:
        cls.days = {ELEC: {}, GAS: {}, ELEC_COST: {}}
        cls.history = {}
        cls.error = None
        cls.calls = []
        cls.connection = True

    def __init__(self, username=None, password=None, session=None):
        self.username = username

    async def test_connection(self):
        if isinstance(self.connection, Exception):
            raise self.connection
        return self.connection

    async def discover_resources(self):
        self.calls.append("discover")
        return {c: {"resource_id": f"res-{c}", "classifier": c} for c in self.days}

    async def get_all_readings(self):
        self.calls.append("latest")
        if self.error:
            raise self.error
        out = {}
        for classifier, days in self.days.items():
            out[classifier] = reading(max(days), days[max(days)]) if days else None
        return out

    async def get_day_reading(self, resource_id, day):
        self.calls.append(f"day {day}")
        kwh = self.days.get(resource_id.removeprefix("res-"), {}).get(day)
        return None if kwh is None else reading(day, kwh)

    async def get_available_readings(self, classifiers=None):
        self.calls.append("history")
        return {c: list(r) for c, r in self.history.items() if classifiers is None or c in classifiers}


@pytest.fixture
def glowmarkt():
    FakeGlowmarkt.reset()
    with patch("custom_components.hildebrand_glow.GlowmarktApiClient", FakeGlowmarkt), \
            patch("custom_components.hildebrand_glow.config_flow.GlowmarktApiClient", FakeGlowmarkt):
        yield FakeGlowmarkt


@pytest.fixture
def energy(recorder_mock, enable_custom_integrations, hass, freezer, glowmarkt):
    """Real HA with a recorder, the clock frozen at START. Order matters: the recorder
    must be set up before hass."""
    freezer.move_to(START)
    return Energy(hass, freezer, glowmarkt)


class Energy:
    """Drives the integration and HA's statistics compiler the way a running HA would."""

    def __init__(self, hass: HomeAssistant, freezer, api):
        self.hass, self.freezer, self.api = hass, freezer, api
        self.entry: MockConfigEntry | None = None

    @property
    def coordinator(self):
        return self.hass.data[DOMAIN][self.entry.entry_id]

    async def setup(self, data: dict | None = None) -> None:
        self.entry = MockConfigEntry(domain=DOMAIN, entry_id=ENTRY_ID, unique_id="u@example.com",
                                     data={"username": "u@example.com", "password": "pw", **TARIFF, **(data or {})})
        self.entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()
        await async_wait_recording_done(self.hass)
        assert er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{ENTRY_ID}_{ELEC}") == ELEC_ENTITY

    async def tick(self, recheck: bool = True) -> None:
        """Five minutes pass: the coordinator polls on its own schedule, then HA compiles
        that 5-minute period. `recheck` brings forward the hourly recheck of recent days,
        so tests can exercise many rechecks without simulating hours."""
        if recheck and self.entry:
            self.coordinator._last_recent_check = None
        self.freezer.tick(timedelta(minutes=5))
        # +1s: the coordinator's timer carries a sub-second jitter past the interval
        async_fire_time_changed(self.hass, dt_util.utcnow() + timedelta(seconds=1))
        # the scheduled refresh runs as a background task
        await self.hass.async_block_till_done(wait_background_tasks=True)
        await self.compile()

    async def compile(self) -> None:
        """The 5-minute period the clock is in ends, and HA compiles it (as it does at
        every period boundary)."""
        await async_wait_recording_done(self.hass)
        period_start = dt_util.utcnow().replace(second=0, microsecond=0)
        period_start -= timedelta(minutes=period_start.minute % 5)
        self.freezer.move_to(period_start + timedelta(minutes=5))
        do_adhoc_statistics(self.hass, start=period_start)
        await async_wait_recording_done(self.hass)

    async def ticks(self, n: int, recheck: bool = True) -> list[float]:
        values = []
        for _ in range(n):
            await self.tick(recheck)
            values.append(self.value())
        return values

    async def leftover_statistics(self, *values: float) -> None:
        """Statistics left behind by an earlier install of the sensor: HA compiles these
        states under the same entity_id the new sensor will get (as happens when the
        integration is removed and added back)."""
        # HA compiles sensor statistics through the sensor integration, which our
        # integration would otherwise be the first to load
        assert await async_setup_component(self.hass, "sensor", {})
        for value in values:
            self.freezer.tick(timedelta(minutes=5))
            self.hass.states.async_set(ELEC_ENTITY, str(value), ENERGY_ATTRS)
            await self.compile()
        self.hass.states.async_remove(ELEC_ENTITY)  # free the entity_id, as removal would
        await self.hass.async_block_till_done()

    def value(self, entity_id: str = ELEC_ENTITY) -> float | None:
        state = self.hass.states.get(entity_id).state
        return None if state in ("unknown", "unavailable") else float(state)

    async def rows(self, period: str) -> list[dict]:
        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, START - timedelta(days=500), None, {ELEC_ENTITY}, period, None, {"sum", "state"}
        )
        return result.get(ELEC_ENTITY, [])

    async def compiled_sum(self) -> float:
        return (await self.rows("5minute"))[-1]["sum"]

    async def history_sums(self) -> list[float]:
        return [r["sum"] for r in await self.rows("hour")]

    async def assert_lined_up(self) -> None:
        """What the Energy dashboard needs: HA's own running sum for the sensor equals the
        imported history's, so the hour after the imports shows no phantom usage."""
        history = await self.history_sums()
        assert await self.compiled_sum() == pytest.approx(history[-1], abs=1e-3)
        assert all(b >= a - 1e-9 for a, b in zip(history, history[1:])), "history must never go backwards"

