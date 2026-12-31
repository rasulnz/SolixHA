"""Voluptuous form schemas and validators for SolixFlow Config & Options Flows.

UX Design:
- Initial setup (Add Integration): Clear 3-step guided wizard (Meters & Battery ->
  Prices & Solar -> Power Limits), starting safely in Shadow Mode (dry-run).
- Configure (Options Flow): Direct 7-item menu where each screen covers a single
  focused topic (Meters, Prices/Taxes, Solar, Battery/Economics, Live Control,
  Habits/Toggles, or Backup Restore) with plain-English guidance on every field.
- All collapsed sections flatten into identical flat `entry.data` / `entry.options` keys.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_ALLOW_GRID_EXPORT,
    CONF_APPLY_VAT_TO_SELL,
    CONF_AWAY_SCALE_FACTOR,
    CONF_BATTERY_CHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_FLOW_SELECT_ENTITIES,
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
    CONF_FLOW_CHARGE,
    CONF_FLOW_DISCHARGE,
    CONF_FLOW_IDLE,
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
    CONF_SMART_FEED_IN_ENABLED,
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
    DEFAULT_SMART_FEED_IN_ENABLED,
    DEFAULT_VACATION_BASELOAD_W,
    DEFAULT_VACATION_MIN_DISCHARGE_W,
    DEFAULT_VAT_RATE,
    MAX_CONNECTION_GROUPS,
    MAX_HABIT_WINDOW_WEEKS,
    MIN_CONNECTION_GROUPS,
    MIN_HABIT_WINDOW_WEEKS,
    PRICING_MODE_SPOT_FORMULA,
    PRICING_MODES,
    PV_COUPLING_AC,
    PV_COUPLING_MODES,
)

# Collapsible section keys (flattened into flat entry.data / entry.options keys on submit)
SECTION_ALT_SENSORS = "alt_sensors"
SECTION_TARIFF = "tariff_options"
SECTION_SELL_SENSOR = "sell_sensor"
SECTION_WEATHER_FALLBACK = "weather_fallback"
SECTION_SMART_FEED_IN = "smart_feed_in"
SECTION_ECONOMICS = "economics"
SECTION_COLD_DERATING = "cold_derating"
SECTION_CONTROL_ENTITIES = "control_entities"
SECTION_CONTROL_OPTIONS = "control_options"

_ALL_SECTIONS = frozenset(
    {
        SECTION_ALT_SENSORS,
        SECTION_TARIFF,
        SECTION_SELL_SENSOR,
        SECTION_WEATHER_FALLBACK,
        SECTION_SMART_FEED_IN,
        SECTION_ECONOMICS,
        SECTION_COLD_DERATING,
        SECTION_CONTROL_ENTITIES,
        SECTION_CONTROL_OPTIONS,
    }
)


def _flatten_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Flatten collapsible HA section dicts into flat entry.data/entry.options keys."""
    flat: dict[str, Any] = {}
    for key, val in user_input.items():
        if key in _ALL_SECTIONS and isinstance(val, dict):
            flat.update(val)
        else:
            flat[key] = val
    return flat


def _sensor_selector(multiple: bool = False) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", multiple=multiple)
    )


def _num_box(
    *,
    min_v: float,
    max_v: float,
    step: float | str = 1,
    unit: str | None = None,
) -> selector.NumberSelector:
    cfg: dict[str, Any] = {
        "min": min_v,
        "max": max_v,
        "step": step,
        "mode": selector.NumberSelectorMode.BOX,
    }
    if unit is not None:
        cfg["unit_of_measurement"] = unit
    return selector.NumberSelector(selector.NumberSelectorConfig(**cfg))


def _discover_select_options(hass: HomeAssistant, entity_ids: list[str]) -> list[str]:
    """Read live dropdown options from user's selected select.* entities."""
    options: list[str] = []
    for ent_id in entity_ids:
        st = hass.states.get(ent_id)
        if st is None:
            continue
        raw_opts = st.attributes.get("options")
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                s = str(opt)
                if s not in options:
                    options.append(s)
    return options


