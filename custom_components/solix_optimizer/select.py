"""Select entities for SolixFlow (interactive Euro Savings period browser)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator, build_device_info

_PERIOD_OPTIONS = ["Day", "Week", "Month", "Year"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixFlow select entities."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixSavingsPeriodSelect(coord, entry),
            SolixChartDaySelect(coord, entry),
        ]
    )


class SolixSavingsPeriodSelect(SelectEntity):
    """RAM-only selector for browsing Euro Savings by Day, Week, Month, or Year."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-range"
    _attr_options = _PERIOD_OPTIONS

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_savings_browse_period"
        self._attr_name = "Savings Browse Period"
        self._attr_device_info = build_device_info(entry)

    @property
    def current_option(self) -> str:
        cur = self.coordinator.savings_browse_period.capitalize()
        return cur if cur in _PERIOD_OPTIONS else "Day"

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_savings_browse_period(option.lower())
        self.async_write_ha_state()


class SolixChartDaySelect(CoordinatorEntity[SolixOptimizerCoordinator], SelectEntity):
    """RAM-only selector for browsing Battery Plan & Price charts (Tomorrow / Today / past 7d)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_chart_day"
        self._attr_name = "Chart Day"
        self._attr_device_info = build_device_info(entry)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_chart_day_listener(self._handle_chart_day_update)
        )

    @callback
    def _handle_chart_day_update(self) -> None:
        self.async_write_ha_state()

    @property
    def options(self) -> list[str]:
        return self.coordinator.available_chart_day_options()

    @property
    def current_option(self) -> str:
        label = self.coordinator.chart_day_label_for_offset(
            self.coordinator.chart_day_offset
        )
        opts = self.options
        return label if label in opts else "Today"

    async def async_select_option(self, option: str) -> None:
        offset = self.coordinator.chart_day_offset_for_label(option)
        self.coordinator.set_chart_day_offset(offset)
