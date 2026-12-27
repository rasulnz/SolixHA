"""SolixFlow Home Assistant integration entry point."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import entity_registry as er

from .const import (
    DEFAULT_BACKUP_FILENAME,
    DEFAULT_BOOTSTRAP_DAYS,
    DOMAIN,
    PLATFORMS,
    SERVICE_BOOTSTRAP_HABITS,
    SERVICE_EXPORT_BACKUP,
    SERVICE_NAVIGATE_CHART,
    SERVICE_NAVIGATE_SAVINGS,
    SERVICE_REOPTIMIZE,
    SERVICE_RESTORE_BACKUP,
)
from .coordinator import SolixOptimizerCoordinator
from .dashboard import async_register_dashboard, async_unregister_dashboard

_LOGGER = logging.getLogger(__name__)

# Legacy entity unique_id suffixes removed to keep the entity list compact
_REMOVED_ENTITY_KEYS: frozenset[str] = frozenset(
    {
        "reoptimize",
        "export_backup",
        "savings_prev",
        "savings_current",
        "savings_next",
        "chart_prev_day",
        "chart_today",
        "chart_next_day",
        "show_tomorrow",
        "average_buy_price",
        "average_sell_price",
        "savings_today",
        "savings_week",
        "savings_month",
        "savings_year",
        "savings_total",
    }
)


def _cleanup_removed_entities(hass: HomeAssistant, entry_id: str) -> None:
    """Remove obsolete entity registry entries left over from earlier versions."""
    registry = er.async_get(hass)
    prefix = f"{entry_id}_"
    for ent in list(er.async_entries_for_config_entry(registry, entry_id)):
        if (
            ent.unique_id
            and ent.unique_id.startswith(prefix)
            and ent.unique_id[len(prefix) :] in _REMOVED_ENTITY_KEYS
        ):
            registry.async_remove(ent.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SolixFlow from a config entry."""
    _cleanup_removed_entities(hass, entry.entry_id)
    coordinator = SolixOptimizerCoordinator(hass, entry)
    await coordinator.async_initialize()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_register_dashboard(hass, entry)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    _register_services(hass)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry when user saves Options Flow changes."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and flush RAM stores cleanly."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    coordinator: SolixOptimizerCoordinator | None = hass.data.get(DOMAIN, {}).pop(
        entry.entry_id, None
    )
    if coordinator is not None:
        await coordinator.async_shutdown()
    if not hass.data.get(DOMAIN):
        await async_unregister_dashboard(hass)
    return unload_ok


def _get_coordinators(hass: HomeAssistant) -> list[SolixOptimizerCoordinator]:
    return list(hass.data.get(DOMAIN, {}).values())


def _register_services(hass: HomeAssistant) -> None:
    """Register domain services once."""
    if hass.services.has_service(DOMAIN, SERVICE_REOPTIMIZE):
        return

    async def _handle_reoptimize(_call: ServiceCall) -> None:
        for coord in _get_coordinators(hass):
            await coord.async_request_refresh()

    async def _handle_bootstrap(call: ServiceCall) -> None:
        days = int(call.data.get("days", DEFAULT_BOOTSTRAP_DAYS))
        for coord in _get_coordinators(hass):
            await coord.async_bootstrap_habits(days=days)
            await coord.async_request_refresh()

    async def _handle_export_backup(call: ServiceCall) -> ServiceResponse:
        filename = call.data.get("filename", DEFAULT_BACKUP_FILENAME)
        results: dict[str, Any] = {}
        for coord in _get_coordinators(hass):
            path_str, payload = await coord.async_export_backup(filename=filename)
            results[coord.entry.entry_id] = {"path": path_str, "backup": payload}
        return results

    async def _handle_restore_backup(call: ServiceCall) -> ServiceResponse:
        file_path = call.data.get("file_path")
        payload = call.data.get("payload")
        results: dict[str, Any] = {}
        for coord in _get_coordinators(hass):
            stats = await coord.async_restore_backup(file_path=file_path, payload=payload)
            results[coord.entry.entry_id] = stats
        return results

    async def _handle_navigate_chart(call: ServiceCall) -> None:
        direction = str(call.data.get("direction", "today")).strip().lower()
        for coord in _get_coordinators(hass):
            if direction == "previous":
                coord.step_chart_day_offset(-1)
            elif direction == "next":
                coord.step_chart_day_offset(1)
            else:
                coord.set_chart_day_offset(0)

    async def _handle_navigate_savings(call: ServiceCall) -> None:
        direction = str(call.data.get("direction", "current")).strip().lower()
        for coord in _get_coordinators(hass):
            if direction == "previous":
                coord.step_savings_browse_offset(1)
            elif direction == "next":
                coord.step_savings_browse_offset(-1)
            else:
                coord.reset_savings_browse_offset()

    hass.services.async_register(DOMAIN, SERVICE_REOPTIMIZE, _handle_reoptimize)
    hass.services.async_register(
        DOMAIN,
        SERVICE_BOOTSTRAP_HABITS,
        _handle_bootstrap,
        schema=vol.Schema({vol.Optional("days", default=DEFAULT_BOOTSTRAP_DAYS): vol.All(int, vol.Range(min=1, max=90))}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_EXPORT_BACKUP,
        _handle_export_backup,
        schema=vol.Schema({vol.Optional("filename", default=DEFAULT_BACKUP_FILENAME): str}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESTORE_BACKUP,
        _handle_restore_backup,
        schema=vol.Schema(
            {
                vol.Optional("file_path"): str,
                vol.Optional("payload"): dict,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_NAVIGATE_CHART,
        _handle_navigate_chart,
        schema=vol.Schema(
            {vol.Required("direction"): vol.In(["previous", "today", "next"])}
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_NAVIGATE_SAVINGS,
        _handle_navigate_savings,
        schema=vol.Schema(
            {vol.Required("direction"): vol.In(["previous", "current", "next"])}
        ),
    )
