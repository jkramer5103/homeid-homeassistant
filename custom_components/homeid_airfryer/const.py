"""Constants for the Philips HomeID Airfryer integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "homeid_airfryer"
MANUFACTURER: Final = "Philips"

CONF_DEVICE: Final = "device"
CONF_EMAIL: Final = "email"
CONF_TRANSPORT: Final = "transport"
CONF_USE_HTTP: Final = "use_http"

TRANSPORT_CLOUD: Final = "fusion"
TRANSPORT_LOCAL: Final = "local"

SCAN_INTERVAL_LOCAL: Final = timedelta(seconds=15)
SCAN_INTERVAL_CLOUD: Final = timedelta(seconds=30)
# While a cook runs, status is refreshed more often so the timer stays current.
SCAN_INTERVAL_ACTIVE_LOCAL: Final = timedelta(seconds=5)
SCAN_INTERVAL_ACTIVE_CLOUD: Final = timedelta(seconds=10)

# Appliance states reported in the "status" property.
STATES: Final = ["standby", "idle", "setting", "cooking", "pause", "finish", "unknown"]
ACTIVE_STATES: Final = {"cooking", "pause"}

# HD9285 manual ranges, mirrored from homeid.client.cooking_settings.
MIN_TEMP_C: Final = 40
MAX_TEMP_C: Final = 200
MIN_TEMP_F: Final = 104
MAX_TEMP_F: Final = 400
MIN_SECONDS: Final = 60
MAX_SECONDS: Final = 3600

DEFAULT_TEMPERATURE: Final = 180
DEFAULT_SECONDS: Final = 900

SERVICE_START_COOKING: Final = "start_cooking"
SERVICE_UPDATE_SETTINGS: Final = "update_settings"
SERVICE_STOP: Final = "stop"
SERVICE_PAUSE: Final = "pause"
SERVICE_RESUME: Final = "resume"
SERVICE_ADD_TIME: Final = "add_time"

ATTR_TEMPERATURE: Final = "temperature"
ATTR_DURATION: Final = "duration"
ATTR_REMAINING: Final = "remaining"
ATTR_PRESET: Final = "preset"
ATTR_RECIPE_ID: Final = "recipe_id"
ATTR_FAHRENHEIT: Final = "fahrenheit"
