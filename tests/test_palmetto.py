"""Tests for the Palmetto integration with the API mocked."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.palmetto.api import PalmettoAuthError
from custom_components.palmetto.const import DOMAIN

PROP = "000000000000000000000001"
TOTALS = {"production": 8.055, "consumption": 13.249, "gridConsumption": 6.569, "netGridConsumption": 5.145, "gridExport": 1.424}
LIVE = {"readings": {"productionInKw": 0, "consumptionInKw": 0.58, "gridPowerInKw": 0.58, "pvToHomeInKw": 0, "pvToGridInKw": 0}}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _patch_client(**overrides):
    base = "custom_components.palmetto.api.PalmettoClient."
    mocks = {
        "send_code": AsyncMock(),
        "login_with_code": AsyncMock(),
        "get_user": AsyncMock(return_value={"_id": "u1", "propertyIds": [PROP]}),
        "get_live_power": AsyncMock(return_value=LIVE),
        "get_energy_totals": AsyncMock(return_value=TOTALS),
        "get_alerts": AsyncMock(return_value={"severity": "normal", "alerts": []}),
        "get_weekly_budget": AsyncMock(return_value={"budgetInKWh": 47.811, "startDate": "a", "endDate": "b"}),
        "_ensure_token": AsyncMock(),
    }
    mocks.update(overrides)
    return [patch(base + k, v) for k, v in mocks.items()], mocks


async def test_full_flow_and_sensors(hass: HomeAssistant) -> None:
    patches, mocks = _patch_client()
    for p in patches:
        p.start()
    try:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert result["step_id"] == "user"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "Test@Example.com"})
        assert result["step_id"] == "code"
        mocks["send_code"].assert_awaited_with("test@example.com")

        # Wrong code first
        mocks["login_with_code"].side_effect = PalmettoAuthError("bad")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
        assert result["errors"] == {"base": "invalid_code"}

        mocks["login_with_code"].side_effect = None
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"]["property_id"] == PROP
        await hass.async_block_till_done()

        states = {s.entity_id: s for s in hass.states.async_all()}
        print(sorted(states))
        today = states["sensor.palmetto_solar_solar_energy_today"]
        assert float(today.state) == 8.055
        assert today.attributes["state_class"] == "total_increasing"
        assert float(states["sensor.palmetto_solar_grid_import_today"].state) == 6.569
        assert float(states["sensor.palmetto_solar_home_power"].state) == 0.58
        assert states["binary_sensor.palmetto_solar_system_alert"].state == "off"
        assert float(states["sensor.palmetto_solar_weekly_energy_budget"].state) == 47.81
    finally:
        for p in patches:
            p.stop()


async def test_expired_refresh_starts_reauth(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=PROP, data={"email": "a@b.c", "refresh_token": "x", "property_id": PROP})
    entry.add_to_hass(hass)
    patches, _ = _patch_client(get_live_power=AsyncMock(side_effect=PalmettoAuthError("401")))
    for p in patches:
        p.start()
    try:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
        flows = hass.config_entries.flow.async_progress()
        assert any(f["context"]["source"] == "reauth" for f in flows)
    finally:
        for p in patches:
            p.stop()
