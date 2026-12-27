"""Multi-step UI Config Flow and Options Flow for SolixFlow.

Uses Home Assistant's native collapsible `data_entry_flow.section(..., {"collapsed": True})`
so initial setup shows only the essential 2–6 fields per step while keeping all advanced
tariff, sensor, cold-derating, and live-control options neatly tucked away.
"""

from __future__ import annotations

import json
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers import selector

from .const import (
    CONF_ALLOW_GRID_EXPORT,
    CONF_APPLY_VAT_TO_SELL,
    CONF_AWAY_SCALE_FACTOR,
    CONF_BATTERY_CHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_MODE_SELECT_ENTITIES,
    CONF_BATTERY_POWER_ENTITIES,
    CONF_BATTERY_RESERVE_SOC_ENTITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_BATTERY_TEMPERATURE_ENTITY,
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
    CONF_HABIT_WINDOW_WEEKS,
    CONF_HOME_ALL_DAY_SCALE_FACTOR,
    CONF_INVERT_BATTERY_POWER_SIGN,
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
    CONF_P1_EXPORT_POWER_ENTITY,
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICE_SELL_ENTITY,
    CONF_PRICING_MODE,
    CONF_PV_AZIMUTH_DEG,
    CONF_PV_COUPLING_MODE,
    CONF_PV_PEAK_KWP,
    CONF_PV_POWER_ENTITY,
    CONF_PV_TILT_DEG,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_SALDERING_ENABLED,
    CONF_SELL_FEE_EX_VAT,
    CONF_SELL_SENSOR_EXTRA_FEE,
    CONF_SELL_SENSOR_IS_EX_VAT,
    CONF_SHADOW_MODE,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_VACATION_BASELOAD_W,
    CONF_VACATION_MIN_DISCHARGE_W,
    CONF_VAT_RATE,
    CONF_WEATHER_FALLBACK_ENTITY,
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
    DEFAULT_HABIT_WINDOW_WEEKS,
    DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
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
    DEFAULT_PV_AZIMUTH_DEG,
    DEFAULT_PV_TILT_DEG,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SALDERING_ENABLED,
    DEFAULT_SELL_FEE_EX_VAT,
    DEFAULT_VACATION_BASELOAD_W,
    DEFAULT_VACATION_MIN_DISCHARGE_W,
    DEFAULT_VAT_RATE,
    DOMAIN,
    MAX_CONNECTION_GROUPS,
    MAX_HABIT_WINDOW_WEEKS,
    MIN_CONNECTION_GROUPS,
    MIN_HABIT_WINDOW_WEEKS,
    PRICING_MODE_SPOT_FORMULA,
    PRICING_MODES,
    PV_COUPLING_AC,
    PV_COUPLING_MODES,
)

SECTION_TARIFF = "tariff_options"
SECTION_ADVANCED_SENSORS = "advanced_sensors"
SECTION_WEATHER_FALLBACK = "weather_fallback"
SECTION_ADVANCED_BATTERY = "advanced_battery"
SECTION_LIVE_CONTROL = "live_control"
_SECTION_KEYS = frozenset(
    {
        SECTION_TARIFF,
        SECTION_ADVANCED_SENSORS,
        SECTION_WEATHER_FALLBACK,
        SECTION_ADVANCED_BATTERY,
        SECTION_LIVE_CONTROL,
    }
)


def _flatten_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Flatten collapsible section dicts back into flat config entry keys."""
    flat: dict[str, Any] = {}
    for key, val in user_input.items():
        if key in _SECTION_KEYS and isinstance(val, dict):
            flat.update(val)
        else:
            flat[key] = val
    return flat


def _sensor_selector(multiple: bool = False) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", multiple=multiple)
    )


def _discover_select_options(hass: HomeAssistant, entity_ids: list[str]) -> list[str]:
    """Dynamically read available mode option strings from the user's battery select.* entity."""
    options: list[str] = []
    for ent_id in entity_ids:
        st = hass.states.get(ent_id)
        if st and isinstance(st.attributes.get("options"), list):
            for opt in st.attributes["options"]:
                opt_s = str(opt)
                if opt_s not in options:
                    options.append(opt_s)
    return options


