"""Sensors for Watermeter Statistikpflege."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.components.sensor import SensorEntity

from .const import DOMAIN, SIGNAL_UPDATE
from .manager import WatermeterCleanupManager


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    """Set up sensor platform."""
    manager: WatermeterCleanupManager = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([WatermeterCandidatesSensor(manager, entry.entry_id)])


class WatermeterCandidatesSensor(SensorEntity):
    """Expose candidate count and details for dashboard cards."""

    _attr_has_entity_name = False
    _attr_name = "Watermeter Statistikpflege Ausreißer"
    _attr_icon = "mdi:water-alert"

    def __init__(self, manager: WatermeterCleanupManager, entry_id: str) -> None:
        self.manager = manager
        self._attr_unique_id = f"{entry_id}_candidates"

    @property
    def native_value(self) -> int | None:
        if self.manager.last_scan is None and self.manager.status == "Noch nicht geprüft":
            return None
        # The main sensor value is the number of grouped physical events;
        # the exact number of intervals remains available as an attribute.
        return len(self.manager.events)

    @property
    def extra_state_attributes(self) -> dict:
        timezone_name = self.manager.hass.config.time_zone
        return {
            "statistic_id": self.manager.statistic_id,
            "threshold_liters": self.manager.threshold_liters,
            "negative_state_drops": self.manager.negative_state_drops,
            "paired_state_events": self.manager.paired_state_events,
            "negative_sum_drops": self.manager.negative_sum_drops,
            "paired_sum_events": self.manager.paired_sum_events,
            "neutralized_state_drops": self.manager.neutralized_state_drops,
            "state_only_drops": self.manager.state_only_drops,
            "safety_audit_passed": self.manager.safety_audit_passed,
            "audit_unique_intervals": self.manager.audit_unique_intervals,
            "audit_negative_sum_intervals": self.manager.audit_negative_sum_intervals,
            "audit_paired_positive_intervals": self.manager.audit_paired_positive_intervals,
            "manual_review_positive_sum_count": len(self.manager.manual_review_positive_sum_rows),
            "manual_review_positive_sum_rows": self.manager.manual_review_positive_sum_rows,
            "meter_replacement_reset_count": len(self.manager.meter_replacement_reset_rows),
            "meter_replacement_reset_rows": self.manager.meter_replacement_reset_rows,
            "automatic_positive_outlier_count": self.manager.automatic_positive_outlier_count,
            "automatic_positive_threshold_liters_per_5min": self.manager.threshold_liters,
            "event_count": len(self.manager.events),
            "interval_count": len(self.manager.candidates),
            "candidate_count": len(self.manager.candidates),
            "events": [event.as_dict(timezone_name) for event in self.manager.events],
            "pair_window_minutes": 180,
            "pair_tolerance_percent": 5,
            "pair_tolerance_absolute_liters": 0.05,
            "event_cluster_gap_minutes": 30,
            "sum_negative_epsilon_liters": 0.05,
            "last_scan": self.manager.last_scan,
            "status": self.manager.status,
            "message": self.manager.message,
            "backup_file": self.manager.backup_file,
            "busy": self.manager.busy,
            "candidates": [candidate.as_dict(timezone_name) for candidate in self.manager.candidates],
        }

    async def async_added_to_hass(self) -> None:
        """Subscribe to manager updates."""
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._handle_update)
        )

    def _handle_update(self) -> None:
        self.async_write_ha_state()
