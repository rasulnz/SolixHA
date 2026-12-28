"""Typed data models for the SolixFlow."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .const import (
    ACTION_CHARGE,
    ACTION_DISCHARGE_EXPORT,
    ACTION_IDLE,
    ACTION_SELF_CONSUMPTION,
    DEFAULT_CAPACITY_KWH,
    DEFAULT_COLD_CAPACITY_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_5C,
    DEFAULT_COLD_DERATING_START_C,
    DEFAULT_COLD_DISCHARGE_FACTOR_0C,
    DEFAULT_CONNECTION_GROUPS,
    DEFAULT_DEGRADATION_COST_EUR_KWH,
    DEFAULT_MAX_CHARGE_POWER_W,
    DEFAULT_MAX_DISCHARGE_POWER_W,
    DEFAULT_MAX_POWER_PER_UNIT_W,
    DEFAULT_MAX_SOC_PCT,
    DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
    DEFAULT_MIN_SOC_PCT,
    DEFAULT_MIN_SWITCH_GAIN_EUR,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SMART_FEED_IN_BONUS_PCT,
    DEFAULT_SMART_FEED_IN_ENABLED,
)


@dataclass(slots=True)
class BatteryConfig:
    """Physical and economic parameters for one or more home battery units.

    Enforces connection-group power guardrails:
        0 <= max_charge_power_w <= connection_groups * max_power_per_unit_w
        0 <= max_discharge_power_w <= connection_groups * max_power_per_unit_w
    """

    capacity_kwh: float = DEFAULT_CAPACITY_KWH
    connection_groups: int = DEFAULT_CONNECTION_GROUPS
    max_power_per_unit_w: float = DEFAULT_MAX_POWER_PER_UNIT_W
    max_charge_power_w: float = DEFAULT_MAX_CHARGE_POWER_W
    max_discharge_power_w: float = DEFAULT_MAX_DISCHARGE_POWER_W
    round_trip_efficiency: float = DEFAULT_ROUND_TRIP_EFFICIENCY
    min_soc_pct: float = DEFAULT_MIN_SOC_PCT
    max_soc_pct: float = DEFAULT_MAX_SOC_PCT
    degradation_cost_eur_kwh: float = DEFAULT_DEGRADATION_COST_EUR_KWH
    min_profit_margin_eur_kwh: float = DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH
    min_switch_gain_eur: float = DEFAULT_MIN_SWITCH_GAIN_EUR
    allow_grid_export: bool = True
    min_useful_discharge_w: float = 0.0  # >0 in Vacation Mode to skip tiny trickle self-consumption

    def __post_init__(self) -> None:
        if self.capacity_kwh <= 0:
            raise ValueError("capacity_kwh must be > 0")
        if self.connection_groups < 1:
            raise ValueError("connection_groups must be >= 1")
        if self.max_power_per_unit_w <= 0:
            raise ValueError("max_power_per_unit_w must be > 0")
        if not (0.5 <= self.round_trip_efficiency <= 1.0):
            raise ValueError("round_trip_efficiency must be in [0.5, 1.0]")
        if not (0.0 <= self.min_soc_pct < self.max_soc_pct <= 100.0):
            raise ValueError("Require 0 <= min_soc_pct < max_soc_pct <= 100")
        if self.degradation_cost_eur_kwh < 0:
            raise ValueError("degradation_cost_eur_kwh must be >= 0")
        if self.min_profit_margin_eur_kwh < 0:
            raise ValueError("min_profit_margin_eur_kwh must be >= 0")
        if self.min_switch_gain_eur < 0:
            raise ValueError("min_switch_gain_eur must be >= 0")

        # Clamp charge/discharge power to hardware connection-group guardrail
        hard_limit = self.hard_max_power_w
        self.max_charge_power_w = max(0.0, min(float(self.max_charge_power_w), hard_limit))
        self.max_discharge_power_w = max(0.0, min(float(self.max_discharge_power_w), hard_limit))

    @property
    def hard_max_power_w(self) -> float:
        """Maximum safe total AC power across all independent connection groups."""
        return float(self.connection_groups) * float(self.max_power_per_unit_w)

    @property
    def eta_charge(self) -> float:
        """One-way AC->DC charging efficiency."""
        return math.sqrt(self.round_trip_efficiency)

    @property
    def eta_discharge(self) -> float:
        """One-way DC->AC discharging efficiency."""
        return math.sqrt(self.round_trip_efficiency)

    @property
    def min_energy_kwh(self) -> float:
        return self.capacity_kwh * (self.min_soc_pct / 100.0)

    @property
    def max_energy_kwh(self) -> float:
        return self.capacity_kwh * (self.max_soc_pct / 100.0)

    @property
    def effective_cycle_cost_eur_kwh(self) -> float:
        """Total throughput cost hurdle (degradation + optional extra profit margin)."""
        return self.degradation_cost_eur_kwh + self.min_profit_margin_eur_kwh


@dataclass(slots=True)
class ColdDeratingConfig:
    """User-configurable LFP cold-weather BMS power & capacity derating curve."""

    start_temp_c: float = DEFAULT_COLD_DERATING_START_C
    charge_factor_5c: float = DEFAULT_COLD_CHARGE_FACTOR_5C
    charge_factor_0c: float = DEFAULT_COLD_CHARGE_FACTOR_0C
    discharge_factor_0c: float = DEFAULT_COLD_DISCHARGE_FACTOR_0C
    capacity_factor_0c: float = DEFAULT_COLD_CAPACITY_FACTOR_0C


def apply_temperature_derating(
    battery: BatteryConfig,
    temp_c: float | None,
    derating: ColdDeratingConfig | None = None,
) -> BatteryConfig:
    """Apply smooth configurable LFP cold-weather BMS power throttling & capacity derating."""
    cfg = derating or ColdDeratingConfig()
    start_c = max(6.0, float(cfg.start_temp_c))
    if temp_c is None or temp_c >= start_c:
        return battery

    ch_5 = max(0.0, min(1.0, float(cfg.charge_factor_5c)))
    ch_0 = max(0.0, min(ch_5, float(cfg.charge_factor_0c)))
    dis_0 = max(0.2, min(1.0, float(cfg.discharge_factor_0c)))
    cap_0 = max(0.5, min(1.0, float(cfg.capacity_factor_0c)))

    # Midpoint at 5°C for discharge & capacity (proportional between 0°C and start_c)
    dis_5 = dis_0 + (1.0 - dis_0) * (5.0 / start_c)
    cap_5 = cap_0 + (1.0 - cap_0) * (5.0 / start_c)

    if temp_c >= 5.0:
        frac = (temp_c - 5.0) / max(1.0, start_c - 5.0)
        ch_mult = ch_5 + (1.0 - ch_5) * frac
        dis_mult = dis_5 + (1.0 - dis_5) * frac
        cap_mult = cap_5 + (1.0 - cap_5) * frac
    elif temp_c >= 0.0:
        frac = temp_c / 5.0
        ch_mult = ch_0 + (ch_5 - ch_0) * frac
        dis_mult = dis_0 + (dis_5 - dis_0) * frac
        cap_mult = cap_0 + (cap_5 - cap_0) * frac
    else:
        # Smooth LFP self-heating envelope from 0°C down to -15°C (rated to -20°C):
        # Gradually ramps from 0°C factor down to 5% charge floor instead of hard-locking at -0.1°C.
        sub_frac = min(1.0, abs(temp_c) / 15.0)
        ch_floor = min(ch_0, 0.05)
        ch_mult = ch_0 - (ch_0 - ch_floor) * sub_frac
        dis_mult = max(0.2, dis_0 - 0.15 * sub_frac)
        cap_mult = max(0.5, cap_0 - 0.06 * sub_frac)

    return BatteryConfig(
        capacity_kwh=round(battery.capacity_kwh * cap_mult, 3),
        connection_groups=battery.connection_groups,
        max_power_per_unit_w=battery.max_power_per_unit_w,
        max_charge_power_w=round(battery.max_charge_power_w * ch_mult, 1),
        max_discharge_power_w=round(battery.max_discharge_power_w * dis_mult, 1),
        round_trip_efficiency=battery.round_trip_efficiency,
        min_soc_pct=battery.min_soc_pct,
        max_soc_pct=battery.max_soc_pct,
        degradation_cost_eur_kwh=battery.degradation_cost_eur_kwh,
        min_profit_margin_eur_kwh=battery.min_profit_margin_eur_kwh,
        min_switch_gain_eur=battery.min_switch_gain_eur,
        allow_grid_export=battery.allow_grid_export,
        min_useful_discharge_w=battery.min_useful_discharge_w,
    )


@dataclass(slots=True)
class SmartFeedInConfig:
    """Smart Feed-In (Slim Terugleveren) configuration for dynamic energy providers."""

    enabled: bool = DEFAULT_SMART_FEED_IN_ENABLED
    bonus_pct: float = DEFAULT_SMART_FEED_IN_BONUS_PCT

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.bonus_pct = max(0.0, min(100.0, float(self.bonus_pct)))


@dataclass(slots=True)
class PriceSlot:
    """Single dynamic electricity price interval."""

    start: datetime
    end: datetime
    buy_price: float  # All-in €/kWh (incl. fees, EB, BTW)
    sell_price: float  # Effective feed-in €/kWh (incl. fees/BTW/saldering rules)
    spot_price: float | None = None  # Bare market/spot €/kWh (None in separate_buy_sell mode)

    @property
    def duration_hours(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds() / 3600.0)


@dataclass(slots=True)
class OptimizationInput:
    """Inputs for a deterministic LP optimization run."""

    battery: BatteryConfig
    initial_soc_pct: float
    slots: list[PriceSlot]
    load_forecast_w: list[float]  # Gross household load forecast per slot (W)
    solar_forecast_w: list[float]  # PV generation forecast per slot (W)
    terminal_price_eur_kwh: float | None = None


@dataclass(slots=True)
class ScheduleSlot:
    """Optimized battery & grid dispatch for a single interval."""

    start: datetime
    end: datetime
    buy_price: float
    sell_price: float
    load_forecast_w: float
    solar_forecast_w: float
    charge_w: float
    discharge_w: float
    battery_to_home_w: float
    battery_to_grid_w: float
    grid_import_w: float
    grid_export_w: float
    soc_start_pct: float
    soc_end_pct: float
    action: str  # charge | self_consumption | discharge_export | idle
    slot_cost_eur: float
    baseline_cost_eur: float

    @property
    def target_power_w(self) -> float:
        """Signed battery AC power: positive = charge, negative = discharge."""
        return self.charge_w - self.discharge_w

    def to_chart_dict(self) -> dict[str, Any]:
        """Compact, chart-ready representation for ApexCharts/Plotly in HA Lovelace."""
        pv_surplus_w = max(0.0, self.solar_forecast_w - self.load_forecast_w)
        solar_charge_w = min(self.charge_w, pv_surplus_w) if self.charge_w > 0 else 0.0
        grid_charge_w = max(0.0, self.charge_w - solar_charge_w) if self.charge_w > 0 else 0.0
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "action": self.action,
            "charge_w": round(self.charge_w),
            "solar_charge_w": round(solar_charge_w),
            "grid_charge_w": round(grid_charge_w),
            "self_consumption_w": round(-self.battery_to_home_w) if self.battery_to_home_w > 0 else 0,
            "export_w": round(-self.battery_to_grid_w) if self.battery_to_grid_w > 0 else 0,
            "grid_import_w": round(self.grid_import_w),
            "target_w": round(self.target_power_w),
            "soc_start_pct": round(self.soc_start_pct, 1),
            "soc_pct": round(self.soc_end_pct, 1),
            "buy_price": round(self.buy_price, 5),
            "sell_price": round(self.sell_price, 5),
            "load_w": round(self.load_forecast_w),
            "solar_w": round(self.solar_forecast_w),
        }


@dataclass(slots=True)
class OptimizationResult:
    """Output of the deterministic LP optimizer."""

    slots: list[ScheduleSlot]
    total_cost_eur: float
    baseline_cost_eur: float
    expected_savings_eur: float
    solve_time_ms: float
    terminal_soc_pct: float
    terminal_price_eur_kwh: float

    @property
    def current_slot(self) -> ScheduleSlot | None:
        return self.slots[0] if self.slots else None

    @property
    def current_action(self) -> str:
        return self.slots[0].action if self.slots else ACTION_IDLE

    @property
    def current_target_power_w(self) -> float:
        return self.slots[0].target_power_w if self.slots else 0.0

    def to_schedule_attributes(self) -> list[dict[str, Any]]:
        return [slot.to_chart_dict() for slot in self.slots]


@dataclass(slots=True)
class LoadBreakdown:
    """Live telemetry breakdown for reconstructing gross household load."""

    p1_net_w: float
    pv_w: float
    battery_charge_w: float
    battery_discharge_w: float
    battery_net_w: float  # positive = charging, negative = discharging
    reconstructed_load_w: float
    pv_included_in_balance: bool

    def to_attributes(self) -> dict[str, Any]:
        return {
            "p1_net_w": round(self.p1_net_w, 1),
            "pv_w": round(self.pv_w, 1),
            "battery_charge_w": round(self.battery_charge_w, 1),
            "battery_discharge_w": round(self.battery_discharge_w, 1),
            "battery_net_w": round(self.battery_net_w, 1),
            "reconstructed_load_w": round(self.reconstructed_load_w, 1),
            "pv_included_in_balance": self.pv_included_in_balance,
        }


@dataclass(slots=True)
class LoadModifier:
    """User-defined or built-in load modifier (e.g. No Cooking Tonight, Vacation Mode)."""

    name: str
    active: bool
    start_hour: int
    end_hour: int
    delta_w: float = 0.0  # Additive wattage shift (negative = reduction, positive = extra load)
    scale_factor: float = 1.0  # Multiplicative scale (e.g. 0.40 for Away Today)
    min_load_w: float = 0.0  # Minimum baseload floor (W) when reducing load
    override_w: float | None = None  # If set, replaces forecast with flat wattage (e.g. Vacation)
    all_days: bool = False  # True for multi-day Vacation Mode; False for today-only toggles
    active_until: date | None = None  # Inclusive local end date (e.g. tomorrow when toggled >= 18:00)
    pause_habit_learning: bool = True


@dataclass(slots=True)
class ControlCommand:
    """Intended or executed hardware command produced by SolixController."""

    timestamp: datetime
    action: str
    target_mode: str | None
    total_target_w: float
    per_unit_target_w: list[float] = field(default_factory=list)
    shadow_mode: bool = True
    applied: bool = False
    reason: str = ""

    def summary(self) -> str:
        prefix = "[SHADOW] " if self.shadow_mode else ""
        mode_str = self.target_mode or self.action
        if self.action == ACTION_DISCHARGE_EXPORT:
            return f"{prefix}export {round(abs(self.total_target_w))}W ({mode_str})"
        if self.action == ACTION_CHARGE:
            return f"{prefix}charge {round(abs(self.total_target_w))}W ({mode_str})"
        if self.action == ACTION_SELF_CONSUMPTION:
            return f"{prefix}self_consumption ({mode_str})"
        return f"{prefix}idle 0W ({mode_str})"
