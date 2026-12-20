"""Diagnostics for Palmetto (tokens and personal data redacted)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant

from .const import CONF_PROPERTY_ID, CONF_REFRESH_TOKEN, CONF_USER_ID
from .coordinator import PalmettoConfigEntry

TO_REDACT = {CONF_EMAIL, CONF_REFRESH_TOKEN, CONF_PROPERTY_ID, CONF_USER_ID, "userId", "propertyId", "_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PalmettoConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    data = asdict(coordinator.data) if coordinator.data else {}
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "polling": {
            "current_interval": str(coordinator.update_interval),
            "day_interval": str(coordinator.day_interval),
            "night_interval": str(coordinator.night_interval),
            "backoff": str(coordinator.backoff) if coordinator.backoff else None,
            "api_requests_since_start": coordinator.client.request_count,
            "last_update_success": coordinator.last_update_success,
            "last_success": str(coordinator.last_success),
            "last_error": coordinator.last_error,
            "section_errors": dict(coordinator.section_errors),
            "connection_status": coordinator.connection_status,
        },
        "hourly_statistics": {
            "enabled": coordinator.hourly_stats_enabled,
            **{k: str(v) if not isinstance(v, (dict, int, float, type(None))) else v
               for k, v in vars(coordinator.stats.status).items()},
            "yesterday_check": {
                ptype: {
                    "hours_sum": round(coordinator.stats.day_sum(ptype, coordinator.data.yesterday_date), 3),
                    "day_total": coordinator.data.yesterday.get(ptype),
                }
                for ptype in ("production", "consumption", "gridConsumption", "gridExport")
            } if coordinator.data and coordinator.data.yesterday_date else None,
        },
        "data": async_redact_data(data, TO_REDACT),
    }
