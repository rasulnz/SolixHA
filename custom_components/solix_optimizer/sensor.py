"""Sensor entities for SolixFlow (SD-card friendly with _unrecorded_attributes)."""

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
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ACTION_IDLE, DOMAIN
from .coordinator import SolixOptimizerCoordinator, build_device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SolixFlow sensors."""
    coord: SolixOptimizerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SolixActionSensor(coord, entry),
            SolixTargetPowerSensor(coord, entry),
            SolixCurrentPriceSensor(coord, entry, is_buy=True),
            SolixCurrentPriceSensor(coord, entry, is_buy=False),
            SolixAveragePriceSensor(coord, entry, is_buy=True),
            SolixAveragePriceSensor(coord, entry, is_buy=False),
            SolixExpectedSavingsSensor(coord, entry),
            SolixHabitLoadForecastSensor(coord, entry),
            SolixReconstructedLoadSensor(coord, entry),
            SolixLastCommandSensor(coord, entry),
            SolixPeriodSavingsSensor(coord, entry, "today", "Savings Today"),
            SolixPeriodSavingsSensor(coord, entry, "week", "Savings This Week"),
            SolixPeriodSavingsSensor(coord, entry, "month", "Savings This Month"),
            SolixPeriodSavingsSensor(coord, entry, "year", "Savings This Year"),
            SolixPeriodSavingsSensor(coord, entry, "total", "Savings Total", is_total=True),
            SolixSavingsBrowserSensor(coord, entry),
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
        self._attr_device_info = build_device_info(entry)


class SolixActionSensor(_BaseSolixSensor):
    """Current optimal 4-state supervisory action + Today/Tomorrow chart-ready schedule."""

    # AGENT INVARIANT (Raspberry Pi SD-Card Safety):
    # Exclude large arrays (`schedule`) AND per-solve transient strings/timings
    # (`status_note`, `solve_time_ms`) from HA Recorder SQLite so `state_attributes`
    # rows are NOT rewritten every 15 minutes when the discrete action hasn't changed.
    # Lovelace UI / ApexCharts still read 100% of these attributes live from RAM.
    _unrecorded_attributes = frozenset(
        {
            "schedule",
            "status_note",
            "solve_time_ms",
            "battery_temperature_c",
            "terminal_soc_pct",
            "terminal_price_eur_kwh",
        }
    )
    _attr_icon = "mdi:battery-sync"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "action", "Optimizer Action")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_chart_day_listener(self._handle_chart_day_update)
        )

    @callback
    def _handle_chart_day_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        if self.coordinator.data is None:
            return ACTION_IDLE
        return self.coordinator.data.current_action

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        res = self.coordinator.data
        if res is None:
            return {"schedule": self.coordinator.get_combined_chart_schedule()}
        temp_c = self.coordinator.read_battery_temperature_c()
        return {
            "solve_time_ms": round(res.solve_time_ms, 2),
            "terminal_soc_pct": round(res.terminal_soc_pct, 1),
            "terminal_price_eur_kwh": round(res.terminal_price_eur_kwh, 4),
            "hard_max_power_w": round(self.coordinator.battery.hard_max_power_w),
            "battery_temperature_c": round(temp_c, 1) if temp_c is not None else None,
            "shadow_mode": self.coordinator.controller.config.shadow_mode,
            "status_note": self.coordinator.build_status_note(),
            "schedule": self.coordinator.get_combined_chart_schedule(),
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


class SolixCurrentPriceSensor(_BaseSolixSensor):
    """Current 15-minute all-in Buy or Sell electricity price (€/kWh, 5 decimals)."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "€/kWh"
    _attr_icon = "mdi:currency-eur"

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        is_buy: bool,
    ) -> None:
        key = "current_buy_price" if is_buy else "current_sell_price"
        name = "Current Buy Price" if is_buy else "Current Sell Price"
        super().__init__(coordinator, entry, key, name)
        self._is_buy = is_buy

    @property
    def native_value(self) -> float | None:
        res = self.coordinator.data
        if res is None or res.current_slot is None:
            return None
        val = res.current_slot.buy_price if self._is_buy else res.current_slot.sell_price
        return round(val, 5)


