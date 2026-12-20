<p align="center"><img src="custom_components/palmetto/brand/icon@2x.png" width="160" alt="Palmetto Solar icon"></p>

# Palmetto Solar for Home Assistant

[![Validate](https://github.com/migueltmt/palmetto-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/migueltmt/palmetto-ha/actions/workflows/validate.yml)

Unofficial integration that reads your solar system from Palmetto's customer app API (home.palmetto.com).

## What you get
- **Live power** (kW): solar, home consumption, grid, plus an **energy flow** sensor (exporting / solar only / solar + grid / grid only)
- **Energy** (kWh) for today, this week, this month, this year and the lifetime of the system: solar, home, grid import, grid export
- **Yesterday's final totals**, re-read after 6 am once Palmetto has filled in the night
- **Hourly statistics** imported into Home Assistant (`palmetto:solar_production`, `palmetto:home_consumption`, `palmetto:grid_import`, `palmetto:grid_export`). They are backfilled from the install date a few weeks per hour, and past hours are corrected when Palmetto revises them, so they always match Palmetto. Use them in the Energy dashboard.
- **Diagnostics sensors**: last successful update and connection status (OK / degraded / retrying / error, with the reason)
- Solar coverage % for the month and the weekly energy budget
- A `binary_sensor` for system alerts reported by Palmetto
- Downloadable diagnostics (tokens and personal data redacted)
- Its own icon in Home Assistant (Home Assistant 2026.3 or newer)

## Install
1. HACS → ⋮ → Custom repositories → `https://github.com/migueltmt/palmetto-ha` (Integration), then download **Palmetto Solar**.
2. Restart Home Assistant.
3. Settings → Devices & services → Add integration → **Palmetto Solar**.
4. Enter your Palmetto email, then the 6-digit code Palmetto emails you (expires in 3 minutes).

The code is only needed once. The integration keeps a refresh token and renews its 7-day access token by itself.
If Palmetto ever invalidates the session, Home Assistant shows a "re-authenticate" notice that sends a new code.

## Being gentle with Palmetto's servers
The integration is designed to stay far below what the Palmetto app itself does, so the account is not flagged:
- Polls every **15 min by day** and **60 min at night** (change both under *Configure*; 10–240 min).
- Asks Palmetto to pull fresh inverter data at most **once an hour**.
- Month totals, alerts and budget refresh **hourly**; year and lifetime totals **once a day**.
- One request at a time with a pause between them, and the access token is only renewed when less than a day is left.
- On HTTP 429 or server errors it **backs off** (honouring `Retry-After`), doubling the wait up to 2 hours.
- If the fresh-data request is slow, it gives up after 20 s and uses Palmetto's cached totals instead of failing.
- One failing endpoint (alerts, budget, ...) never stops the others; the connection sensor shows it as *degraded*.
- After a failed poll the sensors keep their last values for up to 1 hour before showing unavailable.

With the defaults that is roughly 150–200 requests a day.

## Notes
- Palmetto's data comes from your inverter's cloud and can lag behind.
- If you also use the SolarEdge integration in the Energy dashboard, don't add the same flows from both.
- Small downward corrections Palmetto makes within a day are ignored, so Home Assistant's statistics don't double count. For exact numbers per hour, use the imported hourly statistics.
- Requires Home Assistant 2026.3 or newer.
- Uses an undocumented API that can change without notice.
- Not affiliated with or endorsed by Palmetto. The icon is original artwork, not Palmetto's logo.

## Releases
Bump `version` in `custom_components/palmetto/manifest.json`; the *Release* workflow tags and publishes the GitHub release so HACS offers the update.
