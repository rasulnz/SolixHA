"""Switch entities for SolixFlow (Shadow Mode, Export, Daily Event Toggles)."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SolixOptimizerCoordinator, build_device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixFlow switches."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixShadowModeSwitch(coord, entry),
            SolixAllowGridExportSwitch(coord, entry),
            SolixNoCookingTonightSwitch(coord, entry),
            SolixAwayTodaySwitch(coord, entry),
            SolixHomeAllDaySwitch(coord, entry),
            SolixVacationModeSwitch(coord, entry),
            SolixShowTomorrowSwitch(coord, entry),
            SolixChartDayAwaySwitch(coord, entry),
            SolixChartDayNoCookingSwitch(coord, entry),
            SolixChartDayHomeAllDaySwitch(coord, entry),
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
        self._attr_device_info = build_device_info(entry)


class SolixShadowModeSwitch(_BaseSolixSwitch):
    """Shadow / Dry-Run Mode (ON by default — prevents any battery hardware commands)."""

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


class SolixHomeAllDaySwitch(_BaseSolixSwitch, RestoreEntity):
    """Smart one-shot toggle: Home All Day / High Load (resets at midnight, or tomorrow midnight if enabled >= 18:00)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "home_all_day",
            "Home All Day (High Load)",
            "mdi:home-lightning-bolt-outline",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_ON:
            raw_until = last_state.attributes.get("active_until")
            active_until: date | None = None
            if isinstance(raw_until, str):
                try:
                    active_until = date.fromisoformat(raw_until)
                except ValueError:
                    active_until = None
            self.hass.async_create_task(
                self.coordinator.async_restore_home_all_day(active_until)
            )

    @property
    def is_on(self) -> bool:
        return self.coordinator.home_all_day

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        until = self.coordinator.home_all_day_until
        return {"active_until": until.isoformat() if until is not None else None}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_home_all_day(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_home_all_day(False)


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
            self.hass.async_create_task(self.coordinator.async_restore_vacation_mode())

    @property
    def is_on(self) -> bool:
        return self.coordinator.vacation_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_vacation_mode(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_vacation_mode(False)


class SolixShowTomorrowSwitch(SwitchEntity):
    """RAM-only UI toggle switching charts between Today and Tomorrow (no 15-min fan-out)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-arrow-right"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_show_tomorrow"
        self._attr_name = "Show Tomorrow's Plan"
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
    def is_on(self) -> bool:
        return self.coordinator.show_tomorrow

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_show_tomorrow(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_show_tomorrow(False)


class _BaseChartDayFlagSwitch(SwitchEntity):
    """Base switch bound to the currently selected past day (< today) in the 7-day chart."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"date"})

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
        flag_name: str,
    ) -> None:
        self.coordinator = coordinator
        self._flag_name = flag_name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = icon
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
    def is_on(self) -> bool:
        return self.coordinator.get_selected_past_day_flag(self._flag_name)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        selected = self.coordinator.selected_past_chart_date()
        return {"date": selected.isoformat() if selected is not None else None}


class SolixChartDayAwaySwitch(_BaseChartDayFlagSwitch):
    """Retroactively flag the selected past chart day as Away (exclude full day from habits)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "chart_day_away",
            "Selected Past Day: Away",
            "mdi:home-export-outline",
            "away",
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(away=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(away=False)


class SolixChartDayNoCookingSwitch(_BaseChartDayFlagSwitch):
    """Retroactively flag the selected past chart day as No Cooking (exclude evening window)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "chart_day_no_cooking",
            "Selected Past Day: No Cooking",
            "mdi:food-takeout-box",
            "no_cooking",
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(no_cooking=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(no_cooking=False)


class SolixChartDayHomeAllDaySwitch(_BaseChartDayFlagSwitch):
    """Retroactively flag the selected past chart day as Home All Day (exclude daytime window)."""

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            "chart_day_home_all_day",
            "Selected Past Day: Home All Day",
            "mdi:home-lightning-bolt-outline",
            "home_all_day",
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(home_all_day=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_selected_past_day_flag(home_all_day=False)
