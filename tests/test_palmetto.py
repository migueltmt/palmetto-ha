"""Tests for the Palmetto integration with the API mocked."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.palmetto.api import PalmettoAuthError, PalmettoRateLimitError
from custom_components.palmetto.const import DOMAIN
from custom_components.palmetto.diagnostics import async_get_config_entry_diagnostics

PROP = "000000000000000000000001"
TOTALS = {"production": 8.055, "consumption": 13.249, "gridConsumption": 6.569, "netGridConsumption": 5.145, "gridExport": 1.424}
LIVE = {
    "connectionStatus": {"pvToHome": "active", "pvToGrid": "idle", "gridToHome": "active"},
    "readings": {"productionInKw": 1.2, "consumptionInKw": 1.8, "gridPowerInKw": 0.6, "pvToHomeInKw": 1.2, "pvToGridInKw": 0},
}
PROJECTS = [{"type": "solar", "createdAt": "2026-03-29T17:42:46.938Z"}]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def api():
    base = "custom_components.palmetto.api.PalmettoClient."
    mocks = {
        "send_code": AsyncMock(),
        "login_with_code": AsyncMock(),
        "get_user": AsyncMock(return_value={"_id": "u1", "propertyIds": [PROP]}),
        "get_projects": AsyncMock(return_value=PROJECTS),
        "get_live_power": AsyncMock(return_value=LIVE),
        "get_energy_totals": AsyncMock(return_value=dict(TOTALS)),
        "get_alerts": AsyncMock(return_value={"severity": "normal", "alerts": []}),
        "get_weekly_budget": AsyncMock(return_value={"budgetInKWh": 47.811, "startDate": "a", "endDate": "b"}),
        "_ensure_token": AsyncMock(),
    }
    patches = [patch(base + k, v) for k, v in mocks.items()]
    for p in patches:
        p.start()
    yield mocks
    for p in patches:
        p.stop()


async def _setup_entry(hass: HomeAssistant, options=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=PROP,
        data={"email": "a@b.c", "refresh_token": "secret-rt", "property_id": PROP, "user_id": "u1"},
        options=options or {},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_full_flow_and_sensors(hass: HomeAssistant, api) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": "Test@Example.com"})
    assert result["step_id"] == "code"
    api["send_code"].assert_awaited_with("test@example.com")

    api["login_with_code"].side_effect = PalmettoAuthError("bad")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["errors"] == {"base": "invalid_code"}

    api["login_with_code"].side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Palmetto Solar (test@example.com)"
    await hass.async_block_till_done()

    s = hass.states.get
    today = s("sensor.palmetto_solar_solar_energy_today")
    assert float(today.state) == 8.055
    assert today.attributes["state_class"] == "total_increasing"
    assert float(s("sensor.palmetto_solar_grid_import_today").state) == 6.569
    assert float(s("sensor.palmetto_solar_solar_energy_this_year").state) == 8.055
    assert float(s("sensor.palmetto_solar_solar_energy_lifetime").state) == 8.055
    assert s("sensor.palmetto_solar_energy_flow").state == "solar_and_grid"
    assert s("binary_sensor.palmetto_solar_system_alert").state == "off"

    # Lifetime starts at the install date from /v2/projects
    starts = [c.args[0].isoformat() for c in api["get_energy_totals"].await_args_list]
    assert "2026-03-29" in starts
    # Only the first today-call asks Palmetto to pull fresh inverter data
    latest_flags = [c.kwargs.get("latest") for c in api["get_energy_totals"].await_args_list]
    assert latest_flags.count(True) == 1


async def test_small_drops_are_ignored(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    api["get_energy_totals"].return_value = {**TOTALS, "production": 7.9}  # Palmetto revised down
    await coordinator.async_refresh()
    assert float(hass.states.get("sensor.palmetto_solar_solar_energy_today").state) == 8.055
    api["get_energy_totals"].return_value = {**TOTALS, "production": 9.1}
    await coordinator.async_refresh()
    assert float(hass.states.get("sensor.palmetto_solar_solar_energy_today").state) == 9.1


async def test_rate_limit_backs_off(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    api["get_live_power"].side_effect = PalmettoRateLimitError("429", retry_after=3600)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.update_interval == timedelta(hours=1)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(hours=2)  # doubles, capped at 2 h
    api["get_live_power"].side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.backoff is None
    assert coordinator.update_interval in (timedelta(minutes=15), timedelta(minutes=60))


async def test_night_interval(hass: HomeAssistant, api) -> None:
    hass.states.async_set("sun.sun", "below_horizon")
    entry = await _setup_entry(hass, {"scan_interval": 20, "night_interval": 90})
    assert entry.runtime_data.update_interval == timedelta(minutes=90)
    hass.states.async_set("sun.sun", "above_horizon")
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.update_interval == timedelta(minutes=20)


async def test_options_flow(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 30, "night_interval": 120}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {"scan_interval": 30, "night_interval": 120}
    assert entry.runtime_data.day_interval == timedelta(minutes=30)


async def test_diagnostics_redacts_secrets(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    assert "secret-rt" not in text and "a@b.c" not in text and PROP not in text
    assert diag["polling"]["day_interval"] == "0:15:00"


async def test_expired_refresh_starts_reauth(hass: HomeAssistant, api) -> None:
    api["get_live_power"].side_effect = PalmettoAuthError("401")
    entry = await _setup_entry(hass)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)
