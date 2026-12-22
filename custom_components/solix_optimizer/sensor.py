"""Sensor entities for SolixHA Battery Optimizer (SD-card friendly with _unrecorded_attributes)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ACTION_IDLE, DOMAIN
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
    """Set up SolixHA sensors."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixActionSensor(coord, entry),
            SolixTargetPowerSensor(coord, entry),
            SolixExpectedSavingsSensor(coord, entry),
            SolixHabitLoadForecastSensor(coord, entry),
            SolixReconstructedLoadSensor(coord, entry),
            SolixLastCommandSensor(coord, entry),
            SolixPeriodSavingsSensor(coord, entry, "today", "Savings Today"),
            SolixPeriodSavingsSensor(coord, entry, "week", "Savings This Week"),
            SolixPeriodSavingsSensor(coord, entry, "month", "Savings This Month"),
            SolixPeriodSavingsSensor(coord, entry, "year", "Savings This Year"),
            SolixPeriodSavingsSensor(coord, entry, "total", "Savings Total", is_total=True),
        ]
    )


class _BaseSolixSensor(CoordinatorEntity[SolixOptimizerCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_device_info = _device_info(entry)


class SolixActionSensor(_BaseSolixSensor):
    """Current optimal 4-state supervisory action + Today/Tomorrow chart-ready schedule."""

    # Prevent HA Recorder from writing large JSON schedule arrays to Raspberry Pi SD card
    _unrecorded_attributes = frozenset({"schedule"})
    _attr_icon = "mdi:battery-sync"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "action", "Optimizer Action")

    @property
    def native_value(self) -> str:
        if self.coordinator.data is None:
            return ACTION_IDLE
        return self.coordinator.data.current_action

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        res = self.coordinator.data
        if res is None:
            return {"schedule": []}
        return {
            "solve_time_ms": round(res.solve_time_ms, 2),
            "terminal_soc_pct": round(res.terminal_soc_pct, 1),
            "terminal_price_eur_kwh": round(res.terminal_price_eur_kwh, 4),
            "hard_max_power_w": round(self.coordinator.battery.hard_max_power_w),
            "shadow_mode": self.coordinator.controller.config.shadow_mode,
            "schedule": res.to_schedule_attributes(),
        }


class SolixTargetPowerSensor(_BaseSolixSensor):
    """Signed battery AC target power (+W = charge, -W = discharge)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "target_power", "Target Battery Power")

    @property
    def native_value(self) -> float:
        if self.coordinator.data is None:
            return 0.0
        return round(self.coordinator.data.current_target_power_w, 1)


class SolixExpectedSavingsSensor(_BaseSolixSensor):
    """LP projected savings (€) over the current price horizon."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_icon = "mdi:piggy-bank"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "expected_savings_today", "Expected Savings Horizon")

    @property
    def native_value(self) -> float:
        if self.coordinator.data is None:
            return 0.0
        return round(self.coordinator.data.expected_savings_eur, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        res = self.coordinator.data
        if res is None:
            return {}
        return {
            "optimized_cost_eur": round(res.total_cost_eur, 2),
            "baseline_cost_eur": round(res.baseline_cost_eur, 2),
        }


class SolixHabitLoadForecastSensor(_BaseSolixSensor):
    """Current slot habit load forecast (W) + 24h forecast array (unrecorded on SD card)."""

    _unrecorded_attributes = frozenset({"forecast_24h"})
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:chart-timeline-variant"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "habit_load_forecast", "Habit Load Forecast")

    @property
    def native_value(self) -> float | None:
        res = self.coordinator.data
        if res is None or not res.slots:
            return None
        return round(res.slots[0].load_forecast_w, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        res = self.coordinator.data
        fc = self.coordinator.forecaster
        attrs: dict[str, Any] = {
            "habit_window_weeks": fc.habit_window_weeks,
            "ewma_alpha": round(fc.alpha, 3),
            "total_observations": fc.total_observations,
            "bootstrapped": fc.is_bootstrapped,
            "no_cooking_tonight": self.coordinator.no_cooking_tonight,
            "away_today": self.coordinator.away_today,
            "vacation_mode": self.coordinator.vacation_mode,
        }
        if res is not None:
            attrs["forecast_24h"] = [
                {"start": s.start.isoformat(), "load_w": round(s.load_forecast_w)}
                for s in res.slots[:96]
            ]
        return attrs


class SolixReconstructedLoadSensor(_BaseSolixSensor):
    """Live gross household load (W) with P1 + PV + Anker battery breakdown."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:home-lightning-bolt"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "reconstructed_load", "Reconstructed Household Load")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_load_listener(self._handle_throttled_load)
        )

    @callback
    def _handle_throttled_load(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        bd = self.coordinator.latest_breakdown
        return round(bd.reconstructed_load_w, 1) if bd is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bd = self.coordinator.latest_breakdown
        return bd.to_attributes() if bd is not None else {}


class SolixLastCommandSensor(_BaseSolixSensor):
    """Last intended (shadow) or applied command to Anker SOLIX."""

    _attr_icon = "mdi:console-line"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "last_command", "Last Controller Command")

    @property
    def native_value(self) -> str:
        cmd = self.coordinator.last_command
        return cmd.summary() if cmd is not None else "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cmd = self.coordinator.last_command
        if cmd is None:
            return {}
        return {
            "timestamp": cmd.timestamp.isoformat(),
            "action": cmd.action,
            "target_mode": cmd.target_mode,
            "total_target_w": round(cmd.total_target_w, 1),
            "per_unit_target_w": cmd.per_unit_target_w,
            "shadow_mode": cmd.shadow_mode,
            "applied": cmd.applied,
            "reason": cmd.reason,
        }


class SolixPeriodSavingsSensor(_BaseSolixSensor):
    """Persisted realized euro savings over today, week, month, year, or lifetime total."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_icon = "mdi:currency-eur"

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        period: str,
        name: str,
        is_total: bool = False,
    ) -> None:
        super().__init__(coordinator, entry, f"savings_{period}", name)
        self._period = period
        if is_total:
            self._attr_state_class = SensorStateClass.TOTAL

    def _get_summary(self):
        today = dt_util.now().date()
        tracker = self.coordinator.savings
        if self._period == "today":
            return tracker.summary_today(today)
        if self._period == "week":
            return tracker.summary_week(today)
        if self._period == "month":
            return tracker.summary_month(today)
        if self._period == "year":
            return tracker.summary_year(today)
        return tracker.summary_total()

    @property
    def native_value(self) -> float:
        return round(self._get_summary().net_eur, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._get_summary().to_attributes()
