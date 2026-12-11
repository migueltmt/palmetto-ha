"""The Palmetto Solar integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import PalmettoClient
from .const import CONF_REFRESH_TOKEN
from .coordinator import PalmettoConfigEntry, PalmettoCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: PalmettoConfigEntry) -> bool:
    """Set up Palmetto from a config entry."""
    client = PalmettoClient(
        async_get_clientsession(hass), refresh_token=entry.data[CONF_REFRESH_TOKEN]
    )
    coordinator = PalmettoCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: PalmettoConfigEntry) -> None:
    """Apply new polling intervals."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PalmettoConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
