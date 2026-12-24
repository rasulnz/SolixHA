"""Button entities for SolixFlow (Force Re-Optimize & Export Backup)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator, build_device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixFlow action buttons."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixReoptimizeButton(coord, entry),
            SolixExportBackupButton(coord, entry),
            SolixSavingsNavButton(
                coord, entry, "savings_prev", "Savings Previous", "mdi:chevron-left", delta=1
            ),
            SolixSavingsNavButton(
                coord, entry, "savings_current", "Savings Current", "mdi:calendar-today", delta=0
            ),
            SolixSavingsNavButton(
                coord, entry, "savings_next", "Savings Next", "mdi:chevron-right", delta=-1
            ),
            SolixChartNavButton(
                coord, entry, "chart_prev_day", "Chart Previous Day", "mdi:chevron-left", delta=-1
            ),
            SolixChartNavButton(
                coord, entry, "chart_today", "Chart Today", "mdi:calendar-today", delta=0
            ),
            SolixChartNavButton(
                coord, entry, "chart_next_day", "Chart Next Day", "mdi:chevron-right", delta=1
            ),
        ]
    )


class _BaseSolixButton(ButtonEntity):
    """Base action button (no CoordinatorEntity subscription -> zero 15-min state churn)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = build_device_info(entry)


class SolixReoptimizeButton(_BaseSolixButton):
    """Trigger immediate deterministic LP re-optimization."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "reoptimize", "Re-Optimize Now", "mdi:refresh-auto")

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()


class SolixExportBackupButton(_BaseSolixButton):
    """Export portable JSON backup of 7-day habits and euro savings to /config/."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "export_backup",
            "Export Habits & Savings Backup",
            "mdi:content-save-move",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_export_backup()


class SolixSavingsNavButton(_BaseSolixButton):
    """RAM-only Previous / Current / Next navigation button for Euro Savings browser."""

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
        delta: int,
    ) -> None:
        super().__init__(coordinator, entry, key, name, icon)
        self._delta = delta

    async def async_press(self) -> None:
        if self._delta == 0:
            self.coordinator.reset_savings_browse_offset()
        else:
            self.coordinator.step_savings_browse_offset(self._delta)


class SolixChartNavButton(_BaseSolixButton):
    """RAM-only Previous / Today / Next Day navigation button for Battery Plan & Price charts."""

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
        delta: int,
    ) -> None:
        super().__init__(coordinator, entry, key, name, icon)
        self._delta = delta

    async def async_press(self) -> None:
        if self._delta == 0:
            self.coordinator.set_chart_day_offset(0)
        else:
            self.coordinator.step_chart_day_offset(self._delta)
