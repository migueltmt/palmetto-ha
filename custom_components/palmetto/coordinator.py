"""Data update coordinator for Palmetto.

Each poll (10-15 min by day, 60-120 min at night) makes two calls: live power
and today's totals. Everything else runs on its own slower schedule and in
its own try block, so one failing endpoint never takes down the rest:

* hourly: this week / month totals, alerts, weekly budget, hourly statistics
* daily:  year and lifetime totals, install date
* twice a day (after 1 am and 6 am): yesterday's final totals

On a failed poll the entities keep their last values for STALE_TOLERANCE
before they show as unavailable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import PalmettoAuthError, PalmettoClient, PalmettoError, PalmettoRateLimitError
from .const import (
    BACKFILL_WEEKS_PER_CYCLE,
    BACKOFF_MAX,
    CONF_HOURLY_STATS,
    CONF_NIGHT_INTERVAL,
    CONF_PROPERTY_ID,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DAILY_REFRESH,
    DEFAULT_HOURLY_STATS,
    DEFAULT_NIGHT_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HOURLY_REFRESH,
    LATEST_DATA_REFRESH,
    LATEST_DATA_TIMEOUT,
    STALE_TOLERANCE,
)
from .statistics import HourlyStatistics, extract_hourly

_LOGGER = logging.getLogger(__name__)

# Counters that can only grow within their period.
MONOTONIC_TYPES = ("production", "consumption", "gridConsumption", "gridExport")


@dataclass
class PalmettoData:
    """Everything the entities read."""

    live: dict[str, Any] = field(default_factory=dict)
    flow: dict[str, Any] = field(default_factory=dict)
    today: dict[str, float] = field(default_factory=dict)
    today_date: date | None = None
    yesterday: dict[str, float] = field(default_factory=dict)
    yesterday_date: date | None = None
    yesterday_fetched: datetime | None = None
    week: dict[str, float] = field(default_factory=dict)
    week_start: date | None = None
    month: dict[str, float] = field(default_factory=dict)
    year: dict[str, float] = field(default_factory=dict)
    lifetime: dict[str, float] = field(default_factory=dict)
    alerts: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] | None = None
    install_date: date | None = None
    latest_requested: datetime | None = None
    hourly_updated: datetime | None = None
    daily_updated: datetime | None = None


type PalmettoConfigEntry = ConfigEntry[PalmettoCoordinator]


def _keep_growing(new: dict[str, float], old: dict[str, float], same_period: bool) -> dict[str, float]:
    """Ignore small downward corrections inside the same period.

    Home Assistant treats any drop of a total_increasing sensor as a meter
    reset and would count the whole period again.
    """
    if not same_period or not old:
        return new
    return {
        key: max(value, old.get(key, value)) if key in MONOTONIC_TYPES else value
        for key, value in new.items()
    }


def _due(last: datetime | None, now: datetime, every: timedelta) -> bool:
    return last is None or now - last >= every


def _install_date(projects: list[dict[str, Any]]) -> date | None:
    dates = []
    for project in projects or []:
        if project.get("type") not in (None, "solar"):
            continue
        if created := dt_util.parse_datetime(str(project.get("createdAt", ""))):
            dates.append(dt_util.as_local(created).date())
    return min(dates) if dates else None


class PalmettoCoordinator(DataUpdateCoordinator[PalmettoData]):
    """Polls the Palmetto API politely."""

    config_entry: PalmettoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: PalmettoConfigEntry, client: PalmettoClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        self.property_id: str = entry.data[CONF_PROPERTY_ID]
        self.backoff: timedelta | None = None
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self.section_errors: dict[str, str] = {}
        self.stats = HourlyStatistics(hass, entry.entry_id)
        self.update_interval = self._normal_interval()

    # ---------- scheduling ----------

    @property
    def day_interval(self) -> timedelta:
        return timedelta(minutes=self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))

    @property
    def night_interval(self) -> timedelta:
        return timedelta(minutes=self.config_entry.options.get(CONF_NIGHT_INTERVAL, DEFAULT_NIGHT_INTERVAL))

    @property
    def hourly_stats_enabled(self) -> bool:
        return self.config_entry.options.get(CONF_HOURLY_STATS, DEFAULT_HOURLY_STATS)

    def _is_night(self) -> bool:
        sun = self.hass.states.get("sun.sun")
        return sun is not None and sun.state == "below_horizon"

    def _normal_interval(self) -> timedelta:
        return max(self.day_interval, self.night_interval) if self._is_night() else self.day_interval

    def _start_backoff(self, retry_after: float | None = None) -> None:
        base = self.backoff * 2 if self.backoff else max(self.day_interval, timedelta(minutes=15))
        if retry_after:
            base = max(base, timedelta(seconds=retry_after))
        self.backoff = min(base, BACKOFF_MAX)
        self.update_interval = self.backoff

    # ---------- state for entities ----------

    @property
    def data_fresh(self) -> bool:
        """True while the last good data is recent enough to show."""
        if self.data is None or self.last_success is None:
            return False
        if self.last_update_success:
            return True
        return dt_util.utcnow() - self.last_success <= STALE_TOLERANCE

    @property
    def connection_status(self) -> str:
        if self.last_success is None and self.last_error:
            return "error"
        if not self.last_update_success:
            return "retrying" if self.backoff else "error"
        if self.backoff:
            return "retrying"
        if self.section_errors:
            return "degraded"
        return "ok"

    # ---------- update ----------

    async def _async_refresh(self, *args: Any, **kwargs: Any) -> None:
        await super()._async_refresh(*args, **kwargs)
        if not self.last_update_success:
            # Home Assistant skips listeners on repeated failures; entities
            # still need to re-check whether their last values went stale.
            self.async_update_listeners()

    async def _async_setup(self) -> None:
        """Load stored hourly values before the first refresh."""
        await self.stats.async_load()

    async def _async_update_data(self) -> PalmettoData:
        prev = self.data or PalmettoData()
        now = dt_util.now()
        today = now.date()
        new = PalmettoData(**vars(prev))
        try:
            await self._update_primary(new, prev, now, today)
        except PalmettoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PalmettoRateLimitError as err:
            self._fail(err, err.retry_after)
            raise UpdateFailed(f"{err} - waiting {self.backoff} before trying again") from err
        except PalmettoError as err:
            self._fail(err)
            raise UpdateFailed(f"{err} - waiting {self.backoff} before trying again") from err

        new_day = prev.hourly_updated is None or prev.hourly_updated.date() != today
        sections = []
        if new_day or _due(prev.hourly_updated, now, HOURLY_REFRESH):
            sections.append(("hourly", self._update_hourly))
        if new_day or _due(prev.daily_updated, now, DAILY_REFRESH):
            sections.append(("daily", self._update_daily))
        if self._yesterday_due(prev, now):
            sections.append(("yesterday", self._update_yesterday))
        if self.hourly_stats_enabled and (new_day or _due(prev.hourly_updated, now, HOURLY_REFRESH)):
            sections.append(("statistics", self._update_statistics))

        rate_limited: PalmettoRateLimitError | None = None
        for name, func in sections:
            try:
                await func(new, prev, now, today)
                self.section_errors.pop(name, None)
            except PalmettoAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except PalmettoRateLimitError as err:
                self.section_errors[name] = str(err)
                rate_limited = err
                _LOGGER.warning("Palmetto asked to slow down while updating %s: %s", name, err)
                break  # don't make more calls this cycle
            except PalmettoError as err:
                self.section_errors[name] = str(err)
                _LOGGER.warning("Palmetto %s data not updated: %s", name, err)
            except Exception as err:  # noqa: BLE001 - never let one section break the rest
                self.section_errors[name] = f"{type(err).__name__}: {err}"
                _LOGGER.exception("Unexpected error updating Palmetto %s data", name)

        self.last_success = dt_util.utcnow()
        self.last_error = None
        if rate_limited:
            self._start_backoff(rate_limited.retry_after)
        else:
            self.backoff = None
            self.update_interval = self._normal_interval()

        # Persist the refresh token if Palmetto ever rotates it.
        if self.client.refresh_token != self.config_entry.data.get(CONF_REFRESH_TOKEN):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_REFRESH_TOKEN: self.client.refresh_token},
            )
        return new

    def _fail(self, err: Exception, retry_after: float | None = None) -> None:
        self.last_error = str(err)
        self._start_backoff(retry_after)
        _LOGGER.warning("Palmetto update failed: %s (next try in %s)", err, self.backoff)

    # ---------- sections ----------

    async def _update_primary(self, new: PalmettoData, prev: PalmettoData, now: datetime, today: date) -> None:
        live = await self.client.get_live_power(self.property_id) or {}
        new.live = live.get("readings") or {}
        new.flow = live.get("connectionStatus") or {}

        totals = None
        if _due(prev.latest_requested, now, LATEST_DATA_REFRESH):
            try:
                totals = await self.client.get_energy_totals(
                    today, today, latest=True, timeout=LATEST_DATA_TIMEOUT
                )
            except PalmettoRateLimitError:
                raise
            except PalmettoAuthError:
                raise
            except PalmettoError as err:
                # Asking Palmetto to pull fresh inverter data can be slow; use what it has.
                _LOGGER.info("Fresh-data request failed (%s); using cached totals", err)
            new.latest_requested = now  # don't retry the slow call every poll
        if totals is None:
            totals = await self.client.get_energy_totals(today, today)
        new.today = _keep_growing(totals, prev.today, prev.today_date == today)
        new.today_date = today

    async def _update_hourly(self, new: PalmettoData, prev: PalmettoData, now: datetime, today: date) -> None:
        week_start = today - timedelta(days=today.weekday())
        week = await self.client.get_energy_totals(week_start, today)
        new.week = _keep_growing(week, prev.week, prev.week_start == week_start)
        new.week_start = week_start
        month = await self.client.get_energy_totals(today.replace(day=1), today)
        same_month = prev.hourly_updated is not None and prev.hourly_updated.month == now.month
        new.month = _keep_growing(month, prev.month, same_month)
        new.alerts = await self.client.get_alerts(self.property_id) or {}
        new.budget = await self.client.get_weekly_budget(self.property_id)
        new.hourly_updated = now

    async def _update_daily(self, new: PalmettoData, prev: PalmettoData, now: datetime, today: date) -> None:
        if new.install_date is None:
            new.install_date = _install_date(await self.client.get_projects())
        year = await self.client.get_energy_totals(today.replace(month=1, day=1), today)
        same_year = prev.daily_updated is not None and prev.daily_updated.year == now.year
        new.year = _keep_growing(year, prev.year, same_year)
        start = new.install_date or today.replace(month=1, day=1)
        new.lifetime = _keep_growing(
            await self.client.get_energy_totals(start, today), prev.lifetime, True
        )
        new.daily_updated = now

    @staticmethod
    def _yesterday_due(prev: PalmettoData, now: datetime) -> bool:
        if now.hour < 1:
            return False
        yesterday = now.date() - timedelta(days=1)
        if prev.yesterday_date != yesterday or prev.yesterday_fetched is None:
            return True
        # Fetch once more after 6 am, when Palmetto has filled in the night.
        return prev.yesterday_fetched.hour < 6 <= now.hour and prev.yesterday_fetched.date() == now.date()

    async def _update_yesterday(self, new: PalmettoData, prev: PalmettoData, now: datetime, today: date) -> None:
        yesterday = today - timedelta(days=1)
        new.yesterday = await self.client.get_energy_totals(yesterday, yesterday)
        new.yesterday_date = yesterday
        new.yesterday_fetched = now

    async def _update_statistics(self, new: PalmettoData, prev: PalmettoData, now: datetime, today: date) -> None:
        stats = self.stats
        if stats.status.state == "unsupported":
            return
        stats.start_backfill(new.install_date or today - timedelta(days=30))

        days = [today]
        yesterday = today - timedelta(days=1)
        if prev.hourly_updated is None or prev.hourly_updated.date() != today or now.hour == 6:
            days.insert(0, yesterday)  # pick up overnight corrections

        changed: dict[str, int] = {}
        for day in days:
            series = await self.client.get_energy_series("day", day)
            hourly, problem = extract_hourly(series)
            stats.status.sample = {
                item.get("type"): {"interval": item.get("interval"), "first": (item.get("values") or [])[:2]}
                for item in series[:4]
            }
            if problem:
                stats.status.state = "unsupported"
                stats.status.detail = problem
                _LOGGER.warning("Palmetto hourly statistics disabled: %s", problem)
                return
            if day == yesterday and new.yesterday_date == yesterday and new.yesterday:
                stats.check_units(hourly, new.yesterday, yesterday)
            for ptype, first in stats.merge(hourly, now).items():
                changed[ptype] = min(changed.get(ptype, first), first)

        # Backfill a few weeks per cycle so the history fills in gently.
        for _ in range(BACKFILL_WEEKS_PER_CYCLE):
            if not stats.backfill_pending:
                break
            start = stats.status.backfill_next
            series = await self.client.get_energy_series("week", start)
            hourly, problem = extract_hourly(series)
            if problem:
                # Fall back to one day at a time.
                series = await self.client.get_energy_series("day", start)
                hourly, problem = extract_hourly(series)
                if problem:
                    stats.status.detail = f"Backfill stopped: {problem}"
                    stats.advance_backfill(today, today)
                    break
            covered = [
                dt_util.as_local(dt_util.utc_from_timestamp(h)).date()
                for hours in hourly.values()
                for h in hours
            ]
            last_day = max([d for d in covered if d >= start], default=start + timedelta(days=6))
            for ptype, first in stats.merge(hourly, now).items():
                changed[ptype] = min(changed.get(ptype, first), first)
            stats.advance_backfill(max(last_day, start), today)

        if changed:
            await stats.async_write(changed)
        if stats.status.state != "unsupported":
            stats.status.state = "backfilling" if stats.backfill_pending else "ok"
