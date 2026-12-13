"""What the Energy dashboard depends on, checked against Home Assistant's real recorder
and statistics compiler:
1. HA's running sum for the sensor lines up with the imported hourly history (no phantom
   usage in the hour after the imports, no negative bars),
2. the sensor never decreases (HA treats a drop as a meter reset and adds the whole value
   again),
3. nothing is counted twice, however polls, rechecks and compiles interleave.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState

from conftest import ELEC, ELEC_ENTITY, ENTRY_ID, UK_TZ, ago, reading
from custom_components.hildebrand_glow.coordinator import GlowmarktDataUpdateCoordinator

STORE_KEY = f"hildebrand_glow_{ENTRY_ID}_cumulative"


def stored(hass_storage, data):
    hass_storage[STORE_KEY] = {"version": 1, "minor_version": 1, "key": STORE_KEY, "data": data}


async def test_fresh_install_shows_the_real_total_and_stays_lined_up(energy):
    """The reported bug: the original code showed a multiple of the real total."""
    energy.api.days[ELEC] = {ago(n): 10.0 for n in (3, 2, 1)}
    await energy.setup()

    values = await energy.ticks(24)
    assert values == sorted(values) and min(values) >= 0
    assert values[-1] == pytest.approx(30.0)
    assert values[-12:] == [values[-1]] * 12, "no new data, so rechecks must not move it"
    await energy.assert_lined_up()


async def test_new_day_is_counted_once_however_often_it_is_polled(energy):
    energy.api.days[ELEC] = {ago(n): 10.0 for n in (3, 2)}
    await energy.setup()
    await energy.ticks(3)

    energy.api.days[ELEC][ago(1)] = 7.5
    await energy.ticks(1, recheck=False)  # the new day shows up as the latest reading
    await energy.ticks(6)                 # and is rechecked again and again
    assert energy.value() == pytest.approx(27.5)
    await energy.assert_lined_up()


async def test_missing_day_is_held_flat_then_counted_once_it_arrives(energy):
    """A day Glowmarkt has not processed yet (or a failed fetch) leaves a gap."""
    energy.api.days[ELEC] = {ago(3): 10.0, ago(1): 10.0}
    await energy.setup()
    await energy.ticks(3)
    assert energy.value() == pytest.approx(20.0)

    energy.api.days[ELEC][ago(2)] = 6.0
    await energy.ticks(4)
    assert energy.value() == pytest.approx(26.0)
    await energy.assert_lined_up()


async def test_day_revised_down_later_does_not_reset_the_meter(energy):
    """Glowmarkt occasionally lowers a recent day on a later recheck. Lowering the sensor
    would make HA count the whole total again, so the history is shifted up instead."""
    energy.api.days[ELEC] = {ago(1): 12.0}
    await energy.setup()
    high = (await energy.ticks(3))[-1]

    energy.api.days[ELEC][ago(1)] = 11.0
    values = await energy.ticks(6)
    assert min(values) >= high and values[-1] == pytest.approx(high), "no drop and no creep"
    await energy.assert_lined_up()


async def test_history_never_goes_backwards_through_new_and_revised_days(energy):
    energy.api.days[ELEC] = {ago(n): 8.0 for n in (4, 3, 2)}
    await energy.setup()
    await energy.ticks(1)  # HA compiles the sensor for the first time
    for step in range(9):
        if step == 3:
            energy.api.days[ELEC][ago(1)] = 9.0   # a new day arrives
        if step == 6:
            energy.api.days[ELEC][ago(1)] = 8.5   # and is revised down
        await energy.tick()
        await energy.assert_lined_up()


async def test_compiler_ahead_of_the_history_never_pushes_the_sensor_down(energy, hass_storage):
    """The live bug's end state: HA's sum got far ahead of the imported history."""
    await energy.leftover_statistics(4.55, 13.95, 200.0)
    stored(hass_storage, {ELEC: {"day": None, "cumulative": 200.0}})
    energy.api.days[ELEC] = {ago(n): 19.455 for n in (3, 2, 1)}
    await energy.setup()

    values = await energy.ticks(8)
    assert min(values) >= 200.0 and values == sorted(values)
    assert values[-1] == pytest.approx(values[0]), "must not drift hour after hour"
    await energy.assert_lined_up()


@pytest.mark.parametrize("old_value", [24.005, -233.46], ids=["upgrade", "drifted-negative"])
async def test_install_running_the_old_code_settles_after_upgrading(energy, hass_storage, old_value):
    """An install that ran the original code: its store holds the old running total (on
    a real install it had drifted to -233.46; HA ignores negative values)."""
    await energy.leftover_statistics(4.55, 24.005)
    stored(hass_storage, {ELEC: {"day": None, "cumulative": old_value}})
    energy.api.days[ELEC] = {ago(n): 19.455 for n in (3, 2, 1)}
    await energy.setup()

    values = await energy.ticks(8)
    assert min(values) >= 0
    assert values[2:] == [values[2]] * 6, "one correction at most, then it holds"
    await energy.assert_lined_up()


async def test_re_added_integration_inherits_old_statistics_but_starts_clean(energy):
    """Removing and re-adding the integration gives a fresh store, but the sensor gets its
    old entity_id back and with it the old statistics (here ending in a drop, which HA
    compiled as a reset)."""
    await energy.leftover_statistics(4.55, 24.005, 2.0)
    energy.api.days[ELEC] = {ago(n): 19.455 for n in (3, 2, 1)}
    await energy.setup()

    values = await energy.ticks(6)
    assert min(values) >= 0 and values == sorted(values)
    await energy.assert_lined_up()


async def test_history_backfill_longer_than_the_recent_window(energy):
    """On first setup the backfill imports all available history in the background,
    reaching further back than the regular sync's 14-day window. It must actually run
    (the original code started it before the sensor existed and never retried), and the
    sensor must end up at the full total, lined up with the backfilled history."""
    days = {ago(n): 10.0 for n in range(20, 0, -1)}
    energy.api.days[ELEC] = dict(days)
    energy.api.history = {ELEC: [reading(d, kwh) for d, kwh in sorted(days.items())]}
    await energy.setup()

    values = await energy.ticks(6)
    assert energy.coordinator._cumulative.get("_backfilled") is True
    assert values == sorted(values)
    assert values[-1] == pytest.approx(200.0)
    await energy.assert_lined_up()


async def test_backfill_runs_once(energy):
    energy.api.days[ELEC] = {ago(1): 5.0}
    energy.api.history = {ELEC: [reading(ago(1), 5.0)]}
    await energy.setup()
    await energy.ticks(4)
    assert energy.api.calls.count("history") == 1


@pytest.mark.parametrize("gap_days", [0, 10, 40])
async def test_new_days_continue_from_existing_history_even_after_a_long_gap(energy, gap_days):
    """Days with no bookkeeping must continue from the recorded total before them, also
    after HA or the API was down for weeks; restarting from 0 would be a huge negative bar."""
    await energy.setup()
    first_new = ago(3)
    end = datetime(first_new.year, first_new.month, first_new.day, tzinfo=UK_TZ) - timedelta(days=gap_days)
    end = end.astimezone(timezone.utc)
    meta = energy.coordinator._metadata_for(ELEC_ENTITY)
    async_import_statistics(energy.hass, meta, [
        {"start": end - timedelta(hours=h), "state": 0.0, "sum": 500.0} for h in range(24, 0, -1)
    ])

    energy.api.days[ELEC] = {ago(n): 10.0 for n in (3, 2, 1)}
    await energy.ticks(3)
    history = await energy.history_sums()
    assert all(b >= a - 1e-9 for a, b in zip(history, history[1:]))
    assert history[-1] == pytest.approx(530.0)


async def test_only_days_with_data_are_tracked_and_old_ones_are_pruned(energy, hass_storage):
    stale = ago(40).isoformat()
    stored(hass_storage, {f"{ELEC}_days": {stale: {"start": 0.0, "end": 1.0}}})
    energy.api.days[ELEC] = {ago(1): 3.0}  # nothing for the 13 days before it
    await energy.setup()
    await energy.ticks(1)
    assert list(energy.coordinator._cumulative[f"{ELEC}_days"]) == [ago(1).isoformat()]


async def test_restart_does_not_wait_on_the_recorder_and_stays_lined_up(energy):
    """The reported startup bug: while HA is starting, the recorder does not work through
    its queue until startup is over, and startup waits for this entry's setup. Waiting on
    the recorder in the first refresh deadlocked until the bootstrap timeout cancelled the
    setup. Setup must finish without touching the recorder, keep the sensor's last value,
    and do the sync once HA has started."""
    energy.api.days[ELEC] = {ago(n): 10.0 for n in (3, 2)}
    await energy.setup()
    await energy.ticks(6)
    before = energy.value()
    assert before == pytest.approx(20.0)

    # restart: unload, then set up again while HA is starting
    assert await energy.hass.config_entries.async_unload(energy.entry.entry_id)
    await energy.hass.async_block_till_done()
    energy.api.days[ELEC][ago(1)] = 4.0  # a new day arrived while HA was down
    energy.api.calls.clear()
    energy.hass.set_state(CoreState.starting)

    async def recorder_unavailable(self):
        raise AssertionError("waited on the recorder during startup")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(GlowmarktDataUpdateCoordinator, "_recorder_caught_up", recorder_unavailable)
        assert await energy.hass.config_entries.async_setup(energy.entry.entry_id)
        await energy.hass.async_block_till_done()
        assert energy.entry.state is ConfigEntryState.LOADED
        assert energy.value() == pytest.approx(before), "the last value is kept while starting"
        assert not any(c.startswith("day ") or c == "history" for c in energy.api.calls)

    # HA finishes starting a little later (time passes, as it does in a real startup;
    # with the clock frozen the startup state and the synced one would share a timestamp)
    # and the deferred refresh syncs the new day, counted once
    energy.freezer.tick(timedelta(minutes=1))
    energy.hass.set_state(CoreState.running)
    energy.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await energy.hass.async_block_till_done(wait_background_tasks=True)
    await energy.compile()
    assert energy.value() == pytest.approx(24.0)
    values = await energy.ticks(6)
    assert values == [pytest.approx(24.0)] * 6
    await energy.assert_lined_up()
