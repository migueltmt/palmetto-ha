"""Tests for the Palmetto integration with the API mocked."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.palmetto.api import PalmettoAuthError, PalmettoError, PalmettoRateLimitError
from custom_components.palmetto.const import DOMAIN
from custom_components.palmetto.diagnostics import async_get_config_entry_diagnostics
from custom_components.palmetto.statistics import extract_hourly, parse_hour

PROP = "000000000000000000000001"
TOTALS = {"production": 8.055, "consumption": 13.249, "gridConsumption": 6.569, "netGridConsumption": 5.145, "gridExport": 1.424}
LIVE = {
    "connectionStatus": {"pvToHome": "active", "pvToGrid": "idle", "gridToHome": "active"},
    "readings": {"productionInKw": 1.2, "consumptionInKw": 1.8, "gridPowerInKw": 0.6, "pvToHomeInKw": 1.2, "pvToGridInKw": 0},
}
PROJECTS = [{"type": "solar", "createdAt": "2026-11-20T17:42:46.938Z"}]
NOW = "2026-12-19 14:20:00"  # local time; 1 pm is the last finished hour


def _hour_values(day: date, value: float, until: datetime | None = None) -> list[dict]:
    out = []
    for h in range(24):
        start = datetime(day.year, day.month, day.day, h)
        if until and start >= until:
            break
        out.append({"date": start.strftime("%Y-%m-%dT%H:%M:%S"), "value": value})
    return out


def make_series(prod: float = 0.5, cons: float = 1.0, interval: str = "hour"):
    async def series(period: str, day: date, resolution: str = "hour", timeout: float = 45):
        now = dt_util.as_local(dt_util.utcnow()).replace(tzinfo=None)
        days = [day + timedelta(days=i) for i in range(7 if period == "week" else 1)]
        days = [d for d in days if d <= now.date()]
        out = []
        for ptype, v in (("production", prod), ("consumption", cons), ("gridConsumption", cons / 2), ("gridExport", prod / 4)):
            values = [x for d in days for x in _hour_values(d, v, now)]
            if interval != "hour":
                values = [{"date": d.isoformat(), "value": v * 24} for d in days]
            out.append({"type": ptype, "interval": interval, "values": values})
        return out

    return series


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


@pytest.fixture
def api(freezer):
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime(NOW).replace(tzinfo=dt_util.get_default_time_zone())))
    base = "custom_components.palmetto.api.PalmettoClient."
    mocks = {
        "send_code": AsyncMock(),
        "login_with_code": AsyncMock(),
        "get_user": AsyncMock(return_value={"_id": "u1", "propertyIds": [PROP]}),
        "get_projects": AsyncMock(return_value=PROJECTS),
        "get_live_power": AsyncMock(return_value=LIVE),
        "get_energy_totals": AsyncMock(return_value=dict(TOTALS)),
        "get_energy_series": AsyncMock(side_effect=make_series()),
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


async def _last_sum(hass: HomeAssistant, stat_id: str) -> float:
    await async_wait_recording_done(hass)
    rows = await hass.async_add_executor_job(get_last_statistics, hass, 1, stat_id, True, {"sum"})
    return rows[stat_id][0]["sum"]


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
    await hass.async_block_till_done()

    s = hass.states.get
    today = s("sensor.palmetto_solar_solar_energy_today")
    assert float(today.state) == 8.055
    assert today.attributes["state_class"] == "total_increasing"
    for name in ("solar_energy_this_week", "solar_energy_yesterday", "home_energy_yesterday", "grid_import_this_week"):
        assert s(f"sensor.palmetto_solar_{name}").state not in ("unknown", "unavailable"), name
    yesterday = s("sensor.palmetto_solar_solar_energy_yesterday")
    assert "state_class" not in yesterday.attributes
    assert yesterday.attributes["date"] == "2026-12-18"
    assert s("sensor.palmetto_solar_energy_flow").state == "solar_and_grid"
    assert s("sensor.palmetto_solar_connection_status").state == "ok"
    assert s("sensor.palmetto_solar_last_update").state not in ("unknown", "unavailable")

    # Week totals start on Monday
    starts = {c.args[0] for c in api["get_energy_totals"].await_args_list}
    assert date(2026, 12, 14) in starts and date(2026, 11, 20) in starts


async def test_hourly_statistics_and_corrections(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.stats.status.state in ("backfilling", "ok")
    # Run hourly cycles until the backfill from the install date is done
    for _ in range(6):
        coordinator.data.hourly_updated = None
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.stats.status.state == "ok", coordinator.stats.status

    # Nov 20 .. Dec 18 = 29 full days of 24 h, plus Dec 19 00:00-13:00 (14 h)
    expected_hours = 29 * 24 + 14
    assert coordinator.stats.status.hours_stored == expected_hours
    assert await _last_sum(hass, "palmetto:solar_production") == pytest.approx(expected_hours * 0.5)
    assert await _last_sum(hass, "palmetto:home_consumption") == pytest.approx(expected_hours * 1.0)

    # Palmetto later revises today's hours upward: the sums follow
    api["get_energy_series"].side_effect = make_series(prod=0.6)
    coordinator.data.hourly_updated = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    # yesterday (24 h) and today (14 h) were re-read with 0.6
    revised = (expected_hours - 38) * 0.5 + 38 * 0.6
    assert await _last_sum(hass, "palmetto:solar_production") == pytest.approx(revised)


async def test_unit_detection_wh(hass: HomeAssistant, api) -> None:
    # Hours in Wh: one day adds up to 1000x the daily kWh total
    api["get_energy_series"].side_effect = make_series(prod=500, cons=1000)
    api["get_energy_totals"].return_value = {"production": 12.0, "consumption": 24.0, "gridConsumption": 12.0, "gridExport": 3.0}
    entry = await _setup_entry(hass)
    assert entry.runtime_data.stats.status.unit_factor == 0.001


async def test_non_hourly_answer_disables_statistics(hass: HomeAssistant, api) -> None:
    api["get_energy_series"].side_effect = make_series(interval="day")
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.stats.status.state == "unsupported"
    assert hass.states.get("sensor.palmetto_solar_connection_status").state == "ok"
    assert float(hass.states.get("sensor.palmetto_solar_solar_energy_today").state) == 8.055


async def test_hourly_statistics_can_be_turned_off(hass: HomeAssistant, api) -> None:
    await _setup_entry(hass, {"hourly_statistics": False})
    api["get_energy_series"].assert_not_awaited()


async def test_values_survive_a_short_outage(hass: HomeAssistant, api, freezer) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    api["get_live_power"].side_effect = PalmettoError("timeout")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.palmetto_solar_solar_energy_today")
    assert state.state == "8.055"  # still shown
    assert hass.states.get("sensor.palmetto_solar_connection_status").state == "retrying"
    assert coordinator.backoff is not None

    freezer.tick(timedelta(minutes=61))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.palmetto_solar_solar_energy_today").state == "unavailable"
    assert hass.states.get("sensor.palmetto_solar_connection_status").state in ("retrying", "error")

    api["get_live_power"].side_effect = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.palmetto_solar_solar_energy_today").state == "8.055"
    assert hass.states.get("sensor.palmetto_solar_connection_status").state == "ok"


async def test_slow_fresh_data_falls_back(hass: HomeAssistant, api) -> None:
    calls = []

    async def totals(start, end, latest=False, timeout=30):
        calls.append(latest)
        if latest:
            raise PalmettoError("timeout")
        return dict(TOTALS)

    api["get_energy_totals"].side_effect = totals
    entry = await _setup_entry(hass)
    assert entry.runtime_data.last_update_success
    assert calls[:2] == [True, False]
    assert float(hass.states.get("sensor.palmetto_solar_solar_energy_today").state) == 8.055


async def test_partial_failure_keeps_the_rest(hass: HomeAssistant, api) -> None:
    api["get_alerts"].side_effect = PalmettoError("HTTP 404")
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success
    assert "hourly" in coordinator.section_errors
    assert hass.states.get("sensor.palmetto_solar_connection_status").state == "degraded"
    assert float(hass.states.get("sensor.palmetto_solar_home_power").state) == 1.8


async def test_small_drops_are_ignored(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    api["get_energy_totals"].return_value = {**TOTALS, "production": 7.9}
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
    assert coordinator.update_interval == timedelta(hours=2)
    api["get_live_power"].side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.backoff is None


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
        result["flow_id"], {"scan_interval": 30, "night_interval": 120, "hourly_statistics": False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {"scan_interval": 30, "night_interval": 120, "hourly_statistics": False}
    assert entry.runtime_data.day_interval == timedelta(minutes=30)


async def test_diagnostics_redacts_secrets(hass: HomeAssistant, api) -> None:
    entry = await _setup_entry(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    assert "secret-rt" not in text and "a@b.c" not in text and PROP not in text
    assert diag["hourly_statistics"]["enabled"] is True
    assert diag["hourly_statistics"]["yesterday_check"]["production"]["hours_sum"] == pytest.approx(12.0)


async def test_expired_refresh_starts_reauth(hass: HomeAssistant, api) -> None:
    api["get_live_power"].side_effect = PalmettoAuthError("401")
    entry = await _setup_entry(hass)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


def test_parse_hour_formats() -> None:
    assert parse_hour("2026-12-18") is None
    naive = parse_hour("2026-12-18T13:00:00")
    aware = parse_hour("2026-12-18T13:00:00Z")
    assert naive is not None and aware is not None
    assert parse_hour("2026-12-18T13:45:10.000Z") == aware
    hourly, problem = extract_hourly([{"type": "production", "interval": "day", "values": []}])
    assert problem and not hourly


async def test_old_store_without_export_is_refilled(hass: HomeAssistant, api, hass_storage) -> None:
    hass_storage["palmetto.mock_entry.hourly"] = {
        "version": 1,
        "key": "palmetto.mock_entry.hourly",
        "data": {"values": {"production": {"1797000123": 0.5}}, "unit_factor": 1.0, "backfill_next": None, "state": "ok"},
    }
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=PROP, entry_id="mock_entry",
        data={"email": "a@b.c", "refresh_token": "x", "property_id": PROP, "user_id": "u1"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    status = entry.runtime_data.stats.status
    assert status.state == "backfilling"
    series_calls = [c.args for c in api["get_energy_series"].await_args_list]
    assert ("week", date(2026, 11, 20)) in series_calls


async def test_unexpected_error_in_statistics_keeps_sensors(hass: HomeAssistant, api) -> None:
    with patch("custom_components.palmetto.statistics.HourlyStatistics.async_write", side_effect=ValueError("boom")):
        entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success
    assert "statistics" in coordinator.section_errors
    assert hass.states.get("sensor.palmetto_solar_connection_status").state == "degraded"
    assert float(hass.states.get("sensor.palmetto_solar_solar_energy_today").state) == 8.055
