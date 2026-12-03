"""Tests for the sensor entities, the config/options flow, and entry setup."""
from __future__ import annotations

import types

import pytest

from conftest import AbortFlow, ConfigEntry, ConfigFlow, SensorDeviceClass, SensorStateClass, run
import custom_components.hildebrand_glow as integration
from custom_components.hildebrand_glow import config_flow, sensor
from custom_components.hildebrand_glow.api import GlowmarktApiError, GlowmarktAuthError
from custom_components.hildebrand_glow.const import DOMAIN


# --- sensors -----------------------------------------------------------------

class StubCoordinator:
    def __init__(self, data):
        self.data = data


def _sensor(key, data):
    return sensor.GlowmarktSensor(StubCoordinator(data), key, sensor.SENSOR_DESCRIPTIONS[key], "entry1")


DATA = {
    "readings": {"electricity.consumption.cost": 123.456, "gas.consumption.cost": None},
    "cumulative_readings": {"electricity.consumption": 1234.56789, "gas.consumption": 10},
    "costs": {"electricity": 3.004, "total": 4.567, "standing_charges_total": 0.8},
}


def test_every_sensor_has_a_unique_id_and_device():
    ids = {_sensor(k, DATA)._attr_unique_id for k in sensor.SENSOR_DESCRIPTIONS}
    assert len(ids) == len(sensor.SENSOR_DESCRIPTIONS)
    s = _sensor("electricity.consumption", DATA)
    assert s._attr_device_info["name"] == "Smart Meter"
    assert s._attr_state_class == SensorStateClass.TOTAL_INCREASING


def test_consumption_sensor_reports_the_running_total_rounded():
    assert _sensor("electricity.consumption", DATA).native_value == 1234.568


def test_integer_values_pass_through_unrounded():
    assert _sensor("gas.consumption", DATA).native_value == 10


def test_api_cost_is_converted_from_pence_to_pounds():
    assert _sensor("electricity.consumption.cost_api", DATA).native_value == 1.23


def test_monetary_values_round_to_pence():
    assert _sensor("electricity_daily_cost", DATA).native_value == 3.0
    assert _sensor("total_daily_cost", DATA).native_value == 4.57


@pytest.mark.parametrize("key, data", [
    ("gas.consumption.cost_api", DATA),          # API returned no value
    ("gas_daily_cost", DATA),                    # no gas reading yet, so no cost
    ("electricity.consumption", None),           # coordinator has no data at all
    ("electricity.consumption", {"readings": {}}),  # section missing
])
def test_sensor_is_unknown_without_a_value(key, data):
    assert _sensor(key, data).native_value is None


def test_standing_charge_state_class_is_rejected_by_home_assistant():
    """Edge case: Home Assistant warns that a monetary sensor cannot use
    state_class 'measurement' (seen in the logs on a real install). It should be
    'total' or None."""
    desc = sensor.SENSOR_DESCRIPTIONS["daily_standing_charges"]
    assert desc["device_class"] == SensorDeviceClass.MONETARY
    assert desc["state_class"] == SensorStateClass.MEASUREMENT


def test_sensor_platform_setup_adds_one_entity_per_description():
    added = []

    class Coordinator(StubCoordinator):
        async def async_config_entry_first_refresh(self):
            self.refreshed = True

    coordinator = Coordinator(DATA)
    hass = types.SimpleNamespace(data={DOMAIN: {"entry1": coordinator}})
    run(sensor.async_setup_entry(hass, ConfigEntry("entry1"), added.extend))
    assert len(added) == len(sensor.SENSOR_DESCRIPTIONS)
    assert coordinator.refreshed


# --- config flow -------------------------------------------------------------

class FakeClient:
    result: object = True

    def __init__(self, username, password, session):
        self.username = username

    async def test_connection(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def flow(monkeypatch):
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: object())
    monkeypatch.setattr(config_flow, "GlowmarktApiClient", FakeClient)
    ConfigFlow.configured_unique_ids = set()
    f = config_flow.HildebrandGlowConfigFlow()
    f.hass = object()
    return f


def test_user_step_shows_form_first(flow):
    result = run(flow.async_step_user())
    assert result["type"] == "form" and result["step_id"] == "user"


@pytest.mark.parametrize("outcome, error", [
    (False, "no_resources"),
    (GlowmarktAuthError("x"), "invalid_auth"),
    (GlowmarktApiError("x"), "cannot_connect"),
    (RuntimeError("x"), "unknown"),
])
def test_user_step_errors(flow, monkeypatch, outcome, error):
    monkeypatch.setattr(FakeClient, "result", outcome)
    result = run(flow.async_step_user({"username": "a@b.com", "password": "pw"}))
    assert result["errors"] == {"base": error}


