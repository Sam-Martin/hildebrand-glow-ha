"""Config flow, options, setup/unload, polling and the sensors' states, through real
Home Assistant."""
from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from conftest import ELEC, ELEC_COST, ENTRY_ID, GAS, TARIFF, FakeGlowmarkt, ago
from custom_components.hildebrand_glow import sensor
from custom_components.hildebrand_glow.api import GlowmarktApiError, GlowmarktAuthError
from custom_components.hildebrand_glow.const import DOMAIN

CREDS = {"username": "U@Example.com", "password": "pw"}


def state(hass, name):
    return hass.states.get(f"sensor.smart_meter_{name}").state


# --- config flow -------------------------------------------------------------

async def test_full_flow_creates_entry_with_tariff(recorder_mock, enable_custom_integrations, hass, glowmarkt):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert result["step_id"] == "tariff"
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert set(defaults) == set(TARIFF)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], TARIFF)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Smart Meter (U@Example.com)"
    assert result["data"] == {**CREDS, **TARIFF}
    assert result["result"].unique_id == "u@example.com"


@pytest.mark.parametrize("outcome, error", [
    (False, "no_resources"),
    (GlowmarktAuthError("bad"), "invalid_auth"),
    (GlowmarktApiError("down"), "cannot_connect"),
    (RuntimeError("boom"), "unknown"),
])
async def test_user_step_errors(recorder_mock, enable_custom_integrations, hass, glowmarkt, outcome, error):
    glowmarkt.connection = outcome
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": error}


async def test_same_account_cannot_be_added_twice(recorder_mock, enable_custom_integrations, hass, glowmarkt):
    for expected in (FlowResultType.CREATE_ENTRY, FlowResultType.ABORT):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDS)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], TARIFF)
        assert result["type"] is expected
    assert result["reason"] == "already_configured"


# --- setup, options, unload --------------------------------------------------

async def test_setup_creates_one_device_and_every_sensor(energy):
    await energy.setup()
    entities = er.async_entries_for_config_entry(er.async_get(energy.hass), ENTRY_ID)
    assert len(entities) == len(sensor.SENSOR_DESCRIPTIONS)
    assert len({e.unique_id for e in entities}) == len(entities)
    devices = dr.async_entries_for_config_entry(dr.async_get(energy.hass), ENTRY_ID)
    assert [d.name for d in devices] == ["Smart Meter"]


async def test_options_update_the_tariff_and_the_costs(energy):
    energy.api.days[ELEC] = {ago(1): 10.0}
    await energy.setup()
    assert state(energy.hass, "electricity_daily_cost") == "3.0"  # 10 kWh * 0.25 + 0.5

    result = await energy.hass.config_entries.options.async_init(ENTRY_ID)
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults == TARIFF  # prefilled with the current tariff
    result = await energy.hass.config_entries.options.async_configure(
        result["flow_id"], {**TARIFF, "electricity_rate": 0.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await energy.hass.async_block_till_done()

    assert energy.entry.data["electricity_rate"] == 0.5
    assert state(energy.hass, "electricity_daily_cost") == "5.5"


async def test_unload_removes_the_coordinator(energy):
    await energy.setup()
    assert await energy.hass.config_entries.async_unload(ENTRY_ID)
    assert energy.entry.state is ConfigEntryState.NOT_LOADED
    assert ENTRY_ID not in energy.hass.data[DOMAIN]


# --- polling and sensor values ----------------------------------------------

async def test_sensors_show_readings_and_costs(energy):
    energy.api.days[ELEC] = {ago(1): 10.0}
    energy.api.days[GAS] = {ago(1): 20.0}
    energy.api.days[ELEC_COST] = {ago(1): 123.4}  # pence
    await energy.setup()
    await energy.ticks(2)
    hass = energy.hass
    assert state(hass, "electricity_cost_api") == "1.23"
    assert state(hass, "electricity_daily_cost") == "3.0"      # 10 * 0.25 + 0.5
    assert state(hass, "gas_daily_cost") == "1.7"              # 20 * 0.07 + 0.3
    assert state(hass, "total_daily_energy_cost") == "4.7"
    assert state(hass, "daily_standing_charges") == "0.8"
    assert state(hass, "gas_cost_api") == "unknown"            # API has no gas cost
    assert energy.value() == pytest.approx(10.0)


async def test_without_readings_the_sensors_are_unknown_and_cost_is_zero(energy):
    await energy.setup()
    assert state(energy.hass, "electricity_consumption") == "unknown"
    assert state(energy.hass, "electricity_daily_cost") == "unknown"
    assert state(energy.hass, "total_daily_energy_cost") == "0"


async def test_last_good_reading_is_kept_when_the_api_returns_nothing(energy):
    energy.api.days[ELEC] = {ago(1): 10.0}
    await energy.setup()
    energy.api.days[ELEC] = {}
    await energy.ticks(1)
    assert state(energy.hass, "electricity_daily_cost") == "3.0"


@pytest.mark.parametrize("error", [GlowmarktAuthError("bad password"), GlowmarktApiError("down")])
async def test_api_failure_makes_sensors_unavailable_then_recovers(energy, error):
    energy.api.days[ELEC] = {ago(1): 10.0}
    await energy.setup()
    energy.api.error = error
    await energy.ticks(1)
    assert state(energy.hass, "electricity_daily_cost") == "unavailable"
    energy.api.error = None
    await energy.ticks(1)
    assert state(energy.hass, "electricity_daily_cost") == "3.0"


async def test_resources_discovered_once_and_recent_days_rechecked_hourly(energy):
    energy.api.days[ELEC] = {ago(1): 10.0}
    await energy.setup()
    await energy.ticks(1, recheck=False)  # first sync (the sensor did not exist during setup)
    first_sync = dt_util.utcnow()
    FakeGlowmarkt.calls.clear()

    def day_fetches():
        return [c for c in energy.api.calls if c.startswith("day")]

    while dt_util.utcnow() < first_sync + timedelta(minutes=50):
        await energy.tick(recheck=False)
    assert "discover" not in energy.api.calls
    assert not day_fetches(), "no recheck within the hour"
    while dt_util.utcnow() < first_sync + timedelta(minutes=70):
        await energy.tick(recheck=False)
    assert day_fetches(), "recheck after an hour"


@pytest.mark.xfail(strict=True, reason=(
    "Edge case: the standing-charge sensor is MONETARY with state_class 'measurement', "
    "which Home Assistant rejects (it logs a warning and keeps no statistics for it)."
))
async def test_standing_charge_sensor_is_valid_for_home_assistant(energy, caplog):
    await energy.setup()
    await energy.ticks(1)
    assert "daily_standing_charges" not in caplog.text
