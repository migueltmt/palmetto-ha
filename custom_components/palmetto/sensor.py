"""Sensors for Palmetto."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import PalmettoConfigEntry, PalmettoCoordinator, PalmettoData


@dataclass(frozen=True, kw_only=True)
class PalmettoSensorDescription(SensorEntityDescription):
    value_fn: Callable[[PalmettoData], Any]
    attrs_fn: Callable[[PalmettoData], dict[str, Any]] | None = None


def _live(key: str) -> Callable[[PalmettoData], Any]:
    return lambda d: d.live.get(key)


def _total(period: str, key: str) -> Callable[[PalmettoData], Any]:
    def fn(d: PalmettoData) -> Any:
        totals = getattr(d, period)
        return round(totals[key], 3) if key in totals else None

    return fn


POWER = dict(
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.KILO_WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=2,
)
ENERGY = dict(
    device_class=SensorDeviceClass.ENERGY,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    state_class=SensorStateClass.TOTAL_INCREASING,
    suggested_display_precision=2,
)

# Today's counters reset at midnight -> TOTAL_INCREASING, usable in the Energy dashboard.
# Month/year/lifetime counters are informational (don't add them to the Energy dashboard too).
ENERGY_TYPES = {
    "production": "production",
    "consumption": "consumption",
    "gridConsumption": "grid_import",
    "gridExport": "grid_export",
}

FLOW_STATES = ["exporting", "solar_only", "solar_and_grid", "grid_only", "idle"]


def _flow_state(flow: dict[str, Any]) -> str | None:
    """Summarise Palmetto's connectionStatus into one state."""
    if not flow:
        return None
    active = {key for key, value in flow.items() if value == "active"}
    if "pvToGrid" in active:
        return "exporting"
    if "pvToHome" in active and "gridToHome" in active:
        return "solar_and_grid"
    if "pvToHome" in active:
        return "solar_only"
    if "gridToHome" in active:
        return "grid_only"
    return "idle"


SENSORS: tuple[PalmettoSensorDescription, ...] = (
    PalmettoSensorDescription(key="production_power", translation_key="production_power", value_fn=_live("productionInKw"), **POWER),
    PalmettoSensorDescription(key="consumption_power", translation_key="consumption_power", value_fn=_live("consumptionInKw"), **POWER),
    PalmettoSensorDescription(key="grid_power", translation_key="grid_power", value_fn=_live("gridPowerInKw"), **POWER),
    PalmettoSensorDescription(key="solar_to_home_power", translation_key="solar_to_home_power", value_fn=_live("pvToHomeInKw"), entity_registry_enabled_default=False, **POWER),
    PalmettoSensorDescription(key="solar_to_grid_power", translation_key="solar_to_grid_power", value_fn=_live("pvToGridInKw"), entity_registry_enabled_default=False, **POWER),
    *(
        PalmettoSensorDescription(key=f"{name}_today", translation_key=f"{name}_today", value_fn=_total("today", api_key), **ENERGY)
        for api_key, name in ENERGY_TYPES.items()
    ),
    *(
        PalmettoSensorDescription(key=f"{name}_{period}", translation_key=f"{name}_{period}", value_fn=_total(period, api_key), **ENERGY)
        for period in ("month", "year", "lifetime")
        for api_key, name in ENERGY_TYPES.items()
    ),
    PalmettoSensorDescription(
        key="energy_flow",
        translation_key="energy_flow",
        device_class=SensorDeviceClass.ENUM,
        options=FLOW_STATES,
        value_fn=lambda d: _flow_state(d.flow),
        attrs_fn=lambda d: dict(d.flow),
    ),
    PalmettoSensorDescription(
        key="self_sufficiency_month",
        translation_key="self_sufficiency_month",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: (
            round(100 * d.month["production"] / d.month["consumption"], 1)
            if d.month.get("consumption")
            else None
        ),
    ),
    PalmettoSensorDescription(
        key="weekly_budget",
        translation_key="weekly_budget",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        value_fn=lambda d: round(d.budget["budgetInKWh"], 2) if d.budget and d.budget.get("budgetInKWh") is not None else None,
        attrs_fn=lambda d: {"start": d.budget.get("startDate"), "end": d.budget.get("endDate")} if d.budget else {},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PalmettoConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(PalmettoSensor(coordinator, desc) for desc in SENSORS)


def device_info(coordinator: PalmettoCoordinator) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.property_id)},
        name="Palmetto Solar",
        manufacturer=MANUFACTURER,
        model="Solar system",
        configuration_url="https://home.palmetto.com/home",
    )


class PalmettoSensor(CoordinatorEntity[PalmettoCoordinator], SensorEntity):
    _attr_has_entity_name = True
    entity_description: PalmettoSensorDescription

    def __init__(self, coordinator: PalmettoCoordinator, description: PalmettoSensorDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.property_id}_{description.key}"
        self._attr_device_info = device_info(coordinator)

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn:
            return self.entity_description.attrs_fn(self.coordinator.data)
        return None
