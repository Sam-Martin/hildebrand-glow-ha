"""Data update coordinator for Hildebrand Glow integration."""
from __future__ import annotations
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import async_import_statistics, statistics_during_period
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from .api import UK_TZ, DailyReading, GlowmarktApiClient, GlowmarktApiError, GlowmarktAuthError
from .const import DOMAIN, DEFAULT_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)

# Classifiers whose readings represent a single day's usage, not a running
# total. Their sensors use state_class total_increasing, which HA's Energy
# dashboard statistics treat as a cumulative meter reading -- so they need a
# persisted running counter (see _accumulate), not the raw daily value.
CUMULATIVE_CLASSIFIERS = ("electricity.consumption", "gas.consumption")
CUMULATIVE_STORAGE_VERSION = 1
# Every poll makes sure each of the last RECENT_DAYS complete (UK-local) days is
# in the statistics, so a day whose fetch failed or arrived late is picked up on
# a later poll. The last RECENT_RECHECK_DAYS are also re-read about once an hour,
# so a day that was only partly there when first imported gets corrected.
RECENT_DAYS = 14
RECENT_RECHECK_DAYS = 3

class GlowmarktDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Glowmarkt data."""

    def __init__(self, hass: HomeAssistant, api_client: GlowmarktApiClient, tariff_config: dict[str, float], entry_id: str) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=DEFAULT_SCAN_INTERVAL)
        self.api_client = api_client
        self.tariff_config = tariff_config
        self._entry_id = entry_id
        self._resources: dict[str, dict[str, Any]] = {}
        self._last_readings: dict[str, DailyReading] = {}  # Cache last known good readings
        self._store: Store = Store(hass, CUMULATIVE_STORAGE_VERSION, f"{DOMAIN}_{entry_id}_cumulative")
        self._cumulative: dict[str, Any] | None = None
        self._cumulative_lock = asyncio.Lock()
        self._backfill_started = False
        self._last_recent_check: datetime | None = None
        self._unsub_started: CALLBACK_TYPE | None = None

    async def _async_load_cumulative(self) -> None:
        async with self._cumulative_lock:
            if self._cumulative is None:
                self._cumulative = await self._store.async_load() or {}

    def _defer_until_started(self) -> None:
        """Refresh again (with the full sync) as soon as Home Assistant has started."""
        if self._unsub_started is not None:
            return

        async def _started(_hass: HomeAssistant) -> None:
            self._unsub_started = None
            await self.async_request_refresh()

        self._unsub_started = async_at_started(self.hass, _started)

    async def async_shutdown(self) -> None:
        if self._unsub_started is not None:
            self._unsub_started()
            self._unsub_started = None
        await super().async_shutdown()

    def _entity_id_for(self, classifier: str) -> str | None:
        registry = er.async_get(self.hass)
        unique_id = f"{self._entry_id}_{classifier}"
        return registry.async_get_entity_id("sensor", DOMAIN, unique_id)

    @staticmethod
    def _metadata_for(entity_id: str) -> StatisticMetaData:
        return StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=None,
            source="recorder",
            statistic_id=entity_id,
            unit_class=None,
            unit_of_measurement="kWh",
        )

    def _import_hourly_statistics(self, entity_id: str, reading: DailyReading, baseline: float) -> float:
        """Replace this entity's long-term stats for `reading`'s day with its
        real hour-by-hour breakdown, instead of leaving whatever the normal
        state-based compiler recorded there (a single lump on whichever hour
        the coordinator happened to poll and notice the new day).

        Returns the running cumulative total after this day, which becomes
        the baseline for the next day.
        """
        hourly: dict[datetime, float] = {}
        for ts, value in reading.intervals:
            hour_start = ts.replace(minute=0, second=0, microsecond=0)
            hourly[hour_start] = hourly.get(hour_start, 0.0) + value

        running = baseline
        stats: list[StatisticData] = []
        for hour_start in sorted(hourly):
            running += hourly[hour_start]
            stats.append(StatisticData(start=hour_start, state=round(hourly[hour_start], 3), sum=round(running, 3)))

        async_import_statistics(self.hass, self._metadata_for(entity_id), stats)
        return round(running, 3)

    async def _accumulate(self, classifier: str, reading: DailyReading) -> float:
        """Add one day's reading to classifier's persisted running total,
        importing its real hourly breakdown at the same time -- once per
        distinct day, since the coordinator polls every 5 minutes and would
        otherwise redo this on every poll until the API's window rolls over
        to the next day.

        Guarded by _cumulative_lock since backfill (see below) mutates the
        same persisted dict concurrently, in a background task.
        """
        async with self._cumulative_lock:
            if self._cumulative is None:
                self._cumulative = await self._store.async_load() or {}

            entry = self._cumulative.get(classifier, {"day": None, "cumulative": 0.0})
            if entry["day"] == reading.day:
                return entry["cumulative"]

            entity_id = self._entity_id_for(classifier)
            if entity_id is None:
                # Entity not registered yet (e.g. the very first refresh,
                # before platforms are forwarded) -- fall back to a plain
                # add for now and let the hourly breakdown be corrected by
                # the backfill pass once the entity exists.
                _LOGGER.debug("No entity registered yet for %s, deferring hourly import", classifier)
                new_cumulative = round(entry["cumulative"] + reading.value, 3)
            else:
                new_cumulative = self._import_hourly_statistics(entity_id, reading, entry["cumulative"])

            self._cumulative[classifier] = {"day": reading.day, "cumulative": new_cumulative}
            await self._store.async_save(self._cumulative)
            return new_cumulative

    async def _recorder_caught_up(self) -> None:
        """Wait until the recorder has written everything queued so far.
        async_import_statistics only queues its rows, so without this a read straight
        after an import (e.g. the first sync after the history backfill) can see only
        part of it and pick up a stale total."""
        await get_instance(self.hass).async_block_till_done()

    async def _recorded_sum_before(self, entity_id: str, when: datetime, period: str = "hour") -> float | None:
        """The statistics' running `sum` at the last `period` row before `when`,
        or None if there is none: the baseline a re-imported day continues from.
        (How the sensor lines up with HA's own compiler is _compiler_offset's job.)
        """
        # Look back a week first (the usual case), then much further: after a long
        # gap (HA switched off, or the API supplying nothing for weeks) a short window
        # finds nothing and the history would restart from 0, a large negative step.
        await self._recorder_caught_up()
        for lookback in ((7, 400) if period == "hour" else (7,)):
            rows = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, when - timedelta(days=lookback), when, {entity_id}, period, None, {"sum"}
            )
            for row in reversed(rows.get(entity_id) or []):
                if row.get("sum") is not None:
                    return float(row["sum"])
        return None

    def _replay(self, entity_id: str, plan: list, baseline: float, days: dict[str, Any], today_uk, now: datetime) -> float:
        """Import `plan` (days with their readings, or None for a day with no data
        yet) as a running total from `baseline`, then hold today flat at the end
        total. Records each imported day's start/end in `days`. Returns the end total."""
        running = baseline
        for day, reading in plan:
            if reading is None:
                # no data for this day yet: hold the total flat until it arrives
                _LOGGER.debug("%s: no data for %s yet (or the fetch failed); will try again", entity_id, day)
                self._import_flat(entity_id, self._uk_day_start(day), self._uk_day_start(day + timedelta(days=1)), running)
                continue
            start_sum = running
            running = self._import_hourly_statistics(entity_id, reading, running)
            days[day.isoformat()] = {"start": round(start_sum, 3), "end": running}
        # today so far (no data until the API catches up): flat at the end total
        self._import_flat(entity_id, self._uk_day_start(today_uk), now.replace(minute=0, second=0, microsecond=0), running)
        return running

    async def _compiler_offset(self, entity_id: str, when: datetime) -> float | None:
        """How far Home Assistant's statistics sum is from the sensor's value
        (sum - state of the latest 5-minute row before `when`), or None if the
        compiler has not recorded this sensor yet."""
        await self._recorder_caught_up()
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, when - timedelta(days=7), when, {entity_id}, "5minute", None, {"state", "sum"}
        )
        for row in reversed(rows.get(entity_id) or []):
            if row.get("sum") is not None and row.get("state") is not None:
                return float(row["sum"]) - float(row["state"])
        return None

    def _import_flat(self, entity_id: str, start: datetime, end: datetime, cumulative: float) -> None:
        """Write every hour from `start` up to (not including) `end` as zero
        usage at `cumulative`, so the running sum stays continuous across hours
        whose real data hasn't arrived (yet). They are overwritten with the real
        breakdown when that day is imported.
        """
        hours = int((end - start).total_seconds() // 3600)
        if hours <= 0:
            return
        rows = [StatisticData(start=start + timedelta(hours=h), state=0.0, sum=round(cumulative, 3)) for h in range(hours)]
        async_import_statistics(self.hass, self._metadata_for(entity_id), rows)

    @staticmethod
    def _uk_day_start(day) -> datetime:
        """A UK-local date's midnight, in UTC."""
        return datetime(day.year, day.month, day.day, tzinfo=UK_TZ).astimezone(timezone.utc)

    async def _sync_recent_days(self, classifier: str, recheck: bool, latest: DailyReading | None) -> None:
        """Import each of the last RECENT_DAYS days that is missing (and, on the
        hourly recheck, each of the last RECENT_RECHECK_DAYS), oldest first.

        Runs when the API reports a day not yet imported, or on the hourly
        recheck -- not on every 5-minute poll, so a resource with no data (some
        gas meters) isn't asked for 14 days of history every few minutes.

        A day whose fetch fails is not marked as done, so a later recheck tries
        it again. Once one day is (re)imported, every later day in the window
        follows it so the running sum stays continuous: a day with no data yet
        is held flat, and so are the hours after the last complete day up to
        now. Each imported day remembers the sum it started from, so it can be
        re-imported later without counting anything twice; a day imported for
        the first time starts from the sum the recorder already holds.
        """
        resource = self._resources.get(classifier)
        entity_id = self._entity_id_for(classifier)
        if resource is None or entity_id is None:
            return
        async with self._cumulative_lock:
            if self._cumulative is None:
                self._cumulative = await self._store.async_load() or {}
            days: dict[str, Any] = self._cumulative.setdefault(f"{classifier}_days", {})
            if not recheck and (latest is None or latest.day in days):
                return

            today_uk = datetime.now(UK_TZ).date()
            window = [today_uk - timedelta(days=back) for back in range(RECENT_DAYS, 0, -1)]
            first = next((i for i, day in enumerate(window)
                          if day.isoformat() not in days or (recheck and (today_uk - day).days <= RECENT_RECHECK_DAYS)), None)
            if first is None:
                return

            now = datetime.now(timezone.utc)

            # Fetch first, import after: if the history has to be shifted to stay lined
            # up with the compiler (see below) it is replayed without asking the API again.
            baseline: float | None = None
            plan: list[tuple[Any, DailyReading | None]] = []
            for day in window[first:]:
                reading = await self.api_client.get_day_reading(resource["resource_id"], day)
                if baseline is None:
                    if reading is None:
                        continue                  # nothing imported yet: earlier days are left as they are
                    known = days.get(day.isoformat())
                    if isinstance(known, dict):
                        baseline = known["start"]
                    else:
                        baseline = await self._recorded_sum_before(entity_id, self._uk_day_start(day))
                        if baseline is None:
                            # Nothing recorded before this day, so the history starts here.
                            # (Seeding from the latest recorded sum instead counted these
                            # days twice when a backfill had already imported them.) The
                            # sensor is lined up with the compiler separately, below.
                            baseline = 0.0
                plan.append((day, reading))

            if baseline is None:
                return

            # Set the sensor so Home Assistant's own statistics compiler ends up at the
            # same running total as the imported history. The compiler's sum and the
            # sensor's value differ by a fixed offset (sum - state of its latest 5-minute
            # row), so the value that lines them up is `running - offset`. That target is
            # the same however often this runs and whether or not the compiler has caught
            # up yet, so nothing is counted twice.
            # The value is never lowered: the compiler treats any drop in a
            # total_increasing sensor as a meter reset and would add the whole new value
            # again. If lining up would need a drop (the compiler is ahead, e.g. after the
            # API revised a day down), the re-imported history is shifted up instead:
            # one blip where this window starts, rather than a gap that shows up as
            # phantom usage in the newest hour on every recheck.
            # A sensor this store has never reported (a new install, or the integration
            # removed and added back, which usually reuses the old entity_id and so
            # inherits its old statistics) starts at 0, and nothing is ever below 0:
            # the compiler starts or resets its sum from the value it sees, so starting
            # at 0 lets the next sync show the real total with the sums lined up, while
            # an offset read from someone else's leftover rows could be anything.
            running = self._replay(entity_id, plan, baseline, days, today_uk, now)
            old_value = self._cumulative.get(classifier, {}).get("cumulative")
            offset = None if old_value is None else await self._compiler_offset(entity_id, now)
            if offset is None:
                target = 0.0
            else:
                target = running - offset
                if target < old_value - 0.0005:
                    running = self._replay(entity_id, plan, baseline + (old_value - target), days, today_uk, now)
                    target = running - offset
            new_value = round(max(0.0, target if old_value is None else max(old_value, target)), 3)
            for old in [d for d in days if d < window[0].isoformat()]:
                del days[old]
            imported = [day.isoformat() for day, reading in plan if reading is not None]
            self._cumulative[classifier] = {"day": max(days) if days else None, "cumulative": new_value}
            await self._store.async_save(self._cumulative)
            _LOGGER.debug("%s: imported %s", classifier, ", ".join(imported))

    async def _async_backfill_history(self) -> None:
        """One-time import of every available day of real hourly data, so
        existing Energy dashboard history looks right immediately instead of
        only newly-arriving days getting the accurate breakdown. How far
        back this reaches depends entirely on how much history Glowmarkt
        actually has for the account (see api.get_available_daily_readings).

        Runs as a background task (see _async_update_data) rather than
        blocking the coordinator's first refresh: how much history exists
        varies wildly per account, and blocking HA's startup on possibly
        many months of day-by-day API calls would be a bad experience for
        anyone whose account has more history than this was tested against.
        """
        async with self._cumulative_lock:
            if self._cumulative is None:
                self._cumulative = await self._store.async_load() or {}
            if self._cumulative.get("_backfilled"):
                return

        # The first refresh (which starts this task) runs before the sensor platform has
        # registered its entities. Check before fetching: the fetch can mean months of
        # API calls, wasted if the import then has nowhere to go.
        if any(self._entity_id_for(c) is None for c in CUMULATIVE_CLASSIFIERS):
            _LOGGER.debug("Sensors not registered yet, deferring history backfill")
            self._backfill_started = False  # retry on the next poll
            return

        # Only the two consumption classifiers feed total_increasing
        # sensors and need this -- restricting to them (rather than every
        # discovered resource) avoids also walking the full history of
        # unrelated cost resources, which can be far longer and needlessly
        # slow (one account seen with real cost data going back over 9
        # months, vs. under 2 weeks of consumption data).
        by_classifier = await self.api_client.get_available_readings(set(CUMULATIVE_CLASSIFIERS))

        async with self._cumulative_lock:
            for classifier in CUMULATIVE_CLASSIFIERS:
                entity_id = self._entity_id_for(classifier)
                if entity_id is None:
                    # (checked above too; an entity could be removed during the fetch)
                    _LOGGER.debug("No entity registered yet for %s, deferring backfill", classifier)
                    self._backfill_started = False
                    return

                # History only: the sensor's own value is left to _sync_recent_days,
                # which lines it up with Home Assistant's compiler. Setting it here
                # would bypass that and, if this runs before the first sync, leave the
                # sensor showing a multiple of the real total.
                baseline = 0.0
                for reading in by_classifier.get(classifier, []):
                    baseline = self._import_hourly_statistics(entity_id, reading, baseline)
                # The recent days' recorded start/end totals may no longer match the
                # history just imported beneath them. Forget them so the resync below
                # takes its baseline from the recorded history instead.
                if by_classifier.get(classifier):
                    self._cumulative.pop(f"{classifier}_days", None)

            self._cumulative["_backfilled"] = True
            await self._store.async_save(self._cumulative)
            # Today's hours and the sensor value belong to _sync_recent_days. Make the
            # next poll resync so the recent days and today line up with the history
            # just imported (writing today here would race with, and clobber, a sync).
            self._last_recent_check = None
            _LOGGER.info(
                "Backfilled hourly statistics history: %s",
                ", ".join(f"{c}={len(r)} day(s)" for c, r in by_classifier.items())
            )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            if not self._resources:
                self._resources = await self.api_client.discover_resources()

            # While Home Assistant is starting, the recorder does not work through its
            # queue until startup has finished, and startup waits for this entry's
            # setup. Anything here that waits on the recorder (the recent-days sync
            # reads the statistics back) would deadlock until bootstrap times out.
            # So while starting, only fetch the latest readings and publish the
            # stored running totals (the values the sensors already showed, so nothing
            # drops or jumps), and do the backfill and the sync once HA has started.
            starting = self.hass.state is not CoreState.running
            if starting:
                self._defer_until_started()

            if not self._backfill_started and not starting:
                self._backfill_started = True
                self.hass.async_create_task(self._async_backfill_history(), name=f"{DOMAIN} history backfill")

            readings = await self.api_client.get_all_readings()

            # Merge with cached readings - only update if we got valid data
            for key, reading in readings.items():
                if reading is not None:
                    self._last_readings[key] = reading
                    _LOGGER.debug("Updated %s to %.3f (day %s)", key, reading.value, reading.day)
                elif key in self._last_readings:
                    _LOGGER.debug("Keeping cached value for %s: %.3f (API returned None)",
                        key, self._last_readings[key].value)

            # Use cached readings for the data
            merged_readings = {k: self._last_readings.get(k) for k in readings.keys()}

            values = {k: (r.value if r is not None else None) for k, r in merged_readings.items()}
            cumulative_readings: dict[str, float | None] = {}
            if starting:
                await self._async_load_cumulative()
            else:
                now = datetime.now(timezone.utc)
                recheck = self._last_recent_check is None or (now - self._last_recent_check) > timedelta(hours=1)
                if recheck:
                    self._last_recent_check = now
            for classifier in CUMULATIVE_CLASSIFIERS:
                if not starting:
                    await self._sync_recent_days(classifier, recheck, merged_readings.get(classifier))
                value = (self._cumulative or {}).get(classifier, {}).get("cumulative")
                # Never publish a negative total. Until the sensor is registered (the
                # first refresh runs before it is) the sync above leaves the stored value
                # alone, and an install hit by the old drift has a negative one stored.
                # Home Assistant compiles a negative state, and the climb back from it
                # would show as that much phantom usage.
                cumulative_readings[classifier] = None if value is None else max(0.0, value)

            data: dict[str, Any] = {"readings": values, "cumulative_readings": cumulative_readings, "resources": self._resources, "costs": {}}

            elec = values.get("electricity.consumption")
            if elec is not None:
                elec_rate = self.tariff_config.get("electricity_rate", 0)
                elec_standing = self.tariff_config.get("electricity_standing_charge", 0)
                data["costs"]["electricity"] = round((elec * elec_rate) + elec_standing, 2)

            gas = values.get("gas.consumption")
            if gas is not None:
                gas_rate = self.tariff_config.get("gas_rate", 0)
                gas_standing = self.tariff_config.get("gas_standing_charge", 0)
                data["costs"]["gas"] = round((gas * gas_rate) + gas_standing, 2)

            data["costs"]["total"] = round(data["costs"].get("electricity", 0) + data["costs"].get("gas", 0), 2)
            data["costs"]["standing_charges_total"] = round(
                self.tariff_config.get("electricity_standing_charge", 0) +
                self.tariff_config.get("gas_standing_charge", 0), 2
            )

            return data

        except GlowmarktAuthError as err:
            raise UpdateFailed(f"Authentication error: {err}") from err
        except GlowmarktApiError as err:
            raise UpdateFailed(f"API error: {err}") from err

    @property
    def resources(self) -> dict[str, dict[str, Any]]:
        return self._resources

    def update_tariff_config(self, tariff_config: dict[str, float]) -> None:
        self.tariff_config = tariff_config

    def clear_daily_cache(self) -> None:
        """Clear the cached readings (call at midnight)."""
        self._last_readings.clear()
        _LOGGER.debug("Cleared daily reading cache")
