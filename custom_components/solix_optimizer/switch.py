"""Switch entities for SolixHA Battery Optimizer (Shadow Mode, Export, Daily Event Toggles)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="SolixHA Battery Optimizer",
        manufacturer="SolixHA",
        model="Deterministic LP Optimizer",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixHA switches."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixShadowModeSwitch(coord, entry),
            SolixAllowGridExportSwitch(coord, entry),
            SolixNoCookingTonightSwitch(coord, entry),
            SolixAwayTodaySwitch(coord, entry),
            SolixVacationModeSwitch(coord, entry),
            SolixShowTomorrowSwitch(coord, entry),
        ]
    )


class _BaseSolixSwitch(CoordinatorEntity[SolixOptimizerCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = _device_info(entry)


class SolixShadowModeSwitch(_BaseSolixSwitch):
    """Shadow / Dry-Run Mode (ON by default — prevents any Anker hardware commands)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator, entry, "shadow_mode", "Shadow Mode (Dry-Run)", "mdi:shield-check"
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.controller.config.shadow_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_shadow_mode(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_shadow_mode(False)


class SolixAllowGridExportSwitch(_BaseSolixSwitch):
    """Allow profitable feed-in / grid export arbitrage (ON by default)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "allow_grid_export",
            "Allow Grid Export Arbitrage",
            "mdi:transmission-tower-export",
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.battery.allow_grid_export

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_allow_grid_export(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_allow_grid_export(False)


class SolixNoCookingTonightSwitch(_BaseSolixSwitch):
    """One-shot daily toggle: Takeout / Uber Eats / Thuisbezorgd (auto-resets at midnight)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "no_cooking_tonight",
            "No Cooking Tonight (Takeout)",
            "mdi:food-takeout-box",
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.no_cooking_tonight

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_no_cooking_tonight(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_no_cooking_tonight(False)


class SolixAwayTodaySwitch(_BaseSolixSwitch):
    """One-shot daily toggle: Away / Low Usage Today (auto-resets at midnight)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "away_today",
            "Away / Low Usage Today",
            "mdi:home-export-outline",
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.away_today

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_away_today(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_away_today(False)


class SolixVacationModeSwitch(_BaseSolixSwitch, RestoreEntity):
    """Persistent Vacation Mode: profit arbitrage + skip low-W trickle discharge until manually cancelled."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "vacation_mode",
            "Vacation Mode (Profit Arbitrage)",
            "mdi:airplane",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_ON:
            self.coordinator.vacation_mode = True

    @property
    def is_on(self) -> bool:
        return self.coordinator.vacation_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_vacation_mode(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_vacation_mode(False)


class SolixShowTomorrowSwitch(_BaseSolixSwitch):
    """Dashboard UI toggle switching Battery Plan & Price charts between Today and Tomorrow (24h)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "show_tomorrow",
            "Show Tomorrow's Plan",
            "mdi:calendar-arrow-right",
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.show_tomorrow

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_show_tomorrow(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_show_tomorrow(False)
