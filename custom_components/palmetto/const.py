"""Constants for the Palmetto integration."""

from datetime import timedelta

DOMAIN = "palmetto"

BASE_URL = "https://home.palmetto.com/api"

CONF_REFRESH_TOKEN = "refresh_token"
CONF_PROPERTY_ID = "property_id"
CONF_USER_ID = "user_id"

# Options (minutes)
CONF_SCAN_INTERVAL = "scan_interval"
CONF_NIGHT_INTERVAL = "night_interval"
DEFAULT_SCAN_INTERVAL = 15
DEFAULT_NIGHT_INTERVAL = 60
MIN_INTERVAL = 10
MAX_INTERVAL = 240

# How often the slower data is refreshed, whatever the poll interval.
LATEST_DATA_REFRESH = timedelta(minutes=60)  # ask Palmetto to pull fresh inverter data
HOURLY_REFRESH = timedelta(minutes=60)  # month totals, alerts, weekly budget
DAILY_REFRESH = timedelta(hours=24)  # year + lifetime totals, install date

# Back-off after errors / rate limiting
BACKOFF_MAX = timedelta(hours=2)
# Pause between consecutive API calls in one update
REQUEST_SPACING_SECONDS = 1.5

MANUFACTURER = "Palmetto"
