"""Test setup: lightweight stand-ins for the Home Assistant modules the
integration imports, so its logic can be tested with plain pytest without
installing Home Assistant itself.

Only what the integration touches is stubbed, and only as far as the tests
need. The recorder functions the coordinator calls at runtime
(async_import_statistics, statistics_during_period, get_instance) are
replaced per test by FakeRecorder (see fakes.py).
"""
from __future__ import annotations

import asyncio
import enum
import sys
import types
from pathlib import Path
from typing import Generic, TypeVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _module(name: str, **attrs) -> types.ModuleType:
    mod = sys.modules.get(name) or types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, mod)
    return mod


class _StatisticMeanType(enum.IntEnum):
    NONE = 0
    ARITHMETIC = 1


class SensorDeviceClass(str, enum.Enum):
    ENERGY = "energy"
    MONETARY = "monetary"


class SensorStateClass(str, enum.Enum):
    MEASUREMENT = "measurement"
    TOTAL = "total"
    TOTAL_INCREASING = "total_increasing"


class SensorEntity:
    pass


class UnitOfEnergy(str, enum.Enum):
    KILO_WATT_HOUR = "kWh"


_T = TypeVar("_T")


class DataUpdateCoordinator(Generic[_T]):
    def __init__(self, hass, logger, name=None, update_interval=None, **kwargs):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.data = None
        self.refresh_requests = 0

    async def async_config_entry_first_refresh(self):
        self.data = await self._async_update_data()

    async def async_request_refresh(self):
        self.refresh_requests += 1


class CoordinatorEntity(Generic[_T]):
    def __init__(self, coordinator):
        self.coordinator = coordinator


class UpdateFailed(Exception):
    pass


class Store:
    """In-memory replacement for homeassistant.helpers.storage.Store."""

    def __init__(self, hass, version, key):
        self.key = key
        self.saved = None

    async def async_load(self):
        return None if self.saved is None else dict(self.saved)

    async def async_save(self, data):
        self.saved = dict(data)


class FlowHandler:
    """Minimal data-entry-flow base: records what a step returns."""

    hass = None

    def async_show_form(self, *, step_id, data_schema=None, errors=None, **kwargs):
        return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}}

    def async_create_entry(self, *, title, data, **kwargs):
        return {"type": "create_entry", "title": title, "data": data}


class AbortFlow(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ConfigFlow(FlowHandler):
    configured_unique_ids: set = set()

    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.domain = domain

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if self.unique_id in self.configured_unique_ids:
            raise AbortFlow("already_configured")


class OptionsFlow(FlowHandler):
    config_entry = None


class ConfigEntry:
    def __init__(self, entry_id="entry1", data=None):
        self.entry_id = entry_id
        self.data = dict(data or {})
        self.unload_callbacks = []
        self.update_listeners = []

    def async_on_unload(self, func):
        self.unload_callbacks.append(func)

    def add_update_listener(self, listener):
        self.update_listeners.append(listener)
        return lambda: None


def callback(func):
    return func


def _not_patched(*args, **kwargs):  # pragma: no cover - guards against a missing patch
    raise AssertionError("function called without being patched by the test")


if "homeassistant" not in sys.modules or not hasattr(sys.modules["homeassistant"], "_glow_test_stub"):
    ha = _module("homeassistant", _glow_test_stub=True)
    _module("homeassistant.components")
    _module("homeassistant.components.recorder", get_instance=_not_patched)
    _module(
        "homeassistant.components.recorder.models",
        StatisticData=dict,
        StatisticMetaData=dict,
        StatisticMeanType=_StatisticMeanType,
    )
    _module(
        "homeassistant.components.recorder.statistics",
        async_import_statistics=_not_patched,
        statistics_during_period=_not_patched,
    )
    _module(
        "homeassistant.components.sensor",
        SensorDeviceClass=SensorDeviceClass,
        SensorEntity=SensorEntity,
        SensorStateClass=SensorStateClass,
    )
    _module("homeassistant.core", HomeAssistant=object, callback=callback)
    _module("homeassistant.data_entry_flow", FlowResult=dict)
    _module("homeassistant.helpers")
    _module("homeassistant.helpers.entity_registry", async_get=_not_patched)
    _module("homeassistant.helpers.storage", Store=Store)
    _module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=DataUpdateCoordinator,
        CoordinatorEntity=CoordinatorEntity,
        UpdateFailed=UpdateFailed,
    )
    _module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    _module("homeassistant.helpers.aiohttp_client", async_get_clientsession=_not_patched)
    _module(
        "homeassistant.config_entries",
        ConfigEntry=ConfigEntry,
        ConfigFlow=ConfigFlow,
        OptionsFlow=OptionsFlow,
    )
    _module(
        "homeassistant.const",
        CONF_PASSWORD="password",
        CONF_USERNAME="username",
        Platform=types.SimpleNamespace(SENSOR="sensor"),
        UnitOfEnergy=UnitOfEnergy,
    )


def run(coro):
    """Run a coroutine to completion (tests use this instead of pytest-asyncio)."""
    return asyncio.run(coro)