def _tariff_fields_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    return {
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
            CONF_VAT_RATE, default=defaults.get(CONF_VAT_RATE, DEFAULT_VAT_RATE)
        ): _num_box(min_v=0.0, max_v=0.35, step=0.01),
        vol.Optional(
            CONF_ENERGY_TAX_EX_VAT,
            default=defaults.get(CONF_ENERGY_TAX_EX_VAT, DEFAULT_ENERGY_TAX_EX_VAT),
        ): _num_box(min_v=0.0, max_v=0.5, step="any", unit="€/kWh"),
        vol.Optional(
            CONF_BUY_FEE_EX_VAT,
            default=defaults.get(CONF_BUY_FEE_EX_VAT, DEFAULT_BUY_FEE_EX_VAT),
        ): _num_box(min_v=0.0, max_v=0.2, step="any", unit="€/kWh"),
        vol.Optional(
            CONF_SELL_FEE_EX_VAT,
            default=defaults.get(CONF_SELL_FEE_EX_VAT, DEFAULT_SELL_FEE_EX_VAT),
        ): _num_box(min_v=0.0, max_v=0.2, step="any", unit="€/kWh"),
        vol.Optional(
            CONF_APPLY_VAT_TO_SELL,
            default=defaults.get(CONF_APPLY_VAT_TO_SELL, DEFAULT_APPLY_VAT_TO_SELL),
        ): selector.BooleanSelector(),
        vol.Optional(
            CONF_SALDERING_ENABLED,
            default=defaults.get(CONF_SALDERING_ENABLED, DEFAULT_SALDERING_ENABLED),
        ): selector.BooleanSelector(),
    }


# ---------------------------------------------------------------------------
# Shared Focused Schemas (used by both 3-step Setup and 7-item Options Menu)
# ---------------------------------------------------------------------------
def _meters_schema(defaults: dict[str, Any]) -> vol.Schema:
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
                CONF_BATTERY_CHARGE_POWER_ENTITIES,
                default=defaults.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []),
            ): _sensor_selector(True),
            vol.Optional(
                CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
                default=defaults.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, []),
            ): _sensor_selector(True),
            vol.Optional(
                CONF_BATTERY_TEMPERATURE_ENTITY,
                description={"suggested_value": defaults.get(CONF_BATTERY_TEMPERATURE_ENTITY)},
            ): _sensor_selector(False),
            vol.Required(SECTION_ALT_SENSORS): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_BATTERY_POWER_ENTITIES,
                            default=defaults.get(CONF_BATTERY_POWER_ENTITIES, []),
                        ): _sensor_selector(True),
                        vol.Optional(
                            CONF_INVERT_BATTERY_POWER_SIGN,
                            default=defaults.get(CONF_INVERT_BATTERY_POWER_SIGN, False),
                        ): selector.BooleanSelector(),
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
                    }
                ),
                {"collapsed": True},
            ),
        }
    )


def _smart_feed_in_fields_schema(defaults: dict[str, Any]) -> dict[Any, Any]:
    return {
        vol.Optional(
            CONF_SMART_FEED_IN_ENABLED,
            default=defaults.get(
                CONF_SMART_FEED_IN_ENABLED, DEFAULT_SMART_FEED_IN_ENABLED
            ),
        ): selector.BooleanSelector(),
    }


def _setup_prices_solar_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_PRICE_BUY_ENTITY,
                description={"suggested_value": defaults.get(CONF_PRICE_BUY_ENTITY)},
            ): _sensor_selector(False),
            vol.Optional(
                CONF_PV_POWER_ENTITY,
                description={"suggested_value": defaults.get(CONF_PV_POWER_ENTITY)},
            ): _sensor_selector(False),
            vol.Optional(
                CONF_SOLAR_FORECAST_ENTITY,
                description={"suggested_value": defaults.get(CONF_SOLAR_FORECAST_ENTITY)},
            ): _sensor_selector(False),
            vol.Required(SECTION_TARIFF): section(
                vol.Schema(_tariff_fields_schema(defaults)),
                {"collapsed": True},
            ),
            vol.Required(SECTION_SMART_FEED_IN): section(
                vol.Schema(_smart_feed_in_fields_schema(defaults)),
                {"collapsed": True},
            ),
        }
    )