class SolixAveragePriceSensor(_BaseSolixSensor):
    """Duration-weighted average all-in Buy or Sell price across the horizon (€/kWh, 5 decimals)."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "€/kWh"
    _attr_icon = "mdi:chart-bell-curve"

    def __init__(
        self,
        coordinator: SolixOptimizerCoordinator,
        entry: ConfigEntry,
        is_buy: bool,
    ) -> None:
        key = "average_buy_price" if is_buy else "average_sell_price"
        name = "Average Buy Price" if is_buy else "Average Sell Price"
        super().__init__(coordinator, entry, key, name)
        self._is_buy = is_buy

    @property
    def native_value(self) -> float | None:
        res = self.coordinator.data
        if res is None or not res.slots:
            return None
        total_h = 0.0
        weighted = 0.0
        for s in res.slots:
            dt = max(0.0, (s.end - s.start).total_seconds() / 3600.0)
            if dt <= 0.0:
                continue
            weighted += (s.buy_price if self._is_buy else s.sell_price) * dt
            total_h += dt
        if total_h <= 0.0:
            return None
        return round(weighted / total_h, 5)


class SolixExpectedSavingsSensor(_BaseSolixSensor):
    """LP projected savings (€) over the current price horizon."""

    _unrecorded_attributes = frozenset({"optimized_cost_eur", "baseline_cost_eur"})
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

    # Exclude `forecast_24h` (large array) and `total_observations` (increments every 15m)
    # to avoid forcing new `state_attributes` rows into SQLite 96x/day.
    _unrecorded_attributes = frozenset({"forecast_24h", "total_observations"})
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
            "home_all_day": self.coordinator.home_all_day,
            "vacation_mode": self.coordinator.vacation_mode,
        }
        if res is not None:
            attrs["forecast_24h"] = [
                {"start": s.start.isoformat(), "load_w": round(s.load_forecast_w)}
                for s in res.slots[:96]
            ]
        return attrs


class SolixReconstructedLoadSensor(_BaseSolixSensor):
    """Live gross household load (W) with P1 + PV + battery breakdown."""

    # Exclude detailed breakdown dict from SQLite attribute table; state itself is already
    # throttled to >= 25 W AND >= 5 min via register_load_listener.
    _unrecorded_attributes = frozenset(
        {
            "p1_net_w",
            "pv_w",
            "battery_charge_w",
            "battery_discharge_w",
            "battery_net_w",
            "reconstructed_load_w",
            "pv_included_in_balance",
        }
    )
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
    def _handle_coordinator_update(self) -> None:
        """Skip 15-min/toggle coordinator broadcasts so >=25 W & >=300s throttle stays strict."""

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
    """Last intended (shadow) or applied command to the home battery."""

    # Exclude `timestamp` so identical commands reuse the same SQLite attributes_id row
    _unrecorded_attributes = frozenset({"timestamp"})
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

    # Exclude secondary breakdown attributes so Shadow Mode 15-min ticks don't write
    # 5 x 96 = 480 JSON attribute rows/day to SQLite when net_eur hasn't changed.
    _unrecorded_attributes = frozenset(
        {
            "gross_savings_eur",
            "degradation_cost_eur",
            "shadow_simulated_eur",
            "battery_charged_kwh",
            "battery_discharged_kwh",
        }
    )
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


class SolixSavingsBrowserSensor(_BaseSolixSensor):
    """Interactive RAM-only Euro Savings browser (Day/Week/Month/Year + Prev/Next)."""

    # Exclude all interactive browse attributes from HA Recorder SQLite so clicking
    # Previous/Next or switching Day/Week/Month/Year causes ZERO SD-card attribute writes.
    _unrecorded_attributes = frozenset(
        {
            "summary_md",
            "period_label",
            "period",
            "offset",
            "gross_savings_eur",
            "degradation_cost_eur",
            "shadow_simulated_eur",
            "battery_charged_kwh",
            "battery_discharged_kwh",
        }
    )
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_icon = "mdi:calendar-search"

    def __init__(self, coordinator: SolixOptimizerCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "savings_browser", "Savings Browser")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.register_savings_browser_listener(self._handle_browser_update)
        )

    @callback
    def _handle_browser_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        data = self.coordinator.savings.browse_period(
            dt_util.now().date(),
            period=self.coordinator.savings_browse_period,
            offset=self.coordinator.savings_browse_offset,
        )
        return round(data["summary"].net_eur, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        today = dt_util.now().date()
        period = self.coordinator.savings_browse_period
        offset = self.coordinator.savings_browse_offset
        shadow = self.coordinator.controller.config.shadow_mode
        data = self.coordinator.savings.browse_period(today, period=period, offset=offset)
        attrs = data["summary"].to_attributes()
        attrs["period"] = data["period"]
        attrs["offset"] = data["offset"]
        attrs["period_label"] = data["label"]
        attrs["summary_md"] = self.coordinator.savings.format_browse_markdown(
            today, period=period, offset=offset, shadow_mode=shadow
        )
        return attrs
