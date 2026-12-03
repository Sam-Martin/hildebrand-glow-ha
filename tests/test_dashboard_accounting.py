"""End-to-end accounting: the coordinator syncs, then Home Assistant's
statistics compiler compiles the sensor's new value, over and over.

What the Energy dashboard needs, and these tests check:
1. the compiler's running sum lines up with the imported hourly history (so
   the hour after the imports shows no phantom usage),
2. the sensor never decreases (a decrease is a meter reset to the compiler),
3. nothing is counted twice, however polls and compiles interleave.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from conftest import run
from custom_components.hildebrand_glow import coordinator as coord_mod
from custom_components.hildebrand_glow.api import UK_TZ, DailyReading
from fakes import FakeApi, FakeRecorder, FakeRegistry, entity_id_for

ELEC = "electricity.consumption"
ENTITY = entity_id_for(ELEC)


@pytest.fixture
def world(monkeypatch):
    recorder = FakeRecorder()
    monkeypatch.setattr(coord_mod, "async_import_statistics", recorder.async_import_statistics)
    monkeypatch.setattr(coord_mod, "statistics_during_period", recorder.statistics_during_period)
    monkeypatch.setattr(coord_mod, "get_instance", recorder.get_instance)
    monkeypatch.setattr(coord_mod.er, "async_get", lambda hass: FakeRegistry())
    api = FakeApi({ELEC: "res-elec"})
    coordinator = coord_mod.GlowmarktDataUpdateCoordinator(hass=object(), api_client=api, tariff_config={}, entry_id="entry1")
    coordinator._resources = {ELEC: {"resource_id": "res-elec"}}
    return coordinator, recorder, api


def today():
    return datetime.now(UK_TZ).date()


def sensor_value(coordinator):
    return (coordinator._cumulative or {}).get(ELEC, {}).get("cumulative")


def imported_total(recorder):
    table = recorder.hourly.get(ENTITY, {})
    return table[max(table)] if table else None


def sync(coordinator, recheck=True, new_day=None):
    latest = DailyReading(day=new_day.isoformat(), value=0, intervals=[]) if new_day else None
    run(coordinator._sync_recent_days(ELEC, recheck, latest))


def compile_(coordinator, recorder):
    recorder.compile(ENTITY, sensor_value(coordinator))


def assert_aligned(coordinator, recorder):
    assert recorder.compiled_sum(ENTITY) == pytest.approx(imported_total(recorder), abs=1e-3)


def test_fresh_install_lines_up_and_stays_lined_up(world):
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 10.0 for n in (3, 2, 1)}

    sync(coordinator)
    compile_(coordinator, recorder)  # first state ever: compiler starts its sum at 0
    sync(coordinator)
    compile_(coordinator, recorder)
    assert_aligned(coordinator, recorder)

    values = [sensor_value(coordinator)]
    for _ in range(24):  # a day of hourly rechecks, each followed by compiles
        sync(coordinator)
        compile_(coordinator, recorder)
        compile_(coordinator, recorder)
        values.append(sensor_value(coordinator))
        assert_aligned(coordinator, recorder)
    assert values == sorted(values), "sensor must never decrease"
    assert values[-1] == pytest.approx(values[0]), "no new data, so nothing should move"


def test_new_day_is_counted_once_even_if_polls_outrun_the_compiler(world):
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 10.0 for n in (3, 2)}
    sync(coordinator); compile_(coordinator, recorder)
    sync(coordinator); compile_(coordinator, recorder)
    before = recorder.compiled_sum(ENTITY)

    yesterday = today() - timedelta(days=1)
    api.days[ELEC][yesterday] = 7.5
    sync(coordinator, recheck=False, new_day=yesterday)
    sync(coordinator)          # a second poll before the compiler has run
    sync(coordinator)          # and a third
    compile_(coordinator, recorder)

    assert recorder.compiled_sum(ENTITY) == pytest.approx(before + 7.5)
    assert_aligned(coordinator, recorder)


def test_compiler_ahead_of_imports_never_pushes_the_sensor_down(world):
    """The situation behind the live bug: the compiler's sum got ahead of the
    imported history. The sensor must not be lowered (the compiler would treat
    that as a meter reset and add the whole value again)."""
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    recorder.compile(ENTITY, 4.55)
    recorder.compile(ENTITY, 13.95)
    recorder.compile(ENTITY, 200.0)   # compiler far ahead of anything imported
    coordinator._cumulative = {ELEC: {"day": None, "cumulative": 200.0}}

    values = []
    for _ in range(12):
        sync(coordinator)
        compile_(coordinator, recorder)
        values.append(sensor_value(coordinator))
    assert min(values) >= 200.0
    assert values == sorted(values)
    assert values[-1] == pytest.approx(values[0]), "must not drift hour after hour"
    assert_aligned(coordinator, recorder)  # history shifted up instead of leaving a gap


def test_install_that_already_drifted_negative_recovers(world):
    """An install hit by the original bug: sensor at -233.46, compiler sum
    stuck where it was when the values went negative (HA ignores negatives)."""
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    recorder.compile(ENTITY, 4.55)
    recorder.compile(ENTITY, 24.005)
    coordinator._cumulative = {ELEC: {"day": None, "cumulative": -233.46}}

    for _ in range(3):
        sync(coordinator)
        compile_(coordinator, recorder)
    assert sensor_value(coordinator) >= 0
    assert_aligned(coordinator, recorder)

    settled = sensor_value(coordinator)
    for _ in range(6):
        sync(coordinator)
        compile_(coordinator, recorder)
    assert sensor_value(coordinator) == pytest.approx(settled)


def test_late_partial_day_correction_down_does_not_reset_the_meter(world):
    """Glowmarkt occasionally revises a recent day down on a later recheck."""
    coordinator, recorder, api = world
    y = today() - timedelta(days=1)
    api.days[ELEC] = {y: 12.0}
    for _ in range(3):
        sync(coordinator); compile_(coordinator, recorder)
    high = sensor_value(coordinator)

    api.days[ELEC][y] = 11.0
    sync(coordinator); compile_(coordinator, recorder)
    assert sensor_value(coordinator) >= high
    assert_aligned(coordinator, recorder)
    for _ in range(5):  # and it stays lined up without creeping
        sync(coordinator); compile_(coordinator, recorder)
        assert_aligned(coordinator, recorder)
    assert sensor_value(coordinator) == pytest.approx(high)


def test_hourly_history_never_goes_backwards(world):
    """Whatever the sequence, the imported hourly sums must never decrease:
    a decrease shows as negative usage on the Energy dashboard."""
    coordinator, recorder, api = world
    y = today() - timedelta(days=1)
    api.days[ELEC] = {today() - timedelta(days=n): 8.0 for n in (4, 3, 2)}
    for step in range(10):
        if step == 3:
            api.days[ELEC][y] = 9.0          # a new day arrives
        if step == 6:
            api.days[ELEC][y] = 8.5          # and is revised down
        sync(coordinator)
        compile_(coordinator, recorder)
        sums = [v for _, v in sorted(recorder.hourly[ENTITY].items())]
        assert all(b >= a - 1e-9 for a, b in zip(sums, sums[1:]))


def test_fresh_install_sensor_shows_the_real_total_not_a_multiple(world):
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 10.0 for n in (3, 2, 1)}
    sync(coordinator)
    assert sensor_value(coordinator) == 0.0   # until the compiler has seen the sensor
    compile_(coordinator, recorder)
    sync(coordinator)
    compile_(coordinator, recorder)
    assert sensor_value(coordinator) == pytest.approx(30.0)
    assert_aligned(coordinator, recorder)


def test_re_added_integration_with_leftover_statistics_recovers(world):
    """Removing and re-adding the integration gives a fresh store, but the
    sensor usually gets its old entity_id back, and Home Assistant keeps that
    entity's old statistics (here: compiled to 24.005, then the -233 drift that
    HA ignored). The new sensor must start at 0, never go negative, and line up."""
    coordinator, recorder, api = world
    api.days[ELEC] = {today() - timedelta(days=n): 19.455 for n in (3, 2, 1)}
    recorder.compile(ENTITY, 4.55)
    recorder.compile(ENTITY, 24.005)
    recorder.compile(ENTITY, 2.0)     # an old value lower than the last: compiled as a reset
    values = []
    for _ in range(6):
        sync(coordinator)
        values.append(sensor_value(coordinator))
        compile_(coordinator, recorder)
    assert values[0] == 0.0
    assert min(values) >= 0 and values == sorted(values)
    assert_aligned(coordinator, recorder)


def test_history_backfill_finishing_first_does_not_double_the_sensor(world):
    coordinator, recorder, api = world
    days = {today() - timedelta(days=n): 10.0 for n in range(5, 0, -1)}
    api.days[ELEC] = dict(days)
    from fakes import day_reading
    api.history = {ELEC: [day_reading(d, kwh) for d, kwh in sorted(days.items())]}

    run(coordinator._async_backfill_history())   # background import wins the race
    for _ in range(3):
        sync(coordinator)
        compile_(coordinator, recorder)
    assert sensor_value(coordinator) == pytest.approx(50.0)
    assert_aligned(coordinator, recorder)


def _seed_history(recorder, end_day, total, hours=24):
    """Hourly rows (imported or compiled earlier) ending at the start of `end_day`."""
    from custom_components.hildebrand_glow.api import UK_TZ as tz
    from datetime import timezone as utc_tz
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=tz).astimezone(utc_tz.utc)
    table = recorder.hourly.setdefault(ENTITY, {})
    for h in range(hours, 0, -1):
        table[end - timedelta(hours=h)] = total


@pytest.mark.parametrize("gap_days", [0, 10, 40])
def test_new_days_continue_from_existing_history_even_after_a_long_gap(world, gap_days):
    """Days with no bookkeeping (e.g. scrolling into the window) must continue
    from the recorded total before them, also after HA or the API was down for
    weeks, never restart from 0."""
    coordinator, recorder, api = world
    first_new = today() - timedelta(days=3)
    _seed_history(recorder, first_new - timedelta(days=gap_days), 500.0)
    api.days[ELEC] = {today() - timedelta(days=n): 10.0 for n in (3, 2, 1)}
    sync(coordinator)
    sums = [v for _, v in sorted(recorder.hourly[ENTITY].items())]
    assert all(b >= a - 1e-9 for a, b in zip(sums, sums[1:])), "history must not drop"
    assert sums[-1] == pytest.approx(530.0)