def _options_tariff_schema(defaults: dict[str, Any]) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_PRICE_BUY_ENTITY,
            description={"suggested_value": defaults.get(CONF_PRICE_BUY_ENTITY)},
        ): _sensor_selector(False),
    }
    fields.update(_tariff_fields_schema(defaults))
    fields[vol.Required(SECTION_SELL_SENSOR)] = section(
        vol.Schema(
            {
                vol.Optional(
                    CONF_PRICE_SELL_ENTITY,
                    description={"suggested_value": defaults.get(CONF_PRICE_SELL_ENTITY)},
                ): _sensor_selector(False),
                vol.Optional(
                    CONF_SELL_SENSOR_IS_EX_VAT,
                    default=defaults.get(CONF_SELL_SENSOR_IS_EX_VAT, False),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_SELL_SENSOR_EXTRA_FEE,
                    default=defaults.get(CONF_SELL_SENSOR_EXTRA_FEE, 0.0),
                ): _num_box(min_v=0.0, max_v=0.2, step="any", unit="€/kWh"),
            }
        ),
        {"collapsed": True},
    )
    return vol.Schema(fields)


def _options_solar_schema(defaults: dict[str, Any]) -> vol.Schema:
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
            vol.Required(
                CONF_PV_COUPLING_MODE,
                default=defaults.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(PV_COUPLING_MODES),
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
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
                        ): _num_box(min_v=0.0, max_v=30.0, step=0.1, unit="kWp"),
                        vol.Optional(
                            CONF_PV_TILT_DEG,
                            default=defaults.get(CONF_PV_TILT_DEG, DEFAULT_PV_TILT_DEG),
                        ): _num_box(min_v=0.0, max_v=90.0, step=1.0, unit="°"),
                        vol.Optional(
                            CONF_PV_AZIMUTH_DEG,
                            default=defaults.get(CONF_PV_AZIMUTH_DEG, DEFAULT_PV_AZIMUTH_DEG),
                        ): _num_box(min_v=0.0, max_v=360.0, step=5.0, unit="°"),
                    }
                ),
                {"collapsed": True},
            ),
            vol.Required(SECTION_SMART_FEED_IN): section(
                vol.Schema(_smart_feed_in_fields_schema(defaults)),
                {
                    "collapsed": not bool(
                        defaults.get(
                            CONF_SMART_FEED_IN_ENABLED, DEFAULT_SMART_FEED_IN_ENABLED
                        )
                    )
                },
            ),
        }
    )


