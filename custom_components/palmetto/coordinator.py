"""Data update coordinator for Palmetto.

Request budget (defaults): one live-power + one today-totals call every
15 minutes by day and every 60 minutes at night, plus month/alerts/budget
once an hour and year/lifetime once a day. That is roughly 150-200 calls
a day, far less than the Palmetto app makes while it is open.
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
    BACKOFF_MAX,
    CONF_NIGHT_INTERVAL,
    CONF_PROPERTY_ID,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DAILY_REFRESH,
    DEFAULT_NIGHT_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HOURLY_REFRESH,
    LATEST_DATA_REFRESH,
)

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
    reset and would count the whole day again.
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
        self.update_interval = self._normal_interval()

    # ---------- scheduling ----------

    @property
    def day_interval(self) -> timedelta:
        return timedelta(minutes=self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))

    @property
    def night_interval(self) -> timedelta:
        return timedelta(minutes=self.config_entry.options.get(CONF_NIGHT_INTERVAL, DEFAULT_NIGHT_INTERVAL))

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

    # ---------- update ----------

    async def _async_update_data(self) -> PalmettoData:
        prev = self.data or PalmettoData()
        now = dt_util.now()
        today = now.date()
        new = PalmettoData(**vars(prev))
        try:
            live = await self.client.get_live_power(self.property_id) or {}
            new.live = live.get("readings") or {}
            new.flow = live.get("connectionStatus") or {}

            want_latest = _due(prev.latest_requested, now, LATEST_DATA_REFRESH)
            totals = await self.client.get_energy_totals(today, today, latest=want_latest)
            new.today = _keep_growing(totals, prev.today, prev.today_date == today)
            new.today_date = today
            if want_latest:
                new.latest_requested = now

            new_day = prev.hourly_updated is None or prev.hourly_updated.date() != today
            if new_day or _due(prev.hourly_updated, now, HOURLY_REFRESH):
                month = await self.client.get_energy_totals(today.replace(day=1), today)
                same_month = prev.hourly_updated is not None and prev.hourly_updated.month == now.month
                new.month = _keep_growing(month, prev.month, same_month)
                new.alerts = await self.client.get_alerts(self.property_id) or {}
                new.budget = await self.client.get_weekly_budget(self.property_id)
                new.hourly_updated = now

            if new_day or _due(prev.daily_updated, now, DAILY_REFRESH):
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
        except PalmettoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PalmettoRateLimitError as err:
            self._start_backoff(err.retry_after)
            raise UpdateFailed(f"{err} - waiting {self.backoff} before trying again") from err
        except PalmettoError as err:
            self._start_backoff()
            raise UpdateFailed(f"{err} - waiting {self.backoff} before trying again") from err

        self.backoff = None
        self.update_interval = self._normal_interval()

        # Persist the refresh token if Palmetto ever rotates it.
        if self.client.refresh_token != self.config_entry.data.get(CONF_REFRESH_TOKEN):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_REFRESH_TOKEN: self.client.refresh_token},
            )
        return new
