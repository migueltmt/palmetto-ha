"""Hourly energy statistics imported from Palmetto into Home Assistant.

Palmetto fills in and corrects hours after the fact (especially overnight
consumption), so a "today" sensor polled by Home Assistant can miss energy.
This module asks Palmetto for hourly values and writes them as external
statistics (``palmetto:solar_production`` ...), recomputing the running sum
from the earliest hour that changed. The Energy dashboard can use them
directly and they always match Palmetto's own numbers.

Hourly values are kept in a small Store so corrections can be applied
without reading the recorder back.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# 2: series requested with explicit types (adds gridExport); refill once.
DATA_SCHEMA = 2
HOUR = 3600

# Palmetto type -> (statistic object id, display name)
STAT_TYPES: dict[str, tuple[str, str]] = {
    "production": ("solar_production", "Palmetto solar production"),
    "consumption": ("home_consumption", "Palmetto home consumption"),
    "gridConsumption": ("grid_import", "Palmetto grid import"),
    "gridExport": ("grid_export", "Palmetto grid export"),
}


def statistic_id(palmetto_type: str) -> str:
    return f"{DOMAIN}:{STAT_TYPES[palmetto_type][0]}"


def parse_hour(value: Any) -> int | None:
    """Turn a Palmetto timestamp into the epoch second of its local hour start."""
    if not isinstance(value, str) or len(value) < 13:
        return None  # a bare date means daily data, not hourly
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    parsed = parsed.replace(minute=0, second=0, microsecond=0)
    return int(parsed.timestamp())


def extract_hourly(series: list[dict[str, Any]]) -> tuple[dict[str, dict[int, float]], str | None]:
    """Hourly values per type from an /energy/{period} response.

    Returns ({type: {hour_epoch: kWh}}, problem). ``problem`` explains why the
    response could not be used as hourly data, else None.
    """
    out: dict[str, dict[int, float]] = {}
    for item in series:
        ptype = item.get("type")
        if ptype not in STAT_TYPES:
            continue
        interval = item.get("interval")
        if interval not in (None, "hour"):
            return {}, f"Palmetto answered with interval '{interval}', not 'hour'"
        hours: dict[int, float] = {}
        for entry in item.get("values") or []:
            if not isinstance(entry, dict):
                continue
            hour = parse_hour(entry.get("date"))
            if hour is None:
                return {}, f"Unrecognised timestamp {entry.get('date')!r}"
            value = entry.get("value")
            if value is None:
                continue
            hours[hour] = hours.get(hour, 0.0) + float(value)
        out[ptype] = hours
    if not out:
        return {}, "Response had no known energy types"
    return out, None


@dataclass
class StatsStatus:
    """What the hourly import has done, for diagnostics."""

    state: str = "starting"  # starting | backfilling | ok | unsupported | error
    detail: str | None = None
    hours_stored: int = 0
    last_written: datetime | None = None
    unit_factor: float = 1.0
    backfill_next: date | None = None
    sample: dict[str, Any] = field(default_factory=dict)


class HourlyStatistics:
    """Keeps Palmetto's hourly values and mirrors them into the recorder."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry_id}.hourly")
        self._values: dict[str, dict[int, float]] = {t: {} for t in STAT_TYPES}
        self.status = StatsStatus()
        self._loaded = False
        self._needs_refill = False

    async def async_load(self) -> None:
        if self._loaded:
            return
        data = await self._store.async_load() or {}
        for ptype in STAT_TYPES:
            self._values[ptype] = {
                int(k) - int(k) % HOUR: float(v)  # always the top of the hour
                for k, v in (data.get("values", {}).get(ptype) or {}).items()
            }
        self.status.unit_factor = float(data.get("unit_factor", 1.0))
        if nxt := data.get("backfill_next"):
            self.status.backfill_next = date.fromisoformat(nxt)
        self.status.state = data.get("state", "starting")
        if data and data.get("schema", 1) < DATA_SCHEMA and self._values["production"]:
            # Earlier versions stored no grid export hours: fetch history again.
            self._needs_refill = True
        self.status.hours_stored = len(self._values["production"])
        self._loaded = True

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "values": {t: {str(k): v for k, v in vals.items()} for t, vals in self._values.items()},
                "unit_factor": self.status.unit_factor,
                "backfill_next": self.status.backfill_next.isoformat() if self.status.backfill_next else None,
                "state": self.status.state,
                "schema": DATA_SCHEMA,
            },
            30,
        )

    @property
    def backfill_pending(self) -> bool:
        return self.status.backfill_next is not None

    def start_backfill(self, first_day: date) -> None:
        if self._needs_refill:
            self._needs_refill = False
            self.status.backfill_next = first_day
            self.status.state = "backfilling"
            self._save()
            return
        if self.status.backfill_next is None and not self._values["production"]:
            self.status.backfill_next = first_day
            self.status.state = "backfilling"

    def check_units(self, hourly: dict[str, dict[int, float]], day_totals: dict[str, float], day: date) -> None:
        """Detect Wh vs kWh by comparing one day's hours with its total."""
        tz = dt_util.get_default_time_zone()
        start = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        end = start + 24 * HOUR
        for ptype in ("consumption", "production"):
            total = day_totals.get(ptype) or 0
            if total < 0.5:
                continue
            hours_sum = sum(v for h, v in hourly.get(ptype, {}).items() if start <= h < end)
            if hours_sum <= 0:
                continue
            ratio = hours_sum / total
            if 900 <= ratio <= 1100:
                self.status.unit_factor = 0.001
            elif 0.9 <= ratio <= 1.1:
                self.status.unit_factor = 1.0
            else:
                _LOGGER.warning(
                    "Palmetto hourly %s for %s adds up to %.3f but the day total is %.3f",
                    ptype, day, hours_sum, total,
                )
            return

    def merge(self, hourly: dict[str, dict[int, float]], now: datetime) -> dict[str, int]:
        """Store completed hours; return the earliest changed hour per type."""
        current_hour = int(now.replace(minute=0, second=0, microsecond=0).timestamp())
        changed: dict[str, int] = {}
        for ptype, hours in hourly.items():
            stored = self._values.setdefault(ptype, {})
            for hour, value in hours.items():
                if hour >= current_hour:
                    continue  # still being filled in
                value = round(value * self.status.unit_factor, 4)
                if stored.get(hour) != value:
                    stored[hour] = value
                    changed[ptype] = min(changed.get(ptype, hour), hour)
        if changed:
            self.status.hours_stored = len(self._values["production"])
            self._save()
        return changed

    async def async_write(self, changed: dict[str, int]) -> int:
        """Rewrite statistics from the earliest changed hour onward."""
        from homeassistant.components.recorder.models import (  # noqa: PLC0415
            StatisticData,
            StatisticMeanType,
            StatisticMetaData,
        )
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            async_add_external_statistics,
        )
        from homeassistant.const import UnitOfEnergy  # noqa: PLC0415

        rows_written = 0
        for ptype, first_changed in changed.items():
            hours = sorted(self._values[ptype].items())
            running = 0.0
            rows: list[StatisticData] = []
            for hour, value in hours:
                running += value
                if hour >= first_changed:
                    rows.append(
                        StatisticData(
                            start=dt_util.utc_from_timestamp(hour),
                            state=round(running, 4),
                            sum=round(running, 4),
                        )
                    )
            if not rows:
                continue
            object_id, name = STAT_TYPES[ptype]
            metadata = StatisticMetaData(
                has_mean=False,
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=name,
                source=DOMAIN,
                statistic_id=f"{DOMAIN}:{object_id}",
                unit_class="energy",
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            )
            async_add_external_statistics(self.hass, metadata, rows)
            rows_written += len(rows)
        if rows_written:
            self.status.last_written = dt_util.utcnow()
        return rows_written

    def day_sum(self, ptype: str, day: date) -> float:
        tz = dt_util.get_default_time_zone()
        start = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        return sum(v for h, v in self._values.get(ptype, {}).items() if start <= h < start + 24 * HOUR)

    def advance_backfill(self, last_day_done: date, today: date) -> None:
        nxt = last_day_done + timedelta(days=1)
        if nxt >= today - timedelta(days=1):
            self.status.backfill_next = None
            self.status.state = "ok"
        else:
            self.status.backfill_next = nxt
        self._save()