def _battery_schema(defaults: dict[str, Any], *, include_advanced: bool) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_CAPACITY_KWH,
            default=defaults.get(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH),
        ): _num_box(min_v=1.0, max_v=100.0, step=0.5, unit="kWh"),
        vol.Required(
            CONF_CONNECTION_GROUPS,
            default=defaults.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS),
        ): _num_box(min_v=MIN_CONNECTION_GROUPS, max_v=MAX_CONNECTION_GROUPS, step=1),
        vol.Required(
            CONF_MAX_CHARGE_POWER_W,
            default=defaults.get(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W),
        ): _num_box(min_v=0, max_v=25000, step=100, unit="W"),
        vol.Required(
            CONF_MAX_DISCHARGE_POWER_W,
            default=defaults.get(CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W),
        ): _num_box(min_v=0, max_v=25000, step=100, unit="W"),
        vol.Required(
            CONF_MIN_SOC_PCT,
            default=defaults.get(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT),
        ): _num_box(min_v=0, max_v=80, step=1, unit="%"),
        vol.Optional(
            CONF_ALLOW_GRID_EXPORT,
            default=defaults.get(CONF_ALLOW_GRID_EXPORT, True),
        ): selector.BooleanSelector(),
    }
    if include_advanced:
        fields[vol.Required(SECTION_ECONOMICS)] = section(
            vol.Schema(
                {
                    vol.Required(
                        CONF_MAX_POWER_PER_UNIT_W,
                        default=defaults.get(
                            CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W
                        ),
                    ): _num_box(min_v=500, max_v=5000, step=100, unit="W"),
                    vol.Required(
                        CONF_ROUND_TRIP_EFFICIENCY,
                        default=defaults.get(
                            CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY
                        ),
                    ): _num_box(min_v=0.60, max_v=0.98, step=0.01),
                    vol.Required(
                        CONF_MAX_SOC_PCT,
                        default=defaults.get(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT),
                    ): _num_box(min_v=50, max_v=100, step=1, unit="%"),
                    vol.Required(
                        CONF_DEGRADATION_COST,
                        default=defaults.get(
                            CONF_DEGRADATION_COST, DEFAULT_DEGRADATION_COST_EUR_KWH
                        ),
                    ): _num_box(min_v=0.0, max_v=0.30, step="any", unit="€/kWh"),
                    vol.Optional(
                        CONF_MIN_PROFIT_MARGIN,
                        default=defaults.get(
                            CONF_MIN_PROFIT_MARGIN, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH
                        ),
                    ): _num_box(min_v=0.0, max_v=0.20, step="any", unit="€/kWh"),
                    vol.Optional(
                        CONF_MIN_SWITCH_GAIN_EUR,
                        default=defaults.get(
                            CONF_MIN_SWITCH_GAIN_EUR, DEFAULT_MIN_SWITCH_GAIN_EUR
                        ),
                    ): _num_box(min_v=0.0, max_v=0.20, step="any", unit="€"),
                }
            ),
            {"collapsed": True},
        )
        fields[vol.Required(SECTION_COLD_DERATING)] = section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_COLD_DERATING_START_C,
                        default=defaults.get(
                            CONF_COLD_DERATING_START_C, DEFAULT_COLD_DERATING_START_C
                        ),
                    ): _num_box(min_v=6, max_v=25, step=1, unit="°C"),
                    vol.Optional(
                        CONF_COLD_CHARGE_FACTOR_5C,
                        default=defaults.get(
                            CONF_COLD_CHARGE_FACTOR_5C, DEFAULT_COLD_CHARGE_FACTOR_5C
                        ),
                    ): _num_box(min_v=0.10, max_v=1.0, step=0.05),
                    vol.Optional(
                        CONF_COLD_CHARGE_FACTOR_0C,
                        default=defaults.get(
                            CONF_COLD_CHARGE_FACTOR_0C, DEFAULT_COLD_CHARGE_FACTOR_0C
                        ),
                    ): _num_box(min_v=0.0, max_v=1.0, step=0.05),
                    vol.Optional(
                        CONF_COLD_DISCHARGE_FACTOR_0C,
                        default=defaults.get(
                            CONF_COLD_DISCHARGE_FACTOR_0C, DEFAULT_COLD_DISCHARGE_FACTOR_0C
                        ),
                    ): _num_box(min_v=0.20, max_v=1.0, step=0.05),
                    vol.Optional(
                        CONF_COLD_CAPACITY_FACTOR_0C,
                        default=defaults.get(
                            CONF_COLD_CAPACITY_FACTOR_0C, DEFAULT_COLD_CAPACITY_FACTOR_0C
                        ),
                    ): _num_box(min_v=0.50, max_v=1.0, step=0.02),
                }
            ),
            {"collapsed": True},
        )
    return vol.Schema(fields)


def _options_control_schema(hass: HomeAssistant, defaults: dict[str, Any]) -> vol.Schema:
    selected_modes = list(defaults.get(CONF_BATTERY_MODE_SELECT_ENTITIES, []))
    discovered_modes = _discover_select_options(hass, selected_modes)
    selected_flows = list(defaults.get(CONF_BATTERY_FLOW_SELECT_ENTITIES, []))
    discovered_flows = _discover_select_options(hass, selected_flows)

    def _option_field(options: list[str]) -> Any:
        if options:
            return selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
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
            vol.Required(SECTION_CONTROL_ENTITIES): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_BATTERY_MODE_SELECT_ENTITIES,
                            default=selected_modes,
                        ): selector.EntitySelector(
                            selector.EntitySelectorConfig(domain="select", multiple=True)
                        ),
                        vol.Optional(
                            CONF_BATTERY_FLOW_SELECT_ENTITIES,
                            default=selected_flows,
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
                    }
                ),
                {"collapsed": False},
            ),
            vol.Required(SECTION_CONTROL_OPTIONS): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_MODE_SELF_CONSUMPTION,
                            default=defaults.get(CONF_MODE_SELF_CONSUMPTION, ""),
                        ): _option_field(discovered_modes),
                        vol.Optional(
                            CONF_MODE_IDLE,
                            default=defaults.get(CONF_MODE_IDLE, ""),
                        ): _option_field(discovered_modes),
                        vol.Optional(
                            CONF_MODE_CHARGE,
                            default=defaults.get(CONF_MODE_CHARGE, ""),
                        ): _option_field(discovered_modes),
                        vol.Optional(
                            CONF_MODE_DISCHARGE_EXPORT,
                            default=defaults.get(CONF_MODE_DISCHARGE_EXPORT, ""),
                        ): _option_field(discovered_modes),
                        vol.Optional(
                            CONF_FLOW_CHARGE,
                            default=defaults.get(CONF_FLOW_CHARGE, ""),
                        ): _option_field(discovered_flows),
                        vol.Optional(
                            CONF_FLOW_DISCHARGE,
                            default=defaults.get(CONF_FLOW_DISCHARGE, ""),
                        ): _option_field(discovered_flows),
                        vol.Optional(
                            CONF_FLOW_IDLE,
                            default=defaults.get(CONF_FLOW_IDLE, ""),
                        ): _option_field(discovered_flows),
                    }
                ),
                {"collapsed": not bool(selected_modes)},
            ),
        }
    )


