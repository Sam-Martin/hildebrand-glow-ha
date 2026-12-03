"""Tests for GlowmarktApiClient against a scripted fake of the Glowmarkt HTTP API."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import run
from custom_components.hildebrand_glow import api as api_mod
from custom_components.hildebrand_glow.api import (
    UK_TZ,
    GlowmarktApiClient,
    GlowmarktApiError,
    GlowmarktAuthError,
)
from fakes import FakeSession, connection_error, ok_auth

READINGS = "/readings"


def _utc(params_value: str) -> datetime:
    return datetime.strptime(params_value, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def half_hour_rows(params, value=0.5, inclusive_to=True):
    """Rows like the real API: one per 30 minutes from `from`, and (because the
    API's `to` is inclusive) one more stamped exactly at `to`."""
    start, end = _utc(params["from"]), _utc(params["to"])
    rows, t = [], start
    while t < end or (inclusive_to and t == end):
        rows.append([int(t.timestamp()), value])
        t += timedelta(minutes=30)
    return rows


@pytest.fixture
def session():
    s = FakeSession()
    ok_auth(s)
    return s


@pytest.fixture
def client(session):
    return GlowmarktApiClient("user@example.com", "pw", session)


# --- authentication ----------------------------------------------------------

def test_authenticate_stores_token(client, session):
    assert run(client.authenticate()) is True
    assert client._get_headers()["token"] == "tok"


def test_authenticate_401_is_auth_error(client, session):
    session.route("POST", "/auth", (401, {}))
    with pytest.raises(GlowmarktAuthError, match="Invalid username or password"):
        run(client.authenticate())


def test_authenticate_invalid_response_is_auth_error(client, session):
    session.route("POST", "/auth", (200, {"valid": False}))
    with pytest.raises(GlowmarktAuthError, match="invalid response"):
        run(client.authenticate())


def test_authenticate_server_error_is_auth_error(client, session):
    session.route("POST", "/auth", (500, {}))
    with pytest.raises(GlowmarktAuthError):
        run(client.authenticate())


def test_authenticate_connection_error_is_api_error(client, session):
    session.route("POST", "/auth", lambda p, j: connection_error())
    with pytest.raises(GlowmarktApiError, match="Connection error"):
        run(client.authenticate())


def test_token_is_reused_until_expiry_then_renewed(client, session):
    session.route("GET", "/virtualentity", (200, []))
    run(client.get_virtual_entities())
    run(client.get_virtual_entities())
    assert [c[0] for c in session.calls].count("POST") == 1

    client._token_expiry = datetime.now() - timedelta(seconds=1)
    run(client.get_virtual_entities())
    assert [c[0] for c in session.calls].count("POST") == 2


@pytest.mark.xfail(strict=True, reason=(
    "Edge case: a token revoked server-side before its 6-day expiry is never refreshed. "
    "_fetch_day_reading treats the 401 like any other error and returns None, so readings "
    "stay empty until the local expiry passes."
))
def test_revoked_token_is_refreshed_on_401(client, session):
    run(client.authenticate())
    answers = iter([(401, {}), (200, {"status": "OK", "data": [[1_700_000_000, 1.0]]})])
    session.route("GET", READINGS, lambda p, j: next(answers))
    run(client.get_day_reading("res", date(2026, 12, 1)))
    assert [c[0] for c in session.calls].count("POST") == 2


# --- resource discovery ------------------------------------------------------

def test_discover_resources_maps_by_classifier_and_skips_incomplete(client, session):
    session.route("GET", "/virtualentity", (200, [{"veId": "ve1"}, {"name": "no id"}]))
    session.route("GET", "/virtualentity/ve1/resources", (200, {"resources": [
        {"resourceId": "r-elec", "classifier": "electricity.consumption", "name": "electricity consumption", "baseUnit": "kWh"},
        {"resourceId": "r-gas", "classifier": "gas.consumption"},
        {"classifier": "missing.id"},
        {"resourceId": "r-x"},
    ]}))
    resources = run(client.discover_resources())
    assert set(resources) == {"electricity.consumption", "gas.consumption"}
    assert resources["gas.consumption"]["name"] == "gas.consumption"  # falls back to classifier
    assert client.resources is resources


def test_discover_resources_with_no_virtual_entities(client, session):
    session.route("GET", "/virtualentity", (200, {"unexpected": "shape"}))
    assert run(client.discover_resources()) == {}


def test_discover_resources_survives_one_failing_virtual_entity(client, session):
    session.route("GET", "/virtualentity", (200, [{"veId": "bad"}, {"veId": "good"}]))
    session.route("GET", "/virtualentity/bad/resources", lambda p, j: connection_error())
    session.route("GET", "/virtualentity/good/resources", (200, {"resources": [
        {"resourceId": "r1", "classifier": "electricity.consumption"}]}))
    assert set(run(client.discover_resources())) == {"electricity.consumption"}


def test_virtual_entities_error_is_api_error(client, session):
    session.route("GET", "/virtualentity", (503, {}))
    with pytest.raises(GlowmarktApiError):
        run(client.get_virtual_entities())


def test_two_meters_with_the_same_classifier_last_one_wins(client, session):
    """Edge case (seen on a real account showing two gas meters in Bright, one
    dead): resources are keyed by classifier, so a second gas.consumption
    resource silently replaces the first. Which one wins depends only on the
    order the API lists them in."""
    session.route("GET", "/virtualentity", (200, [{"veId": "ve1"}]))
    session.route("GET", "/virtualentity/ve1/resources", (200, {"resources": [
        {"resourceId": "gas-live", "classifier": "gas.consumption"},
        {"resourceId": "gas-dead", "classifier": "gas.consumption"},
    ]}))
    resources = run(client.discover_resources())
    assert resources["gas.consumption"]["resource_id"] == "gas-dead"


def test_test_connection(client, session):
    session.route("GET", "/virtualentity", (200, [{"veId": "ve1"}]))
    session.route("GET", "/virtualentity/ve1/resources", (200, {"resources": [
        {"resourceId": "r1", "classifier": "electricity.consumption"}]}))
    assert run(client.test_connection()) is True


def test_test_connection_false_on_auth_failure_or_no_resources(client, session):
    session.route("POST", "/auth", (401, {}))
    assert run(client.test_connection()) is False

    ok_auth(session)
    session.route("GET", "/virtualentity", (200, []))
    assert run(GlowmarktApiClient("u", "p", session).test_connection()) is False


# --- one day of readings -----------------------------------------------------

def test_day_reading_excludes_the_inclusive_to_boundary_row(client, session):
    session.route("GET", READINGS, lambda p, j: (200, {"status": "OK", "data": half_hour_rows(p)}))
    reading = run(client.get_day_reading("res", date(2026, 12, 1)))
    assert len(reading.intervals) == 48
    assert reading.value == pytest.approx(24.0)
    assert reading.day == "2026-12-01"


@pytest.mark.parametrize("day, slots", [
    (date(2026, 3, 29), 46),   # clocks go forward: 23-hour day
    (date(2026, 10, 25), 50),  # clocks go back: 25-hour day
    (date(2026, 6, 1), 48),    # ordinary BST day
])
def test_day_reading_covers_the_whole_uk_day_across_dst(client, session, day, slots):
    session.route("GET", READINGS, lambda p, j: (200, {"status": "OK", "data": half_hour_rows(p)}))
    reading = run(client.get_day_reading("res", day))
    assert len(reading.intervals) == slots
    first = reading.intervals[0][0].astimezone(UK_TZ)
    assert (first.date(), first.hour, first.minute) == (day, 0, 0)


def test_day_reading_ignores_null_values(client, session):
    def rows(p, j):
        data = half_hour_rows(p)
        data[0][1] = None
        return 200, {"status": "OK", "data": data}
    session.route("GET", READINGS, rows)
    reading = run(client.get_day_reading("res", date(2026, 12, 1)))
    assert len(reading.intervals) == 47


@pytest.mark.parametrize("body", [
    {"status": "OK", "data": []},
    {"status": "ERROR", "data": [[1, 1.0]]},
    {"status": "OK"},
])
def test_day_reading_none_when_api_has_no_usable_data(client, session, body):
    session.route("GET", READINGS, (200, body))
    assert run(client.get_day_reading("res", date(2026, 12, 1))) is None


def test_day_reading_none_when_only_zero_placeholders(client, session):
    """Glowmarkt fills not-yet-processed days with zeros."""
    session.route("GET", READINGS, lambda p, j: (200, {"status": "OK", "data": half_hour_rows(p, value=0)}))
    assert run(client.get_day_reading("res", date(2026, 12, 1))) is None


@pytest.mark.parametrize("failure", [(500, {}), connection_error()])
def test_day_reading_none_on_http_or_connection_error(client, session, failure):
    session.route("GET", READINGS, failure if isinstance(failure, tuple) else (lambda p, j: failure))
    assert run(client.get_day_reading("res", date(2026, 12, 1))) is None


def test_daily_reading_walks_back_from_yesterday(client, session, monkeypatch):
    today = datetime.now(UK_TZ).date()
    good_day = today - timedelta(days=2)

    def rows(p, j):
        day = _utc(p["from"]).astimezone(UK_TZ).date()
        return 200, {"status": "OK", "data": half_hour_rows(p, value=1.0 if day == good_day else 0)}

    session.route("GET", READINGS, rows)
    reading = run(client.get_daily_reading("res"))
    assert reading.day == good_day.isoformat()
    asked = [_utc(c[2]["from"]).astimezone(UK_TZ).date() for c in session.calls if c[1].endswith(READINGS)]
    assert asked == [today - timedelta(days=1), good_day]  # never asks for today


def test_daily_reading_none_after_three_empty_days(client, session):
    session.route("GET", READINGS, (200, {"status": "OK", "data": []}))
    assert run(client.get_daily_reading("res")) is None
    assert sum(1 for c in session.calls if c[1].endswith(READINGS)) == 3


# --- history discovery and backfill ------------------------------------------

def _chunk_handler(has_data):
    """P1D probe handler: has_data(chunk_start_uk_date) -> bool."""
    def handler(p, j):
        if p["period"] == "PT30M":
            return 200, {"status": "OK", "data": half_hour_rows(p, value=0.25)}
        start = _utc(p["from"]).astimezone(UK_TZ).date()
        if not has_data(start):
            return 200, {"status": "OK", "data": [[int(_utc(p["from"]).timestamp()), 0]]}
        return 200, {"status": "OK", "data": [[int(_utc(p["from"]).timestamp()) + 86400 * 5, 3.0]]}
    return handler


def test_find_data_start_stops_after_two_empty_chunks(client, session):
    today = datetime.now(UK_TZ).date()
    session.route("GET", READINGS, _chunk_handler(lambda start: start >= today - timedelta(days=60)))
    earliest = run(client._find_data_start("res"))
    probes = [c for c in session.calls if c[1].endswith(READINGS)]
    assert len(probes) == 4  # two chunks with data, then two empty ones
    assert earliest.date() == today - timedelta(days=60) + timedelta(days=5)


def test_find_data_start_none_for_a_resource_without_data(client, session):
    session.route("GET", READINGS, _chunk_handler(lambda start: False))
    assert run(client._find_data_start("res")) is None
    assert sum(1 for c in session.calls if c[1].endswith(READINGS)) == 2


def test_find_data_start_stops_on_connection_error(client, session):
    session.route("GET", READINGS, lambda p, j: connection_error())
    assert run(client._find_data_start("res")) is None
    assert sum(1 for c in session.calls if c[1].endswith(READINGS)) == 1


def test_find_data_start_gives_up_at_the_chunk_limit(client, session, monkeypatch):
    monkeypatch.setattr(api_mod, "CHUNK_PROBE_LIMIT", 3)
    session.route("GET", READINGS, _chunk_handler(lambda start: True))
    run(client._find_data_start("res"))
    assert sum(1 for c in session.calls if c[1].endswith(READINGS)) == 3


def test_available_daily_readings_returns_every_day_oldest_first(client, session):
    today = datetime.now(UK_TZ).date()
    session.route("GET", READINGS, _chunk_handler(lambda start: start > today - timedelta(days=31)))
    readings = run(client.get_available_daily_readings("res"))
    days = [r.day for r in readings]
    assert days == sorted(days)
    assert days[-1] == (today - timedelta(days=1)).isoformat()  # never today
    assert len(days) == 25


def test_available_daily_readings_empty_without_data(client, session):
    session.route("GET", READINGS, _chunk_handler(lambda start: False))
    assert run(client.get_available_daily_readings("res")) == []


def test_get_all_and_available_readings_discover_resources_and_filter(client, session):
    session.route("GET", "/virtualentity", (200, [{"veId": "ve1"}]))
    session.route("GET", "/virtualentity/ve1/resources", (200, {"resources": [
        {"resourceId": "r-elec", "classifier": "electricity.consumption"},
        {"resourceId": "r-cost", "classifier": "electricity.consumption.cost"}]}))
    session.route("GET", READINGS, _chunk_handler(lambda start: False))

    latest = run(client.get_all_readings())
    assert set(latest) == {"electricity.consumption", "electricity.consumption.cost"}

    history = run(client.get_available_readings({"electricity.consumption"}))
    assert set(history) == {"electricity.consumption"}
    assert set(run(client.get_available_readings())) == set(latest)
