"""GlowmarktApiClient over HTTP, using the harness's aioclient_mock for the Glowmarkt API."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest
from aiohttp import ClientError
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.hildebrand_glow import api as api_mod
from custom_components.hildebrand_glow.api import UK_TZ, GlowmarktApiClient, GlowmarktApiError, GlowmarktAuthError
from custom_components.hildebrand_glow.const import GLOWMARKT_API_BASE as BASE

READINGS = re.compile(r"/resource/[^/]+/readings")


@pytest.fixture
def http(aioclient_mock):
    """The harness's HTTP mock; tests add their own routes."""
    return aioclient_mock


def login(http, token="tok"):
    http.post(f"{BASE}/auth", json={"valid": True, "token": token})


@pytest.fixture
async def client(hass, http):
    session = http.create_session(hass.loop)
    yield GlowmarktApiClient("user@example.com", "pw", session)
    await session.close()


def calls(http, method=None, path=None):
    return [c for c in http.mock_calls
            if (method is None or c[0].upper() == method) and (path is None or re.search(path, str(c[1])))]


def params(url) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(url.query_string).items()}


def _utc(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def half_hour_rows(p, value=0.5):
    """Rows like the real API: one per 30 minutes from `from`, plus one stamped exactly
    at `to` (the API's `to` is inclusive)."""
    t, end, rows = _utc(p["from"]), _utc(p["to"]), []
    while t <= end:
        rows.append([int(t.timestamp()), value])
        t += timedelta(minutes=30)
    return rows


def readings(handler):
    """side_effect answering readings requests with handler(params) -> JSON body."""
    async def side_effect(method, url, data):
        return AiohttpClientMockResponse(method, url, json=handler(params(url)))
    return side_effect


def ok(rows):
    return {"status": "OK", "data": rows}


# --- authentication ----------------------------------------------------------

async def test_authenticate_stores_token(client, http):
    login(http)
    assert await client.authenticate() is True
    assert client._get_headers()["token"] == "tok"


@pytest.mark.parametrize("kwargs, message", [
    ({"status": 401}, "Invalid username or password"),
    ({"json": {"valid": False}}, "invalid response"),
    ({"status": 500}, None),
])
async def test_authenticate_failures_are_auth_errors(client, http, kwargs, message):
    http.post(f"{BASE}/auth", **kwargs)
    with pytest.raises(GlowmarktAuthError, match=message):
        await client.authenticate()


async def test_authenticate_connection_error_is_api_error(client, http):
    http.post(f"{BASE}/auth", exc=ClientError("Server disconnected"))
    with pytest.raises(GlowmarktApiError, match="Connection error"):
        await client.authenticate()


async def test_token_is_reused_until_expiry_then_renewed(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity", json=[])
    await client.get_virtual_entities()
    await client.get_virtual_entities()
    assert len(calls(http, "POST")) == 1

    client._token_expiry = datetime.now() - timedelta(seconds=1)
    await client.get_virtual_entities()
    assert len(calls(http, "POST")) == 2


@pytest.mark.xfail(strict=True, reason=(
    "Edge case: a token revoked server-side before its 6-day expiry is never refreshed. "
    "_fetch_day_reading treats the 401 like any other error and returns None, so readings "
    "stay empty until the local expiry passes."
))
async def test_revoked_token_is_refreshed_on_401(client, http):
    login(http)
    await client.authenticate()
    answers = iter([401, 200])

    async def side_effect(method, url, data):
        status = next(answers)
        return AiohttpClientMockResponse(method, url, status=status, json=ok([[1_700_000_000, 1.0]]))

    http.get(READINGS, side_effect=side_effect)
    await client.get_day_reading("res", date(2026, 12, 1))
    assert len(calls(http, "POST")) == 2


# --- resource discovery ------------------------------------------------------

async def test_discover_resources_maps_by_classifier_and_skips_incomplete(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity/ve1/resources", json={"resources": [
        {"resourceId": "r-elec", "classifier": "electricity.consumption", "name": "electricity consumption", "baseUnit": "kWh"},
        {"resourceId": "r-gas", "classifier": "gas.consumption"},
        {"classifier": "missing.id"},
        {"resourceId": "r-x"},
    ]})
    http.get(f"{BASE}/virtualentity", json=[{"veId": "ve1"}, {"name": "no id"}])
    resources = await client.discover_resources()
    assert set(resources) == {"electricity.consumption", "gas.consumption"}
    assert resources["gas.consumption"]["name"] == "gas.consumption"  # falls back to classifier
    assert client.resources is resources


