"""Config and options flow for Watermeter Statistikpflege."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult
import voluptuous as vol

from .const import DEFAULT_STATISTIC_ID, DEFAULT_THRESHOLD_LITERS, DOMAIN


class WatermeterCleanupConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle initial setup."""

    VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Configure the statistic and detection threshold."""
        await self.async_set_unique_id("watermeter-cleanup-single-instance")
        self._abort_if_unique_id_configured()

        if user_input is not None:
            return self.async_create_entry(
                title="Watermeter Statistikpflege",
                data={
                    "statistic_id": user_input["statistic_id"].strip(),
                    "threshold_liters": float(user_input["threshold_liters"]),
                },
            )

        schema = vol.Schema(
            {
                vol.Required("statistic_id", default=DEFAULT_STATISTIC_ID): str,
                vol.Required("threshold_liters", default=DEFAULT_THRESHOLD_LITERS): vol.All(
                    vol.Coerce(float), vol.Range(min=1)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    @staticmethod
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "WatermeterCleanupOptionsFlow":
        """Return options flow."""
        return WatermeterCleanupOptionsFlow()


class WatermeterCleanupOptionsFlow(config_entries.OptionsFlowWithReload):
    """Allow changing the detection threshold later in the UI."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Edit options."""
        if user_input is not None:
            statistic_id = str(user_input["statistic_id"]).strip()
            if not statistic_id:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._build_schema(),
                    errors={"statistic_id": "required"},
                )
            return self.async_create_entry(
                title="",
                data={
                    "statistic_id": statistic_id,
                    "threshold_liters": float(user_input["threshold_liters"]),
                },
            )

        return self.async_show_form(step_id="init", data_schema=self._build_schema())

    def _build_schema(self) -> vol.Schema:
        """Build options schema, retaining the currently selected statistic."""
        current_statistic_id = str(
            self.config_entry.options.get(
                "statistic_id", self.config_entry.data.get("statistic_id", DEFAULT_STATISTIC_ID)
            )
        )
        current_threshold = float(
            self.config_entry.options.get(
                "threshold_liters", self.config_entry.data.get("threshold_liters", DEFAULT_THRESHOLD_LITERS)
            )
        )
        return vol.Schema(
            {
                vol.Required("statistic_id", default=current_statistic_id): str,
                vol.Required("threshold_liters", default=current_threshold): vol.All(
                    vol.Coerce(float), vol.Range(min=1)
                ),
            }
        )
