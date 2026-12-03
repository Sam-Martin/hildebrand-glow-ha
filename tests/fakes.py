"""Shared fakes: a recorder, an entity registry, a Glowmarkt API, and an
aiohttp session that serves scripted Glowmarkt HTTP responses."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from aiohttp import ClientError, ClientResponseError, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.hildebrand_glow.api import UK_TZ, DailyReading

ENTITY_PREFIX = "sensor.smart_meter_"


def entity_id_for(classifier: str) -> str:
    return ENTITY_PREFIX + classifier.replace(".", "_")


class FakeRecorder:
    """Models the two statistics tables the coordinator interacts with.

    * Hourly (long-term) rows: written by async_import_statistics.
    * 5-minute (short-term) rows: written only by Home Assistant's own
      compiler from the sensor's state (see `compile`), never by imports.

    `compile` follows Home Assistant's rules for a total_increasing sensor:
    the first state starts the sum at 0; a rise adds the difference; a drop
    is a meter reset, so the sum grows by the new state; negative states are
    ignored (HA logs a warning and skips them).
    """

    def __init__(self, five_minute_sum: float | None = None, five_minute_state: float | None = None):
        self.hourly: dict[str, dict[datetime, float]] = {}
        self.imports: list[tuple[str, list[dict]]] = []
        self.short_term: dict[str, list[dict]] = {}
        self._fixed_short_term = None
        if five_minute_sum is not None:
            state = five_minute_sum if five_minute_state is None else five_minute_state
            self._fixed_short_term = {"sum": five_minute_sum, "state": state}

    def compile(self, entity_id: str, state: float | None) -> None:
        rows = self.short_term.setdefault(entity_id, [])
        if state is None or state < 0:
            return
        if not rows:
            rows.append({"state": state, "sum": 0.0})
            return
        last = rows[-1]
        if state >= last["state"]:
            new_sum = last["sum"] + (state - last["state"])
        else:
            new_sum = last["sum"] + state
        rows.append({"state": state, "sum": round(new_sum, 6)})

    def compiled_sum(self, entity_id: str) -> float | None:
        rows = self.short_term.get(entity_id)
        return rows[-1]["sum"] if rows else None

    def async_import_statistics(self, hass, metadata, stats):
        rows = list(stats)
        self.imports.append((metadata["statistic_id"], rows))
        table = self.hourly.setdefault(metadata["statistic_id"], {})
        for row in rows:
            table[row["start"]] = row["sum"]

    def statistics_during_period(self, hass, start, end, ids, period, units, types):
        (entity_id,) = ids
        if period == "5minute":
            rows = self.short_term.get(entity_id)
            if rows:
                return {entity_id: [dict(r) for r in rows]}
            if self._fixed_short_term is not None:
                return {entity_id: [dict(self._fixed_short_term)]}
            return {}
        table = self.hourly.get(entity_id, {})
        rows = [{"start": s, "sum": v} for s, v in sorted(table.items()) if start <= s < end]
        return {entity_id: rows}

    def get_instance(self, hass):
        class _Instance:
            async def async_add_executor_job(self, func, *args):
                return func(*args)

        return _Instance()


class FakeRegistry:
    def __init__(self, registered: bool = True):
        self.registered = registered

    def async_get_entity_id(self, domain, platform, unique_id):
        if not self.registered:
            return None
        classifier = unique_id.split("_", 1)[1]
        return entity_id_for(classifier)


def day_reading(day: date, kwh: float, slots: int = 48) -> DailyReading:
    start = datetime(day.year, day.month, day.day, tzinfo=UK_TZ).astimezone(timezone.utc)
    per_slot = kwh / slots
    intervals = [(start + timedelta(minutes=30 * i), per_slot) for i in range(slots)]
    return DailyReading(day=day.isoformat(), value=kwh, intervals=intervals)


class FakeApi:
    """Stands in for GlowmarktApiClient at the coordinator's level.
    `days[classifier][date] -> kWh`; `latest[classifier] -> DailyReading | None`."""

    def __init__(self, resources: dict[str, str] | None = None):
        self.resources = resources or {
            "electricity.consumption": "res-elec",
            "gas.consumption": "res-gas",
            "electricity.consumption.cost": "res-elec-cost",
            "gas.consumption.cost": "res-gas-cost",
        }
        self.days: dict[str, dict[date, float]] = {c: {} for c in self.resources}
        self.latest: dict[str, DailyReading | None] = {c: None for c in self.resources}
        self.raise_on_readings: Exception | None = None
        self.history: dict[str, list[DailyReading]] = {}

    def _classifier(self, resource_id):
        return next(c for c, r in self.resources.items() if r == resource_id)

    async def discover_resources(self):
        return {c: {"resource_id": r, "classifier": c} for c, r in self.resources.items()}

    async def get_all_readings(self):
        if self.raise_on_readings is not None:
            raise self.raise_on_readings
        return dict(self.latest)

    async def get_day_reading(self, resource_id, day):
        kwh = self.days[self._classifier(resource_id)].get(day)
        return None if kwh is None else day_reading(day, kwh)

    async def get_available_readings(self, classifiers=None):
        return {c: list(r) for c, r in self.history.items() if classifiers is None or c in classifiers}


# --- aiohttp session fake -------------------------------------------------

Handler = Callable[[dict[str, Any] | None, Any], Any]


class FakeResponse:
    def __init__(self, url: str, status: int, body: Any):
        self.url = url
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            info = RequestInfo(URL(self.url), "GET", CIMultiDictProxy(CIMultiDict()), URL(self.url))
            raise ClientResponseError(info, (), status=self.status, message=f"HTTP {self.status}")

    async def json(self):
        return self._body


class FakeSession:
    """Routes requests by URL suffix to handlers returning (status, body) or
    raising a ClientError. Records every call for assertions."""

    def __init__(self):
        self.routes: list[tuple[str, str, Handler]] = []
        self.calls: list[tuple[str, str, dict | None]] = []

    def route(self, method: str, suffix: str, handler: Handler | tuple[int, Any]):
        if not callable(handler):
            fixed = handler
            handler = lambda params, json: fixed  # noqa: E731
        self.routes.insert(0, (method, suffix, handler))

    def _request(self, method, url, params=None, json=None, headers=None):
        self.calls.append((method, url, params))
        for m, suffix, handler in self.routes:
            if m == method and url.endswith(suffix):
                result = handler(params, json)
                if isinstance(result, Exception):
                    raise result
                status, body = result
                return FakeResponse(url, status, body)
        raise AssertionError(f"no fake route for {method} {url}")

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)


def ok_auth(session: FakeSession, token: str = "tok") -> None:
    session.route("POST", "/auth", (200, {"valid": True, "token": token}))


def connection_error(message: str = "Server disconnected") -> ClientError:
    return ClientError(message)
