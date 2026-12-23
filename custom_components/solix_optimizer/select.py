"""Select entities for SolixFlow (interactive Euro Savings period browser)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator

_PERIOD_OPTIONS = ["Day", "Week", "Month", "Year"]


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="SolixFlow",
        manufacturer="SolixFlow",
        model="Deterministic LP Optimizer",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixFlow select entities."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([SolixSavingsPeriodSelect(coord, entry)])


class SolixSavingsPeriodSelect(CoordinatorEntity[SolixOptimizerCoordinator], SelectEntity):
    """RAM-only selector for browsing Euro Savings by Day, Week, Month, or Year."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-range"
    _attr_options = _PERIOD_OPTIONS

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_savings_browse_period"
        self._attr_name = "Savings Browse Period"
        self._attr_device_info = _device_info(entry)

    @property
    def current_option(self) -> str:
        cur = self.coordinator.savings_browse_period.capitalize()
        return cur if cur in _PERIOD_OPTIONS else "Day"

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_savings_browse_period(option.lower())
        self.async_write_ha_state()
