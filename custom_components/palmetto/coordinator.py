"""Data update coordinator for Palmetto."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import PalmettoAuthError, PalmettoClient, PalmettoError
from .const import CONF_PROPERTY_ID, CONF_REFRESH_TOKEN, DOMAIN, SCAN_INTERVAL, SLOW_REFRESH

_LOGGER = logging.getLogger(__name__)


@dataclass
class PalmettoData:
    """Everything the entities read."""

    live: dict[str, Any] = field(default_factory=dict)
    today: dict[str, float] = field(default_factory=dict)
    month: dict[str, float] = field(default_factory=dict)
    alerts: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] | None = None
    slow_updated: datetime | None = None


type PalmettoConfigEntry = ConfigEntry[PalmettoCoordinator]


class PalmettoCoordinator(DataUpdateCoordinator[PalmettoData]):
    """Polls the Palmetto API."""

    config_entry: PalmettoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: PalmettoConfigEntry, client: PalmettoClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self.property_id: str = entry.data[CONF_PROPERTY_ID]

    async def _async_update_data(self) -> PalmettoData:
        prev = self.data or PalmettoData()
        now = dt_util.now()
        today = now.date()
        try:
            live = await self.client.get_live_power(self.property_id)
            today_totals = await self.client.get_energy_totals(today, today, latest=True)

            slow_due = (
                prev.slow_updated is None
                or now - prev.slow_updated >= SLOW_REFRESH
                or prev.slow_updated.date() != today
            )
            if slow_due:
                month = await self.client.get_energy_totals(today.replace(day=1), today)
                alerts = await self.client.get_alerts(self.property_id)
                budget = await self.client.get_weekly_budget(self.property_id)
                slow_updated = now
            else:
                month, alerts, budget = prev.month, prev.alerts, prev.budget
                slow_updated = prev.slow_updated
        except PalmettoAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PalmettoError as err:
            raise UpdateFailed(str(err)) from err

        # Persist the refresh token if Palmetto ever rotates it.
        if self.client.refresh_token != self.config_entry.data.get(CONF_REFRESH_TOKEN):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_REFRESH_TOKEN: self.client.refresh_token},
            )

        return PalmettoData(
            live=(live or {}).get("readings") or {},
            today=today_totals,
            month=month,
            alerts=alerts or {},
            budget=budget,
            slow_updated=slow_updated,
        )