async def test_discover_resources_with_an_unexpected_response(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity", json={"unexpected": "shape"})
    assert await client.discover_resources() == {}


async def test_discover_resources_survives_one_failing_virtual_entity(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity/bad/resources", exc=ClientError("Server disconnected"))
    http.get(f"{BASE}/virtualentity/good/resources", json={"resources": [
        {"resourceId": "r1", "classifier": "electricity.consumption"}]})
    http.get(f"{BASE}/virtualentity", json=[{"veId": "bad"}, {"veId": "good"}])
    assert set(await client.discover_resources()) == {"electricity.consumption"}


async def test_virtual_entities_error_is_api_error(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity", status=503)
    with pytest.raises(GlowmarktApiError):
        await client.get_virtual_entities()


async def test_two_meters_with_the_same_classifier_last_one_wins(client, http):
    """Edge case (seen on a real account showing two gas meters in Bright, one dead):
    resources are keyed by classifier, so a second gas.consumption resource silently
    replaces the first. Which one wins depends only on the order the API lists them in."""
    login(http)
    http.get(f"{BASE}/virtualentity/ve1/resources", json={"resources": [
        {"resourceId": "gas-live", "classifier": "gas.consumption"},
        {"resourceId": "gas-dead", "classifier": "gas.consumption"},
    ]})
    http.get(f"{BASE}/virtualentity", json=[{"veId": "ve1"}])
    assert (await client.discover_resources())["gas.consumption"]["resource_id"] == "gas-dead"


async def test_test_connection(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity/ve1/resources", json={"resources": [
        {"resourceId": "r1", "classifier": "electricity.consumption"}]})
    http.get(f"{BASE}/virtualentity", json=[{"veId": "ve1"}])
    assert await client.test_connection() is True


async def test_test_connection_false_on_auth_failure(client, http):
    http.post(f"{BASE}/auth", status=401)
    assert await client.test_connection() is False


async def test_test_connection_false_without_resources(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity", json=[])
    assert await client.test_connection() is False


# --- one day of readings -----------------------------------------------------

async def test_day_reading_excludes_the_inclusive_to_boundary_row(client, http):
    login(http)
    http.get(READINGS, side_effect=readings(lambda p: ok(half_hour_rows(p))))
    reading = await client.get_day_reading("res", date(2026, 12, 1))
    assert len(reading.intervals) == 48
    assert reading.value == pytest.approx(24.0)
    assert reading.day == "2026-12-01"


@pytest.mark.parametrize("day, slots", [
    (date(2026, 3, 29), 46),   # clocks go forward: 23-hour day
    (date(2026, 10, 25), 50),  # clocks go back: 25-hour day
    (date(2026, 6, 1), 48),    # ordinary BST day
])
async def test_day_reading_covers_the_whole_uk_day_across_dst(client, http, day, slots):
    login(http)
    http.get(READINGS, side_effect=readings(lambda p: ok(half_hour_rows(p))))
    reading = await client.get_day_reading("res", day)
    assert len(reading.intervals) == slots
    first = reading.intervals[0][0].astimezone(UK_TZ)
    assert (first.date(), first.hour, first.minute) == (day, 0, 0)


async def test_day_reading_ignores_null_values(client, http):
    def rows(p):
        data = half_hour_rows(p)
        data[0][1] = None
        return ok(data)
    login(http)
    http.get(READINGS, side_effect=readings(rows))
    assert len((await client.get_day_reading("res", date(2026, 12, 1))).intervals) == 47


@pytest.mark.parametrize("body", [ok([]), {"status": "ERROR", "data": [[1, 1.0]]}, {"status": "OK"}])
async def test_day_reading_none_when_api_has_no_usable_data(client, http, body):
    login(http)
    http.get(READINGS, json=body)
    assert await client.get_day_reading("res", date(2026, 12, 1)) is None


async def test_day_reading_none_when_only_zero_placeholders(client, http):
    """Glowmarkt fills not-yet-processed days with zeros."""
    login(http)
    http.get(READINGS, side_effect=readings(lambda p: ok(half_hour_rows(p, value=0))))
    assert await client.get_day_reading("res", date(2026, 12, 1)) is None


@pytest.mark.parametrize("failure", [{"status": 500}, {"exc": ClientError("Server disconnected")}])
async def test_day_reading_none_on_http_or_connection_error(client, http, failure):
    login(http)
    http.get(READINGS, **failure)
    assert await client.get_day_reading("res", date(2026, 12, 1)) is None


async def test_daily_reading_walks_back_from_yesterday(client, http):
    today = datetime.now(UK_TZ).date()
    good_day = today - timedelta(days=2)

    def rows(p):
        day = _utc(p["from"]).astimezone(UK_TZ).date()
        return ok(half_hour_rows(p, value=1.0 if day == good_day else 0))

    login(http)
    http.get(READINGS, side_effect=readings(rows))
    assert (await client.get_daily_reading("res")).day == good_day.isoformat()
    asked = [_utc(params(c[1])["from"]).astimezone(UK_TZ).date() for c in calls(http, "GET", "readings")]
    assert asked == [today - timedelta(days=1), good_day]  # never asks for today


async def test_daily_reading_none_after_three_empty_days(client, http):
    login(http)
    http.get(READINGS, json=ok([]))
    assert await client.get_daily_reading("res") is None
    assert len(calls(http, "GET", "readings")) == 3


# --- history discovery and backfill ------------------------------------------

def chunks(has_data):
    """Readings handler for the backfill: P1D probes report data for chunks where
    has_data(chunk_start_uk_date), PT30M requests return a full day."""
    def handler(p):
        if p["period"] == "PT30M":
            return ok(half_hour_rows(p, value=0.25))
        start = _utc(p["from"])
        if not has_data(start.astimezone(UK_TZ).date()):
            return ok([[int(start.timestamp()), 0]])
        return ok([[int(start.timestamp()) + 86400 * 5, 3.0]])
    return readings(handler)


def probes(http):
    return [c for c in calls(http, "GET", "readings") if params(c[1])["period"] == "P1D"]


async def test_find_data_start_stops_after_two_empty_chunks(client, http):
    today = datetime.now(UK_TZ).date()
    login(http)
    http.get(READINGS, side_effect=chunks(lambda start: start >= today - timedelta(days=60)))
    earliest = await client._find_data_start("res")
    assert len(probes(http)) == 4  # two chunks with data, then two empty ones
    assert earliest.date() == today - timedelta(days=60) + timedelta(days=5)


async def test_find_data_start_none_for_a_resource_without_data(client, http):
    login(http)
    http.get(READINGS, side_effect=chunks(lambda start: False))
    assert await client._find_data_start("res") is None
    assert len(probes(http)) == 2


async def test_find_data_start_stops_on_connection_error(client, http):
    login(http)
    http.get(READINGS, exc=ClientError("Server disconnected"))
    assert await client._find_data_start("res") is None
    assert len(calls(http, "GET", "readings")) == 1


async def test_find_data_start_gives_up_at_the_chunk_limit(client, http, monkeypatch):
    monkeypatch.setattr(api_mod, "CHUNK_PROBE_LIMIT", 3)
    login(http)
    http.get(READINGS, side_effect=chunks(lambda start: True))
    await client._find_data_start("res")
    assert len(probes(http)) == 3


async def test_available_daily_readings_returns_every_day_oldest_first(client, http):
    today = datetime.now(UK_TZ).date()
    login(http)
    http.get(READINGS, side_effect=chunks(lambda start: start > today - timedelta(days=31)))
    days = [r.day for r in await client.get_available_daily_readings("res")]
    assert days == sorted(days)
    assert days[-1] == (today - timedelta(days=1)).isoformat()  # never today
    assert len(days) == 25


async def test_available_daily_readings_empty_without_data(client, http):
    login(http)
    http.get(READINGS, side_effect=chunks(lambda start: False))
    assert await client.get_available_daily_readings("res") == []


async def test_get_all_and_available_readings_discover_resources_and_filter(client, http):
    login(http)
    http.get(f"{BASE}/virtualentity/ve1/resources", json={"resources": [
        {"resourceId": "r-elec", "classifier": "electricity.consumption"},
        {"resourceId": "r-cost", "classifier": "electricity.consumption.cost"}]})
    http.get(f"{BASE}/virtualentity", json=[{"veId": "ve1"}])
    http.get(READINGS, side_effect=chunks(lambda start: False))

    latest = await client.get_all_readings()
    assert set(latest) == {"electricity.consumption", "electricity.consumption.cost"}
    assert set(await client.get_available_readings({"electricity.consumption"})) == {"electricity.consumption"}
    assert set(await client.get_available_readings()) == set(latest)