def _step1_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                CONF_P1_NET_POWER_ENTITY,
                description={"suggested_value": defaults.get(CONF_P1_NET_POWER_ENTITY)},
            ): _sensor_selector(False),
            vol.Required(
                CONF_BATTERY_SOC_ENTITIES,
                default=defaults.get(CONF_BATTERY_SOC_ENTITIES, []),
            ): _sensor_selector(True),
            vol.Optional(
                CONF_BATTERY_POWER_ENTITIES,
                default=defaults.get(CONF_BATTERY_POWER_ENTITIES, []),
            ): _sensor_selector(True),
            vol.Required(
                CONF_PRICE_BUY_ENTITY,
                description={"suggested_value": defaults.get(CONF_PRICE_BUY_ENTITY)},
            ): _sensor_selector(False),
            vol.Required(SECTION_TARIFF): section(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_PRICING_MODE,
                            default=defaults.get(CONF_PRICING_MODE, PRICING_MODE_SPOT_FORMULA),
                        ): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=list(PRICING_MODES),
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        ),
                        vol.Optional(
                            CONF_VAT_RATE,
                            default=defaults.get(CONF_VAT_RATE, DEFAULT_VAT_RATE),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.35,
                                step=0.01,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_ENERGY_TAX_EX_VAT,
                            default=defaults.get(
                                CONF_ENERGY_TAX_EX_VAT, DEFAULT_ENERGY_TAX_EX_VAT
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.5,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_BUY_FEE_EX_VAT,
                            default=defaults.get(CONF_BUY_FEE_EX_VAT, DEFAULT_BUY_FEE_EX_VAT),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.2,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_SELL_FEE_EX_VAT,
                            default=defaults.get(CONF_SELL_FEE_EX_VAT, DEFAULT_SELL_FEE_EX_VAT),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.2,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_APPLY_VAT_TO_SELL,
                            default=defaults.get(
                                CONF_APPLY_VAT_TO_SELL, DEFAULT_APPLY_VAT_TO_SELL
                            ),
                        ): selector.BooleanSelector(),
                        vol.Optional(
                            CONF_SALDERING_ENABLED,
                            default=defaults.get(
                                CONF_SALDERING_ENABLED, DEFAULT_SALDERING_ENABLED
                            ),
                        ): selector.BooleanSelector(),
                    }
                ),
                {"collapsed": True},
            ),
            vol.Required(SECTION_ADVANCED_SENSORS): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_P1_IMPORT_POWER_ENTITY,
                            description={
                                "suggested_value": defaults.get(CONF_P1_IMPORT_POWER_ENTITY)
                            },
                        ): _sensor_selector(False),
                        vol.Optional(
                            CONF_P1_EXPORT_POWER_ENTITY,
                            description={
                                "suggested_value": defaults.get(CONF_P1_EXPORT_POWER_ENTITY)
                            },
                        ): _sensor_selector(False),
                        vol.Optional(
                            CONF_BATTERY_CHARGE_POWER_ENTITIES,
                            default=defaults.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []),
                        ): _sensor_selector(True),
                        vol.Optional(
                            CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
                            default=defaults.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, []),
                        ): _sensor_selector(True),
                        vol.Optional(
                            CONF_BATTERY_TEMPERATURE_ENTITY,
                            description={
                                "suggested_value": defaults.get(CONF_BATTERY_TEMPERATURE_ENTITY)
                            },
                        ): _sensor_selector(False),
                        vol.Optional(
                            CONF_INVERT_BATTERY_POWER_SIGN,
                            default=defaults.get(CONF_INVERT_BATTERY_POWER_SIGN, False),
                        ): selector.BooleanSelector(),
                        vol.Optional(
                            CONF_PRICE_SELL_ENTITY,
                            description={
                                "suggested_value": defaults.get(CONF_PRICE_SELL_ENTITY)
                            },
                        ): _sensor_selector(False),
                        vol.Optional(
                            CONF_SELL_SENSOR_IS_EX_VAT,
                            default=defaults.get(CONF_SELL_SENSOR_IS_EX_VAT, False),
                        ): selector.BooleanSelector(),
                        vol.Optional(
                            CONF_SELL_SENSOR_EXTRA_FEE,
                            default=defaults.get(CONF_SELL_SENSOR_EXTRA_FEE, 0.0),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.2,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _step2_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                CONF_PV_POWER_ENTITY,
                description={"suggested_value": defaults.get(CONF_PV_POWER_ENTITY)},
            ): _sensor_selector(False),
            vol.Optional(
                CONF_SOLAR_FORECAST_ENTITY,
                description={"suggested_value": defaults.get(CONF_SOLAR_FORECAST_ENTITY)},
            ): _sensor_selector(False),
            vol.Required(SECTION_WEATHER_FALLBACK): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_WEATHER_FALLBACK_ENTITY,
                            description={
                                "suggested_value": defaults.get(CONF_WEATHER_FALLBACK_ENTITY)
                            },
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="weather", multiple=False)
                        ),
                        vol.Optional(
                            CONF_PV_PEAK_KWP,
                            default=defaults.get(CONF_PV_PEAK_KWP, 0.0),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=30.0,
                                step=0.1,
                                unit_of_measurement="kWp",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_PV_TILT_DEG,
                            default=defaults.get(CONF_PV_TILT_DEG, DEFAULT_PV_TILT_DEG),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=90.0,
                                step=1.0,
                                unit_of_measurement="°",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_PV_AZIMUTH_DEG,
                            default=defaults.get(CONF_PV_AZIMUTH_DEG, DEFAULT_PV_AZIMUTH_DEG),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=360.0,
                                step=5.0,
                                unit_of_measurement="°",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Required(
                            CONF_PV_COUPLING_MODE,
                            default=defaults.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC),
                        ): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=list(PV_COUPLING_MODES),
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        ),
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _step3_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_CAPACITY_KWH,
                default=defaults.get(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1.0,
                    max=100.0,
                    step=0.5,
                    unit_of_measurement="kWh",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_CONNECTION_GROUPS,
                default=defaults.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_CONNECTION_GROUPS,
                    max=MAX_CONNECTION_GROUPS,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_CHARGE_POWER_W,
                default=defaults.get(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=25000,
                    step=100,
                    unit_of_measurement="W",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_DISCHARGE_POWER_W,
                default=defaults.get(
                    CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=25000,
                    step=100,
                    unit_of_measurement="W",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MIN_SOC_PCT,
                default=defaults.get(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=80,
                    step=1,
                    unit_of_measurement="%",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_ALLOW_GRID_EXPORT,
                default=defaults.get(CONF_ALLOW_GRID_EXPORT, True),
            ): selector.BooleanSelector(),
            vol.Required(SECTION_ADVANCED_BATTERY): section(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_MAX_POWER_PER_UNIT_W,
                            default=defaults.get(
                                CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=500,
                                max=5000,
                                step=100,
                                unit_of_measurement="W",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Required(
                            CONF_ROUND_TRIP_EFFICIENCY,
                            default=defaults.get(
                                CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.60,
                                max=0.98,
                                step=0.01,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Required(
                            CONF_MAX_SOC_PCT,
                            default=defaults.get(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=50,
                                max=100,
                                step=1,
                                unit_of_measurement="%",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Required(
                            CONF_DEGRADATION_COST,
                            default=defaults.get(
                                CONF_DEGRADATION_COST, DEFAULT_DEGRADATION_COST_EUR_KWH
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.30,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_MIN_PROFIT_MARGIN,
                            default=defaults.get(
                                CONF_MIN_PROFIT_MARGIN, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.20,
                                step="any",
                                unit_of_measurement="€/kWh",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_MIN_SWITCH_GAIN_EUR,
                            default=defaults.get(
                                CONF_MIN_SWITCH_GAIN_EUR, DEFAULT_MIN_SWITCH_GAIN_EUR
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=0.20,
                                step="any",
                                unit_of_measurement="€",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Required(
                            CONF_HABIT_WINDOW_WEEKS,
                            default=defaults.get(
                                CONF_HABIT_WINDOW_WEEKS, DEFAULT_HABIT_WINDOW_WEEKS
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=MIN_HABIT_WINDOW_WEEKS,
                                max=MAX_HABIT_WINDOW_WEEKS,
                                step=1,
                                unit_of_measurement="weeks",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_NO_COOKING_START_HOUR,
                            default=defaults.get(
                                CONF_NO_COOKING_START_HOUR, DEFAULT_NO_COOKING_START_HOUR
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0, max=23, step=1, mode=selector.NumberSelectorMode.BOX
                            )
                        ),
                        vol.Optional(
                            CONF_NO_COOKING_END_HOUR,
                            default=defaults.get(
                                CONF_NO_COOKING_END_HOUR, DEFAULT_NO_COOKING_END_HOUR
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0, max=23, step=1, mode=selector.NumberSelectorMode.BOX
                            )
                        ),
                        vol.Optional(
                            CONF_NO_COOKING_REDUCTION_W,
                            default=defaults.get(
                                CONF_NO_COOKING_REDUCTION_W, DEFAULT_NO_COOKING_REDUCTION_W
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0,
                                max=5000,
                                step=50,
                                unit_of_measurement="W",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_AWAY_SCALE_FACTOR,
                            default=defaults.get(
                                CONF_AWAY_SCALE_FACTOR, DEFAULT_AWAY_SCALE_FACTOR
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.1,
                                max=1.0,
                                step=0.05,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_HOME_ALL_DAY_SCALE_FACTOR,
                            default=defaults.get(
                                CONF_HOME_ALL_DAY_SCALE_FACTOR,
                                DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=1.0,
                                max=3.0,
                                step=0.05,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_VACATION_BASELOAD_W,
                            default=defaults.get(
                                CONF_VACATION_BASELOAD_W, DEFAULT_VACATION_BASELOAD_W
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0,
                                max=1000,
                                step=25,
                                unit_of_measurement="W",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_VACATION_MIN_DISCHARGE_W,
                            default=defaults.get(
                                CONF_VACATION_MIN_DISCHARGE_W,
                                DEFAULT_VACATION_MIN_DISCHARGE_W,
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0,
                                max=1500,
                                step=50,
                                unit_of_measurement="W",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_COLD_DERATING_START_C,
                            default=defaults.get(
                                CONF_COLD_DERATING_START_C, DEFAULT_COLD_DERATING_START_C
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=6,
                                max=25,
                                step=1,
                                unit_of_measurement="°C",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_COLD_CHARGE_FACTOR_5C,
                            default=defaults.get(
                                CONF_COLD_CHARGE_FACTOR_5C, DEFAULT_COLD_CHARGE_FACTOR_5C
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.10,
                                max=1.0,
                                step=0.05,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_COLD_CHARGE_FACTOR_0C,
                            default=defaults.get(
                                CONF_COLD_CHARGE_FACTOR_0C, DEFAULT_COLD_CHARGE_FACTOR_0C
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.0,
                                max=1.0,
                                step=0.05,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_COLD_DISCHARGE_FACTOR_0C,
                            default=defaults.get(
                                CONF_COLD_DISCHARGE_FACTOR_0C,
                                DEFAULT_COLD_DISCHARGE_FACTOR_0C,
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.20,
                                max=1.0,
                                step=0.05,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Optional(
                            CONF_COLD_CAPACITY_FACTOR_0C,
                            default=defaults.get(
                                CONF_COLD_CAPACITY_FACTOR_0C,
                                DEFAULT_COLD_CAPACITY_FACTOR_0C,
                            ),
                        ): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0.50,
                                max=1.0,
                                step=0.02,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _step4_schema(hass: HomeAssistant, defaults: dict[str, Any]) -> vol.Schema:
    selected_selects = list(defaults.get(CONF_BATTERY_MODE_SELECT_ENTITIES, []))
    discovered = _discover_select_options(hass, selected_selects)

    def _mode_field() -> Any:
        if discovered:
            return selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=discovered,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        return selector.TextSelector()

    return vol.Schema(
        {
            vol.Optional(
                CONF_SHADOW_MODE,
                default=defaults.get(CONF_SHADOW_MODE, True),
            ): selector.BooleanSelector(),
            vol.Required(SECTION_LIVE_CONTROL): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_BATTERY_MODE_SELECT_ENTITIES,
                            default=selected_selects,
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="select", multiple=True)
                        ),
                        vol.Optional(
                            CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES,
                            default=defaults.get(CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES, []),
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="number", multiple=True)
                        ),
                        vol.Optional(
                            CONF_BATTERY_CHARGE_NUMBER_ENTITIES,
                            default=defaults.get(CONF_BATTERY_CHARGE_NUMBER_ENTITIES, []),
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="number", multiple=True)
                        ),
                        vol.Optional(
                            CONF_BATTERY_RESERVE_SOC_ENTITIES,
                            default=defaults.get(CONF_BATTERY_RESERVE_SOC_ENTITIES, []),
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="number", multiple=True)
                        ),
                        vol.Optional(
                            CONF_MODE_SELF_CONSUMPTION,
                            default=defaults.get(CONF_MODE_SELF_CONSUMPTION, ""),
                        ): _mode_field(),
                        vol.Optional(
                            CONF_MODE_IDLE,
                            default=defaults.get(CONF_MODE_IDLE, ""),
                        ): _mode_field(),
                        vol.Optional(
                            CONF_MODE_CHARGE,
                            default=defaults.get(CONF_MODE_CHARGE, ""),
                        ): _mode_field(),
                        vol.Optional(
                            CONF_MODE_DISCHARGE_EXPORT,
                            default=defaults.get(CONF_MODE_DISCHARGE_EXPORT, ""),
                        ): _mode_field(),
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _validate_step3(flat_input: dict[str, Any]) -> dict[str, str]:
    """Validate battery power guardrails (connection_groups * max_power_per_unit_w)."""
    errors: dict[str, str] = {}
    groups = int(flat_input.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS))
    per_unit = float(flat_input.get(CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W))
    hard_limit = groups * per_unit

    if float(flat_input.get(CONF_MAX_CHARGE_POWER_W, 0)) > hard_limit:
        errors[CONF_MAX_CHARGE_POWER_W] = "exceeds_group_guardrail"
    if float(flat_input.get(CONF_MAX_DISCHARGE_POWER_W, 0)) > hard_limit:
        errors[CONF_MAX_DISCHARGE_POWER_W] = "exceeds_group_guardrail"
    if float(flat_input.get(CONF_MIN_SOC_PCT, 10)) >= float(flat_input.get(CONF_MAX_SOC_PCT, 100)):
        errors[CONF_MIN_SOC_PCT] = "invalid_soc_range"
    return errors


class SolixOptimizerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle initial setup of SolixFlow."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            if not (
                flat.get(CONF_P1_NET_POWER_ENTITY) or flat.get(CONF_P1_IMPORT_POWER_ENTITY)
            ):
                errors["base"] = "p1_sensor_required"
            else:
                self._data.update(flat)
                return await self.async_step_solar()

        return self.async_show_form(
            step_id="user",
            data_schema=_step1_schema(self._data),
            errors=errors,
        )

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            return await self.async_step_battery()

        return self.async_show_form(
            step_id="solar",
            data_schema=_step2_schema(self._data),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            errors = _validate_step3(flat)
            if not errors:
                self._data.update(flat)
                return await self.async_step_control()

        return self.async_show_form(
            step_id="battery",
            data_schema=_step3_schema(self._data),
            errors=errors,
        )

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            return self.async_create_entry(
                title="SolixFlow",
                data=self._data,
            )

        return self.async_show_form(
            step_id="control",
            data_schema=_step4_schema(self.hass, self._data),
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SolixOptimizerOptionsFlow:
        return SolixOptimizerOptionsFlow(config_entry)


class SolixOptimizerOptionsFlow(config_entries.OptionsFlow):
    """Multi-step Options Flow with settings wizard and one-step UI Backup Restore."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._data: dict[str, Any] = {**config_entry.data, **config_entry.options}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "restore_backup"],
        )

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            if not (
                flat.get(CONF_P1_NET_POWER_ENTITY) or flat.get(CONF_P1_IMPORT_POWER_ENTITY)
            ):
                errors["base"] = "p1_sensor_required"
            else:
                self._data.update(flat)
                return await self.async_step_solar()

        return self.async_show_form(
            step_id="settings",
            data_schema=_step1_schema(self._data),
            errors=errors,
        )

    async def async_step_restore_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Restore learned 7-day habits and euro savings by uploading a JSON file in the UI."""
        errors: dict[str, str] = {}
        if user_input is not None:
            file_id = str(user_input.get("backup_file", "")).strip()
            if not file_id:
                errors["backup_file"] = "invalid_backup_json"
            else:
                def _load_uploaded_json(hass: HomeAssistant, upload_id: str) -> dict[str, Any]:
                    from homeassistant.components.file_upload import process_uploaded_file

                    with process_uploaded_file(hass, upload_id) as path:
                        return json.loads(path.read_text(encoding="utf-8"))

                try:
                    payload = await self.hass.async_add_executor_job(
                        _load_uploaded_json, self.hass, file_id
                    )
                    coord = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
                    if coord is None:
                        errors["base"] = "integration_not_loaded"
                    else:
                        await coord.async_restore_backup(payload=payload)
                        return self.async_create_entry(title="", data=dict(self._entry.options))
                except (json.JSONDecodeError, ValueError, OSError):
                    errors["backup_file"] = "invalid_backup_json"

        return self.async_show_form(
            step_id="restore_backup",
            data_schema=vol.Schema(
                {
                    vol.Required("backup_file"): selector.FileSelector(
                        selector.FileSelectorConfig(accept=".json,application/json")
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            return await self.async_step_battery()

        return self.async_show_form(
            step_id="solar",
            data_schema=_step2_schema(self._data),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = _flatten_input(user_input)
            errors = _validate_step3(flat)
            if not errors:
                self._data.update(flat)
                return await self.async_step_control()

        return self.async_show_form(
            step_id="battery",
            data_schema=_step3_schema(self._data),
            errors=errors,
        )

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            self._data.update(_flatten_input(user_input))
            return self.async_create_entry(title="", data=self._data)

        return self.async_show_form(
            step_id="control",
            data_schema=_step4_schema(self.hass, self._data),
        )
