"""Watermeter Statistikpflege integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from .const import (
    DEFAULT_STATISTIC_ID,
    DEFAULT_THRESHOLD_LITERS,
    DOMAIN,
    PLATFORMS,
    SERVICE_FIX,
    SERVICE_SCAN,
)
from .manager import WatermeterCleanupManager



async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate existing installations to the confirmed sensor and threshold."""
    if entry.version > 2:
        return False
    if entry.version < 2:
        migrated_data = dict(entry.data)
        migrated_data["statistic_id"] = DEFAULT_STATISTIC_ID
        migrated_data["threshold_liters"] = DEFAULT_THRESHOLD_LITERS
        migrated_options = dict(entry.options)
        migrated_options["statistic_id"] = DEFAULT_STATISTIC_ID
        migrated_options["threshold_liters"] = DEFAULT_THRESHOLD_LITERS
        hass.config_entries.async_update_entry(
            entry,
            data=migrated_data,
            options=migrated_options,
            version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Watermeter Statistikpflege from a config entry."""
    manager = WatermeterCleanupManager(
        hass=hass,
        statistic_id=entry.options.get("statistic_id", entry.data["statistic_id"]),
        threshold_liters=float(entry.options.get("threshold_liters", entry.data.get("threshold_liters", DEFAULT_THRESHOLD_LITERS))),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = manager

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def handle_scan(call: ServiceCall) -> None:
        """Scan statistics without changing them."""
        await manager.async_scan()

    async def handle_fix(call: ServiceCall) -> None:
        """Correct candidates; restrict this destructive action to admins."""
        if not call.context.user_id:
            raise HomeAssistantError("Die Statistik-Korrektur darf nur ein angemeldeter Administrator ausführen.")
        user = await hass.auth.async_get_user(call.context.user_id)
        if not user or not user.is_admin:
            raise HomeAssistantError("Die Statistik-Korrektur ist Administratoren vorbehalten.")
        await manager.async_fix()

    # Register once for this integration instance. This installation is
    # intentionally limited to one configured watermeter statistic.
    if not hass.services.has_service(DOMAIN, SERVICE_SCAN):
        hass.services.async_register(DOMAIN, SERVICE_SCAN, handle_scan)
        hass.services.async_register(DOMAIN, SERVICE_FIX, handle_fix)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the integration."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            hass.services.async_remove(DOMAIN, SERVICE_SCAN)
            hass.services.async_remove(DOMAIN, SERVICE_FIX)
            hass.data.pop(DOMAIN, None)
    return unloaded
