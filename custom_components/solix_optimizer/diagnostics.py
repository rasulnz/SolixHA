"""Home Assistant Diagnostics support (one-click downloadable JSON backup)."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return downloadable diagnostics including portable habits & euro savings backup."""
    coordinator: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "config": dict(entry.data),
        "options": dict(entry.options),
        "battery_hard_max_power_w": coordinator.battery.hard_max_power_w,
        "shadow_mode": coordinator.controller.config.shadow_mode,
        "smart_feed_in": {
            "enabled": coordinator.smart_feed_in.enabled,
            "bonus_pct": coordinator.smart_feed_in.bonus_pct,
        },
        "backup": coordinator.build_backup_dict(),
    }