def _options_habits_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_HABIT_WINDOW_WEEKS,
                default=defaults.get(CONF_HABIT_WINDOW_WEEKS, DEFAULT_HABIT_WINDOW_WEEKS),
            ): _num_box(
                min_v=MIN_HABIT_WINDOW_WEEKS, max_v=MAX_HABIT_WINDOW_WEEKS, step=1, unit="weeks"
            ),
            vol.Optional(
                CONF_NO_COOKING_START_HOUR,
                default=defaults.get(CONF_NO_COOKING_START_HOUR, DEFAULT_NO_COOKING_START_HOUR),
            ): _num_box(min_v=0, max_v=23, step=1),
            vol.Optional(
                CONF_NO_COOKING_END_HOUR,
                default=defaults.get(CONF_NO_COOKING_END_HOUR, DEFAULT_NO_COOKING_END_HOUR),
            ): _num_box(min_v=0, max_v=23, step=1),
            vol.Optional(
                CONF_NO_COOKING_REDUCTION_W,
                default=defaults.get(CONF_NO_COOKING_REDUCTION_W, DEFAULT_NO_COOKING_REDUCTION_W),
            ): _num_box(min_v=0, max_v=5000, step=50, unit="W"),
            vol.Optional(
                CONF_AWAY_SCALE_FACTOR,
                default=defaults.get(CONF_AWAY_SCALE_FACTOR, DEFAULT_AWAY_SCALE_FACTOR),
            ): _num_box(min_v=0.1, max_v=1.0, step=0.05),
            vol.Optional(
                CONF_HOME_ALL_DAY_SCALE_FACTOR,
                default=defaults.get(
                    CONF_HOME_ALL_DAY_SCALE_FACTOR, DEFAULT_HOME_ALL_DAY_SCALE_FACTOR
                ),
            ): _num_box(min_v=1.0, max_v=3.0, step=0.05),
            vol.Optional(
                CONF_VACATION_BASELOAD_W,
                default=defaults.get(CONF_VACATION_BASELOAD_W, DEFAULT_VACATION_BASELOAD_W),
            ): _num_box(min_v=0, max_v=1000, step=25, unit="W"),
            vol.Optional(
                CONF_VACATION_MIN_DISCHARGE_W,
                default=defaults.get(
                    CONF_VACATION_MIN_DISCHARGE_W, DEFAULT_VACATION_MIN_DISCHARGE_W
                ),
            ): _num_box(min_v=0, max_v=1500, step=50, unit="W"),
        }
    )


def _validate_battery(flat_input: dict[str, Any], base_data: dict[str, Any]) -> dict[str, str]:
    """Validate battery power guardrails (connection_groups * max_power_per_unit_w)."""
    merged = {**base_data, **flat_input}
    errors: dict[str, str] = {}
    groups = int(merged.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS))
    per_unit = float(merged.get(CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W))
    hard_limit = groups * per_unit

    if float(merged.get(CONF_MAX_CHARGE_POWER_W, 0)) > hard_limit:
        errors[CONF_MAX_CHARGE_POWER_W] = "exceeds_group_guardrail"
    if float(merged.get(CONF_MAX_DISCHARGE_POWER_W, 0)) > hard_limit:
        errors[CONF_MAX_DISCHARGE_POWER_W] = "exceeds_group_guardrail"
    if float(merged.get(CONF_MIN_SOC_PCT, 10)) >= float(merged.get(CONF_MAX_SOC_PCT, 100)):
        errors[CONF_MIN_SOC_PCT] = "invalid_soc_range"
    return errors
