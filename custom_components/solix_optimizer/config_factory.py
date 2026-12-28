"""Pure-Python factories mapping flat SolixFlow config dicts to domain dataclasses."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from .const import (
    CONF_ALLOW_GRID_EXPORT,
    CONF_APPLY_VAT_TO_SELL,
    CONF_AWAY_SCALE_FACTOR,
    CONF_BATTERY_CHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_FLOW_SELECT_ENTITIES,
    CONF_BATTERY_MODE_SELECT_ENTITIES,
    CONF_BATTERY_RESERVE_SOC_ENTITIES,
    CONF_BUY_FEE_EX_VAT,
    CONF_CAPACITY_KWH,
    CONF_COLD_CAPACITY_FACTOR_0C,
    CONF_COLD_CHARGE_FACTOR_0C,
    CONF_COLD_CHARGE_FACTOR_5C,
    CONF_COLD_DERATING_START_C,
    CONF_COLD_DISCHARGE_FACTOR_0C,
    CONF_CONNECTION_GROUPS,
    CONF_DEGRADATION_COST,
    CONF_ENERGY_TAX_EX_VAT,
    CONF_FLOW_CHARGE,
    CONF_FLOW_DISCHARGE,
    CONF_FLOW_IDLE,
    CONF_HOME_ALL_DAY_SCALE_FACTOR,
    CONF_MAX_CHARGE_POWER_W,
    CONF_MAX_DISCHARGE_POWER_W,
    CONF_MAX_POWER_PER_UNIT_W,
    CONF_MAX_SOC_PCT,
    CONF_MIN_PROFIT_MARGIN,
    CONF_MIN_SOC_PCT,
    CONF_MIN_SWITCH_GAIN_EUR,
    CONF_MODE_CHARGE,
    CONF_MODE_DISCHARGE_EXPORT,
    CONF_MODE_IDLE,
    CONF_MODE_SELF_CONSUMPTION,
    CONF_NO_COOKING_END_HOUR,
    CONF_NO_COOKING_REDUCTION_W,
    CONF_NO_COOKING_START_HOUR,
    CONF_PRICING_MODE,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_SALDERING_ENABLED,
    CONF_SELL_FEE_EX_VAT,
    CONF_SELL_SENSOR_EXTRA_FEE,
    CONF_SELL_SENSOR_IS_EX_VAT,
    CONF_SHADOW_MODE,
    CONF_SMART_FEED_IN_BONUS_PCT,
    CONF_SMART_FEED_IN_ENABLED,
    CONF_VACATION_BASELOAD_W,
    CONF_VAT_RATE,
    DEFAULT_APPLY_VAT_TO_SELL,
    DEFAULT_AWAY_SCALE_FACTOR,
    DEFAULT_BUY_FEE_EX_VAT,
    DEFAULT_CAPACITY_KWH,
    DEFAULT_COLD_CAPACITY_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_5C,
    DEFAULT_COLD_DERATING_START_C,
    DEFAULT_COLD_DISCHARGE_FACTOR_0C,
    DEFAULT_CONNECTION_GROUPS,
    DEFAULT_DEGRADATION_COST_EUR_KWH,
    DEFAULT_ENERGY_TAX_EX_VAT,
    DEFAULT_HOME_ALL_DAY_END_HOUR,
    DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
    DEFAULT_HOME_ALL_DAY_START_HOUR,
    DEFAULT_MAX_CHARGE_POWER_W,
    DEFAULT_MAX_DISCHARGE_POWER_W,
    DEFAULT_MAX_POWER_PER_UNIT_W,
    DEFAULT_MAX_SOC_PCT,
    DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
    DEFAULT_MIN_SOC_PCT,
    DEFAULT_MIN_SWITCH_GAIN_EUR,
    DEFAULT_NO_COOKING_END_HOUR,
    DEFAULT_NO_COOKING_REDUCTION_W,
    DEFAULT_NO_COOKING_START_HOUR,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SALDERING_ENABLED,
    DEFAULT_SELL_FEE_EX_VAT,
    DEFAULT_SMART_FEED_IN_BONUS_PCT,
    DEFAULT_SMART_FEED_IN_ENABLED,
    DEFAULT_VACATION_BASELOAD_W,
    DEFAULT_VAT_RATE,
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
)
from .controller import ControllerConfig
from .models import BatteryConfig, ColdDeratingConfig, LoadModifier, SmartFeedInConfig
from .price_adapter import TariffConfig


def build_battery_config(cfg: Mapping[str, Any]) -> BatteryConfig:
    """Build BatteryConfig dataclass from merged config entry data/options."""
    return BatteryConfig(
        capacity_kwh=float(cfg.get(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH)),
        connection_groups=int(cfg.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS)),
        max_power_per_unit_w=float(
            cfg.get(CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W)
        ),
        max_charge_power_w=float(
            cfg.get(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W)
        ),
        max_discharge_power_w=float(
            cfg.get(CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W)
        ),
        round_trip_efficiency=float(
            cfg.get(CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY)
        ),
        min_soc_pct=float(cfg.get(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT)),
        max_soc_pct=float(cfg.get(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT)),
        degradation_cost_eur_kwh=float(
            cfg.get(CONF_DEGRADATION_COST, DEFAULT_DEGRADATION_COST_EUR_KWH)
        ),
        min_profit_margin_eur_kwh=float(
            cfg.get(CONF_MIN_PROFIT_MARGIN, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH)
        ),
        min_switch_gain_eur=float(
            cfg.get(CONF_MIN_SWITCH_GAIN_EUR, DEFAULT_MIN_SWITCH_GAIN_EUR)
        ),
        allow_grid_export=bool(cfg.get(CONF_ALLOW_GRID_EXPORT, True)),
    )


def build_cold_derating_config(cfg: Mapping[str, Any]) -> ColdDeratingConfig:
    """Build ColdDeratingConfig dataclass from merged config entry data/options."""
    return ColdDeratingConfig(
        start_temp_c=float(
            cfg.get(CONF_COLD_DERATING_START_C, DEFAULT_COLD_DERATING_START_C)
        ),
        charge_factor_5c=float(
            cfg.get(CONF_COLD_CHARGE_FACTOR_5C, DEFAULT_COLD_CHARGE_FACTOR_5C)
        ),
        charge_factor_0c=float(
            cfg.get(CONF_COLD_CHARGE_FACTOR_0C, DEFAULT_COLD_CHARGE_FACTOR_0C)
        ),
        discharge_factor_0c=float(
            cfg.get(CONF_COLD_DISCHARGE_FACTOR_0C, DEFAULT_COLD_DISCHARGE_FACTOR_0C)
        ),
        capacity_factor_0c=float(
            cfg.get(CONF_COLD_CAPACITY_FACTOR_0C, DEFAULT_COLD_CAPACITY_FACTOR_0C)
        ),
    )


def build_controller_config(cfg: Mapping[str, Any]) -> ControllerConfig:
    """Build ControllerConfig dataclass from merged config entry data/options."""
    return ControllerConfig(
        mode_select_entities=list(cfg.get(CONF_BATTERY_MODE_SELECT_ENTITIES, [])),
        flow_select_entities=list(cfg.get(CONF_BATTERY_FLOW_SELECT_ENTITIES, [])),
        discharge_number_entities=list(
            cfg.get(CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES, [])
        ),
        charge_number_entities=list(cfg.get(CONF_BATTERY_CHARGE_NUMBER_ENTITIES, [])),
        reserve_soc_entities=list(cfg.get(CONF_BATTERY_RESERVE_SOC_ENTITIES, [])),
        mode_self_consumption=str(cfg.get(CONF_MODE_SELF_CONSUMPTION, "")),
        mode_idle=str(cfg.get(CONF_MODE_IDLE, "")),
        mode_charge=str(cfg.get(CONF_MODE_CHARGE, "")),
        mode_discharge_export=str(cfg.get(CONF_MODE_DISCHARGE_EXPORT, "")),
        flow_charge=str(cfg.get(CONF_FLOW_CHARGE, "")),
        flow_discharge=str(cfg.get(CONF_FLOW_DISCHARGE, "")),
        flow_idle=str(cfg.get(CONF_FLOW_IDLE, "")),
        shadow_mode=bool(cfg.get(CONF_SHADOW_MODE, True)),
    )


def build_tariff_config(cfg: Mapping[str, Any]) -> TariffConfig:
    """Build TariffConfig dataclass from merged config entry data/options."""
    return TariffConfig(
        pricing_mode=str(cfg.get(CONF_PRICING_MODE, PRICING_MODE_BUY_ALL_IN_DERIVED_SELL)),
        vat_rate=float(cfg.get(CONF_VAT_RATE, DEFAULT_VAT_RATE)),
        energy_tax_ex_vat=float(
            cfg.get(CONF_ENERGY_TAX_EX_VAT, DEFAULT_ENERGY_TAX_EX_VAT)
        ),
        buy_fee_ex_vat=float(cfg.get(CONF_BUY_FEE_EX_VAT, DEFAULT_BUY_FEE_EX_VAT)),
        sell_fee_ex_vat=float(cfg.get(CONF_SELL_FEE_EX_VAT, DEFAULT_SELL_FEE_EX_VAT)),
        apply_vat_to_sell=bool(
            cfg.get(CONF_APPLY_VAT_TO_SELL, DEFAULT_APPLY_VAT_TO_SELL)
        ),
        saldering_enabled=bool(
            cfg.get(CONF_SALDERING_ENABLED, DEFAULT_SALDERING_ENABLED)
        ),
        sell_sensor_is_ex_vat=bool(cfg.get(CONF_SELL_SENSOR_IS_EX_VAT, False)),
        sell_sensor_extra_fee=float(cfg.get(CONF_SELL_SENSOR_EXTRA_FEE, 0.0)),
    )


def build_smart_feed_in_config(cfg: Mapping[str, Any]) -> SmartFeedInConfig:
    """Build SmartFeedInConfig dataclass from merged config entry data/options."""
    return SmartFeedInConfig(
        enabled=bool(cfg.get(CONF_SMART_FEED_IN_ENABLED, DEFAULT_SMART_FEED_IN_ENABLED)),
        bonus_pct=float(
            cfg.get(CONF_SMART_FEED_IN_BONUS_PCT, DEFAULT_SMART_FEED_IN_BONUS_PCT)
        ),
    )


def build_active_modifiers(
    cfg: Mapping[str, Any],
    *,
    vacation_mode: bool,
    no_cooking_tonight: bool,
    away_today: bool,
    home_all_day: bool,
    home_all_day_until: date | None,
) -> list[LoadModifier]:
    """Return currently active built-in event modifiers (Vacation overrides daily toggles)."""
    baseload_w = float(cfg.get(CONF_VACATION_BASELOAD_W, DEFAULT_VACATION_BASELOAD_W))
    if vacation_mode:
        return [
            LoadModifier(
                name="vacation_mode",
                active=True,
                start_hour=0,
                end_hour=0,  # Full 24h
                override_w=baseload_w,
                all_days=True,  # Applies to Today AND Tomorrow across entire horizon
                pause_habit_learning=True,
            )
        ]

    mods: list[LoadModifier] = []
    if no_cooking_tonight:
        mods.append(
            LoadModifier(
                name="no_cooking_tonight",
                active=True,
                start_hour=int(
                    cfg.get(CONF_NO_COOKING_START_HOUR, DEFAULT_NO_COOKING_START_HOUR)
                ),
                end_hour=int(cfg.get(CONF_NO_COOKING_END_HOUR, DEFAULT_NO_COOKING_END_HOUR)),
                delta_w=-abs(
                    float(
                        cfg.get(CONF_NO_COOKING_REDUCTION_W, DEFAULT_NO_COOKING_REDUCTION_W)
                    )
                ),
                scale_factor=1.0,
                min_load_w=max(200.0, baseload_w),
                pause_habit_learning=True,
            )
        )
    if away_today:
        mods.append(
            LoadModifier(
                name="away_today",
                active=True,
                start_hour=0,
                end_hour=0,  # Full 24h day
                delta_w=0.0,
                scale_factor=float(
                    cfg.get(CONF_AWAY_SCALE_FACTOR, DEFAULT_AWAY_SCALE_FACTOR)
                ),
                min_load_w=baseload_w,
                pause_habit_learning=True,
            )
        )
    if home_all_day:
        mods.append(
            LoadModifier(
                name="home_all_day",
                active=True,
                start_hour=DEFAULT_HOME_ALL_DAY_START_HOUR,
                end_hour=DEFAULT_HOME_ALL_DAY_END_HOUR,
                delta_w=0.0,
                scale_factor=float(
                    cfg.get(CONF_HOME_ALL_DAY_SCALE_FACTOR, DEFAULT_HOME_ALL_DAY_SCALE_FACTOR)
                ),
                min_load_w=0.0,
                active_until=home_all_day_until,
                pause_habit_learning=True,
            )
        )
    return mods
