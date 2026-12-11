# Palmetto (LightReach) Solar for Home Assistant

Unofficial integration that reads your solar system from Palmetto's customer app API (home.palmetto.com).

## What you get
- Live power (kW): solar, home consumption, grid
- Today's energy (kWh, resets at midnight): solar, home, grid import, grid export (ready for the Energy dashboard)
- This month's energy, solar coverage %, weekly energy budget
- `binary_sensor` for system alerts reported by Palmetto

## Setup
1. Copy `custom_components/palmetto` into `/config/custom_components/` (or add this repo to HACS as a custom repository).
2. Restart Home Assistant.
3. Settings → Devices & services → Add integration → **Palmetto**.
4. Enter your Palmetto email, then the 6-digit code Palmetto emails you (expires in 3 minutes).

The code is only needed once. The integration keeps a refresh token and renews its 7-day access token by itself.
If Palmetto ever invalidates the session, Home Assistant shows a "re-authenticate" notice that sends a new code.

## Notes
- Polls every 5 minutes (month totals, alerts and budget every hour).
- Palmetto's data comes from your inverter's cloud and may lag behind.
- If you also have the SolarEdge integration, don't add both solar-production sensors to the Energy dashboard.
- Uses an undocumented API that can change without notice.
