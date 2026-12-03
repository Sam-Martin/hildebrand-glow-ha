"""Test setup: lightweight stand-ins for the Home Assistant modules the
coordinator imports, so its logic can be tested with plain pytest without
installing Home Assistant itself.

Only what coordinator.py touches at import time is stubbed. The recorder
functions it calls at runtime (async_import_statistics,
statistics_during_period, get_instance) are replaced per test by FakeRecorder
in test_sync_recent_days.py.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Generic, TypeVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


class _StatisticMeanType:
    NONE = 0
    ARITHMETIC = 1


_T = TypeVar("_T")


class _DataUpdateCoordinator(Generic[_T]):
    def __init__(self, hass, logger, name=None, update_interval=None, **kwargs):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.data = None


class _UpdateFailed(Exception):
    pass


class _Store:
    """In-memory replacement for homeassistant.helpers.storage.Store."""

    def __init__(self, hass, version, key):
        self.key = key
        self.saved = None

    async def async_load(self):
        return None if self.saved is None else dict(self.saved)

    async def async_save(self, data):
        self.saved = dict(data)


def _not_patched(*args, **kwargs):  # pragma: no cover - guards against a missing patch
    raise AssertionError("recorder function called without FakeRecorder patched in")


if "homeassistant" not in sys.modules:
    _module("homeassistant")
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
    _module("homeassistant.core", HomeAssistant=object)
    _module("homeassistant.helpers")
    _module("homeassistant.helpers.entity_registry", async_get=_not_patched)
    _module("homeassistant.helpers.storage", Store=_Store)
    _module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_DataUpdateCoordinator,
        UpdateFailed=_UpdateFailed,
    )
    # custom_components/hildebrand_glow/__init__.py imports these; the tests
    # import the coordinator module directly, but the package __init__ still runs.
    _module("homeassistant.config_entries", ConfigEntry=object)
    _module("homeassistant.const", CONF_PASSWORD="password", CONF_USERNAME="username", Platform=types.SimpleNamespace(SENSOR="sensor"))
    _module("homeassistant.helpers.aiohttp_client", async_get_clientsession=_not_patched)
