"""Binary sensors for Palmetto."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import PalmettoConfigEntry, PalmettoCoordinator
from .sensor import device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PalmettoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([PalmettoAlertSensor(entry.runtime_data)])


class PalmettoAlertSensor(CoordinatorEntity[PalmettoCoordinator], BinarySensorEntity):
    """On when Palmetto reports an alert for the system."""

    _attr_has_entity_name = True
    _attr_translation_key = "system_alert"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: PalmettoCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.property_id}_system_alert"
        self._attr_device_info = device_info(coordinator)

    @property
    def available(self) -> bool:
        return self.coordinator.data_fresh

    @property
    def is_on(self) -> bool | None:
        alerts = self.coordinator.data.alerts
        if not alerts:
            return None
        return bool(alerts.get("alerts")) or alerts.get("severity") not in (None, "normal")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        alerts = self.coordinator.data.alerts or {}
        return {"severity": alerts.get("severity"), "alerts": alerts.get("alerts", [])}
