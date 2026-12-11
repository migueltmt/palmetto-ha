"""Constants for the Palmetto integration."""

from datetime import timedelta

DOMAIN = "palmetto"

BASE_URL = "https://home.palmetto.com/api"

CONF_REFRESH_TOKEN = "refresh_token"
CONF_PROPERTY_ID = "property_id"
CONF_USER_ID = "user_id"

# Live power + today's energy are polled on this interval.
SCAN_INTERVAL = timedelta(minutes=5)
# Month totals, alerts and weekly budget change slowly; refresh them less often.
SLOW_REFRESH = timedelta(minutes=60)

MANUFACTURER = "Palmetto"
