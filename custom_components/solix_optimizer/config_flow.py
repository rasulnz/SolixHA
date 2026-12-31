"""Config Flow & Options Flow for SolixFlow.

UX Design:
- Initial setup (Add Integration): Clear 3-step guided wizard (Meters & Battery ->
  Prices & Solar -> Power Limits), starting safely in Shadow Mode (dry-run).
- Configure (Options Flow): Direct 7-item menu where each screen covers a single
  focused topic (Meters, Prices/Taxes, Solar, Battery/Economics, Live Control,
  Habits/Toggles, or Backup Restore) with plain-English guidance on every field.
- All collapsed sections flatten into identical flat `entry.data` / `entry.options` keys.
"""

from __future__ import annotations

import json
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .config_schemas import (
    _battery_schema,
    _flatten_input,
    _meters_schema,
    _options_control_schema,
    _options_habits_schema,
    _options_solar_schema,
    _options_tariff_schema,
    _setup_prices_solar_schema,
    _validate_battery,
)
from .const import (
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_SHADOW_MODE,
    DOMAIN,
)


class SolixOptimizerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Guided 3-step initial setup (starts safely in Shadow Mode)."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {CONF_SHADOW_MODE: True}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            if not (
                flat.get(CONF_P1_NET_POWER_ENTITY) or flat.get(CONF_P1_IMPORT_POWER_ENTITY)
            ):
                errors["base"] = "p1_sensor_required"
            else:
                self._data.update(flat)
                return await self.async_step_prices_solar()

        return self.async_show_form(
            step_id="user",
            data_schema=_meters_schema(self._data),
            errors=errors,
        )

    async def async_step_prices_solar(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            return await self.async_step_battery()

        return self.async_show_form(
            step_id="prices_solar",
            data_schema=_setup_prices_solar_schema(self._data),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            errors = _validate_battery(flat, self._data)
            if not errors:
                self._data.update(flat)
                return self.async_create_entry(title="SolixFlow", data=self._data)

        return self.async_show_form(
            step_id="battery",
            data_schema=_battery_schema(self._data, include_advanced=False),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SolixOptimizerOptionsFlow:
        return SolixOptimizerOptionsFlow(config_entry)


_SECTION_LABELS: dict[str, str] = {
    "meters": "Smart Meter & Battery Sensors",
    "tariff": "Electricity Prices, Fees & Taxes",
    "solar": "Solar Panels & Forecast",
    "battery": "Battery Capacity, Power & Economics",
    "control": "Live Battery Control",
    "habits": "Habits & Quick Toggle Tuning",
}


class SolixOptimizerOptionsFlow(config_entries.OptionsFlow):
    """Direct Configure menu that returns to the menu after each section until Save & Apply."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._data: dict[str, Any] = {**config_entry.data, **config_entry.options}
        self._edited_sections: list[str] = []

    def _mark_edited(self, section_id: str) -> None:
        label = _SECTION_LABELS.get(section_id, section_id)
        if label not in self._edited_sections:
            self._edited_sections.append(label)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if self._edited_sections:
            status = (
                "Updated in this session: "
                + ", ".join(self._edited_sections)
                + ". Pick another section or select 'Save & Apply Changes' when finished."
            )
        else:
            status = (
                "Pick any section to edit. After submitting a section you will return to "
                "this menu — select 'Save & Apply Changes' when you are done."
            )
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "meters",
                "tariff",
                "solar",
                "battery",
                "control",
                "habits",
                "restore_backup",
                "save",
            ],
            description_placeholders={"status": status},
        )

    async def async_step_save(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Persist all changes made in this session and reload SolixFlow once."""
        return self.async_create_entry(title="", data=self._data)

    async def async_step_meters(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            if not (
                flat.get(CONF_P1_NET_POWER_ENTITY) or flat.get(CONF_P1_IMPORT_POWER_ENTITY)
            ):
                errors["base"] = "p1_sensor_required"
            else:
                self._data.update(flat)
                self._mark_edited("meters")
                return await self.async_step_init()

        return self.async_show_form(
            step_id="meters",
            data_schema=_meters_schema(self._data),
            errors=errors,
        )

    async def async_step_tariff(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            self._mark_edited("tariff")
            return await self.async_step_init()

        return self.async_show_form(
            step_id="tariff",
            data_schema=_options_tariff_schema(self._data),
        )

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            self._mark_edited("solar")
            return await self.async_step_init()

        return self.async_show_form(
            step_id="solar",
            data_schema=_options_solar_schema(self._data),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            errors = _validate_battery(flat, self._data)
            if not errors:
                self._data.update(flat)
                self._mark_edited("battery")
                return await self.async_step_init()

        return self.async_show_form(
            step_id="battery",
            data_schema=_battery_schema(self._data, include_advanced=True),
            errors=errors,
        )

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            self._mark_edited("control")
            return await self.async_step_init()

        return self.async_show_form(
            step_id="control",
            data_schema=_options_control_schema(self.hass, self._data),
        )

    async def async_step_habits(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            self._mark_edited("habits")
            return await self.async_step_init()

        return self.async_show_form(
            step_id="habits",
            data_schema=_options_habits_schema(self._data),
        )

    async def async_step_restore_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Restore learned 7-day habits and euro savings, or return to menu if requested."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("go_back"):
                return await self.async_step_init()

            file_id = str(user_input.get("backup_file", "") or "").strip()
            if not file_id:
                errors["backup_file"] = "invalid_backup_json"
            else:

                def _load_uploaded_json(hass: HomeAssistant, upload_id: str) -> dict[str, Any]:
                    from homeassistant.components.file_upload import process_uploaded_file

                    with process_uploaded_file(hass, upload_id) as path:
                        return json.loads(path.read_text(encoding="utf-8"))

                try:
                    payload = await self.hass.async_add_executor_job(
                        _load_uploaded_json, self.hass, file_id
                    )
                    coord = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
                    if coord is None:
                        errors["base"] = "integration_not_loaded"
                    else:
                        await coord.async_restore_backup(payload=payload)
                        self._mark_edited("Backup Restored")
                        return await self.async_step_init()
                except (json.JSONDecodeError, ValueError, OSError):
                    errors["backup_file"] = "invalid_backup_json"

        return self.async_show_form(
            step_id="restore_backup",
            data_schema=vol.Schema(
                {
                    vol.Optional("go_back", default=False): selector.BooleanSelector(),
                    vol.Optional("backup_file"): selector.FileSelector(
                        selector.FileSelectorConfig(accept=".json,application/json")
                    ),
                }
            ),
            errors=errors,
        )