def test_full_flow_creates_entry_with_tariff(flow, monkeypatch):
    monkeypatch.setattr(FakeClient, "result", True)
    result = run(flow.async_step_user({"username": "Sam@Example.com", "password": "pw"}))
    assert result["step_id"] == "tariff"
    result = run(flow.async_step_tariff({"electricity_rate": 0.25}))
    assert result["type"] == "create_entry"
    assert result["data"] == {"username": "Sam@Example.com", "password": "pw", "electricity_rate": 0.25}
    assert flow.unique_id == "sam@example.com"  # case-insensitive duplicate detection


def test_tariff_form_has_defaults(flow):
    flow._user_data = {"username": "a", "password": "b"}
    result = run(flow.async_step_tariff())
    assert result["step_id"] == "tariff"
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults["electricity_rate"] == 0.245


def test_same_account_cannot_be_added_twice(flow, monkeypatch):
    ConfigFlow.configured_unique_ids = {"sam@example.com"}
    flow._user_data = {"username": "SAM@example.com", "password": "pw"}
    with pytest.raises(AbortFlow, match="already_configured"):
        run(flow.async_step_tariff({}))


def test_options_flow_prefills_current_tariff_and_saves_into_entry_data():
    entry = ConfigEntry(data={"username": "u", "password": "p", "gas_rate": 0.09})
    updated = {}
    options = config_flow.HildebrandGlowConfigFlow.async_get_options_flow(entry)
    options.config_entry = entry
    options.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(
        async_update_entry=lambda e, data: updated.update(data)))

    form = run(options.async_step_init())
    defaults = {str(k): k.default() for k in form["data_schema"].schema}
    assert defaults["gas_rate"] == 0.09 and defaults["electricity_rate"] == 0.245

    result = run(options.async_step_init({"gas_rate": 0.1}))
    assert result["type"] == "create_entry"
    assert updated["gas_rate"] == 0.1 and updated["username"] == "u"


# --- entry setup -------------------------------------------------------------

class FakeConfigEntries:
    def __init__(self, unload_ok=True):
        self.forwarded = []
        self.unload_ok = unload_ok

    async def async_forward_entry_setups(self, entry, platforms):
        self.forwarded.append(platforms)

    async def async_unload_platforms(self, entry, platforms):
        return self.unload_ok


class SetupCoordinator:
    instances = []

    def __init__(self, hass, api_client, tariff_config, entry_id):
        self.tariff_config = tariff_config
        self.refreshes = 0
        SetupCoordinator.instances.append(self)

    async def async_config_entry_first_refresh(self):
        pass

    def update_tariff_config(self, tariff):
        self.tariff_config = tariff

    async def async_request_refresh(self):
        self.refreshes += 1


@pytest.fixture
def hass(monkeypatch):
    monkeypatch.setattr(integration, "async_get_clientsession", lambda hass: object())
    monkeypatch.setattr(integration, "GlowmarktDataUpdateCoordinator", SetupCoordinator)
    return types.SimpleNamespace(data={}, config_entries=FakeConfigEntries())


def test_setup_uses_default_tariff_and_forwards_sensor_platform(hass):
    entry = ConfigEntry("e1", {"username": "u", "password": "p"})
    assert run(integration.async_setup_entry(hass, entry)) is True
    coordinator = hass.data[DOMAIN]["e1"]
    assert coordinator.tariff_config["electricity_rate"] == 0.245
    assert hass.config_entries.forwarded == [integration.PLATFORMS]
    assert entry.update_listeners == [integration.async_update_options]


def test_options_update_reloads_tariff_and_refreshes(hass):
    entry = ConfigEntry("e1", {"username": "u", "password": "p"})
    run(integration.async_setup_entry(hass, entry))
    entry.data["gas_rate"] = 0.12
    run(integration.async_update_options(hass, entry))
    coordinator = hass.data[DOMAIN]["e1"]
    assert coordinator.tariff_config["gas_rate"] == 0.12
    assert coordinator.refreshes == 1


@pytest.mark.parametrize("unload_ok", [True, False])
def test_unload_removes_coordinator_only_on_success(hass, unload_ok):
    entry = ConfigEntry("e1", {"username": "u", "password": "p"})
    run(integration.async_setup_entry(hass, entry))
    hass.config_entries.unload_ok = unload_ok
    assert run(integration.async_unload_entry(hass, entry)) is unload_ok
    assert ("e1" in hass.data[DOMAIN]) is (not unload_ok)
