from homeassistant.const import Platform

"""Constants for Watermeter Statistikpflege."""

DOMAIN = "watermeter_cleanup"
DEFAULT_STATISTIC_ID = "sensor.watermeter_value"
DEFAULT_THRESHOLD_LITERS = 450.0
DEFAULT_DATABASE_PATH = "home-assistant_v2.db"
PLATFORMS = [Platform.SENSOR]
SIGNAL_UPDATE = f"{DOMAIN}_update"
SERVICE_SCAN = "scan"
SERVICE_FIX = "fix"
