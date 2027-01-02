"""Price/solar ingestion and deterministic LP solve/dispatch preparation pipeline."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .config_factory import (
    build_cold_derating_config,
    build_smart_feed_in_config,
    build_tariff_config,
)
from .const import (
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICE_SELL_ENTITY,
    CONF_PV_AZIMUTH_DEG,
    CONF_PV_PEAK_KWP,
    CONF_PV_POWER_ENTITY,
    CONF_PV_TILT_DEG,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_VACATION_MIN_DISCHARGE_W,
    CONF_WEATHER_FALLBACK_ENTITY,
    DEFAULT_PV_AZIMUTH_DEG,
    DEFAULT_PV_TILT_DEG,
    DEFAULT_VACATION_MIN_DISCHARGE_W,
    PRICING_MODE_SPOT_FORMULA,
)
from .forecaster import HabitForecaster
from .models import (
    BatteryConfig,
    LoadBreakdown,
    LoadModifier,
    OptimizationInput,
    OptimizationResult,
    PriceSlot,
    ScheduleSlot,
    apply_temperature_derating,
)
from .optimizer import optimize_schedule
from .price_adapter import TariffConfig, build_price_slots, is_market_price_non_positive
from .recorder_bridge import (
    async_fetch_forecast_solar_attributes,
    async_fetch_official_nordpool_attributes,
    async_get_weather_forecasts,
)
from .solar_adapter import (
    align_solar_forecast,
    apply_live_solar_nowcast,
    build_solar_forecast,
    detect_solar_curtailment,
)
from .telemetry import read_watts

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class FetchedMarketInputs:
    """Fetched price slots, solar forecast, and raw attributes for history seeding."""

    price_slots: list[PriceSlot]
    solar_forecast_w: list[float]
    used_buy_attrs: dict[str, Any]
    used_sell_attrs: dict[str, Any] | None
    used_tariff: TariffConfig
    raw_solar_forecast_w: list[float]
    current_slot_curtailed: bool = False


@dataclass(slots=True)
class SolveDispatchOutput:
    """LP optimization result plus hardware-ready dispatch slot and un-derated ceiling."""

    result: OptimizationResult
    dispatch_slot: ScheduleSlot | None
    dispatch_battery: BatteryConfig


async def async_fetch_market_inputs(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
    *,
    latest_breakdown: LoadBreakdown | None,
    now: datetime,
) -> FetchedMarketInputs | None:
    """Fetch dynamic prices (sensor or official Nord Pool) and solar PV forecast."""
    buy_ent = cfg.get(CONF_PRICE_BUY_ENTITY)
    buy_state = hass.states.get(buy_ent) if buy_ent else None
    if buy_state is None:
        _LOGGER.debug("Price buy entity %s unavailable", buy_ent)
        return None

    sell_ent = cfg.get(CONF_PRICE_SELL_ENTITY)
    sell_state = hass.states.get(sell_ent) if sell_ent else None

    tariff_cfg = build_tariff_config(cfg)
    used_buy_attrs = dict(buy_state.attributes)
    used_sell_attrs = dict(sell_state.attributes) if sell_state else None
    used_tariff = tariff_cfg

    price_slots = build_price_slots(
        buy_attributes=used_buy_attrs,
        sell_attributes=used_sell_attrs,
        tariff=used_tariff,
        now=now,
    )

    # Fallback for official HA Core Nord Pool integration (raw wholesale spot prices)
    if not price_slots and buy_ent:
        np_attrs = await async_fetch_official_nordpool_attributes(hass, buy_ent, now)
        if np_attrs:
            used_buy_attrs = np_attrs
            used_sell_attrs = None
            used_tariff = replace(tariff_cfg, pricing_mode=PRICING_MODE_SPOT_FORMULA)
            price_slots = build_price_slots(
                buy_attributes=used_buy_attrs,
                sell_attributes=used_sell_attrs,
                tariff=used_tariff,
                now=now,
            )

    if not price_slots:
        _LOGGER.warning("No future price slots parsed from %s", buy_ent)
        return None

    intervals = [(s.start, s.end) for s in price_slots]

    # Solar PV forecast (primary Forecast.Solar / Solcast -> weather.* fallback)
    solar_ent = cfg.get(CONF_SOLAR_FORECAST_ENTITY)
    solar_state = hass.states.get(solar_ent) if solar_ent else None
    solar_attrs = (
        dict(solar_state.attributes)
        if (solar_state is not None and solar_state.state not in ("unknown", "unavailable"))
        else None
    )
    primary_solar = align_solar_forecast(intervals, solar_attrs)
    if primary_solar is None and solar_ent:
        fs_attrs = await async_fetch_forecast_solar_attributes(hass, solar_ent)
        if fs_attrs:
            primary_solar = align_solar_forecast(intervals, fs_attrs)
    weather_forecasts = None
    if primary_solar is None and (
        cfg.get(CONF_WEATHER_FALLBACK_ENTITY) or float(cfg.get(CONF_PV_PEAK_KWP, 0.0)) > 0.0
    ):
        weather_forecasts = await async_get_weather_forecasts(
            hass, cfg.get(CONF_WEATHER_FALLBACK_ENTITY)
        )

    raw_solar_forecast_w = (
        primary_solar
        if primary_solar is not None
        else build_solar_forecast(
            slot_intervals=intervals,
            solar_attributes=None,
            weather_forecasts=weather_forecasts,
            latitude=hass.config.latitude,
            longitude=hass.config.longitude,
            pv_peak_kwp=float(cfg.get(CONF_PV_PEAK_KWP, 0.0)),
            pv_tilt_deg=float(cfg.get(CONF_PV_TILT_DEG, DEFAULT_PV_TILT_DEG)),
            pv_azimuth_deg=float(cfg.get(CONF_PV_AZIMUTH_DEG, DEFAULT_PV_AZIMUTH_DEG)),
        )
    )
    smart_feed_in = build_smart_feed_in_config(cfg)
    pv_ent = cfg.get(CONF_PV_POWER_ENTITY)
    live_pv_w = read_watts(hass, pv_ent) if pv_ent else None

    first_slot = price_slots[0]
    first_mid = first_slot.start + (first_slot.end - first_slot.start) / 2
    current_slot_curtailed = detect_solar_curtailment(
        smart_feed_in_enabled=smart_feed_in.enabled,
        slot_time=first_mid,
        latitude=hass.config.latitude,
        longitude=hass.config.longitude,
        expected_solar_w=raw_solar_forecast_w[0] if raw_solar_forecast_w else 0.0,
        actual_pv_w=live_pv_w,
        has_pv_sensor=bool(pv_ent),
        market_price_non_positive=is_market_price_non_positive(
            first_slot.buy_price,
            first_slot.sell_price,
            used_tariff,
            spot_price=first_slot.spot_price,
        ),
    )

    solar_forecast_w = list(raw_solar_forecast_w)
    if latest_breakdown is not None:
        unforecasted_exp = (
            max(0.0, -latest_breakdown.p1_net_w)
            if latest_breakdown.battery_discharge_w < 50.0
            else 0.0
        )
        nowcast_pv_w = live_pv_w if live_pv_w is not None else latest_breakdown.pv_w
        solar_forecast_w = apply_live_solar_nowcast(
            solar_forecast_w=solar_forecast_w,
            slot_intervals=intervals,
            now=now,
            current_pv_w=nowcast_pv_w,
            unforecasted_p1_export_w=unforecasted_exp,
            curtailed=current_slot_curtailed,
        )

    return FetchedMarketInputs(
        price_slots=price_slots,
        solar_forecast_w=solar_forecast_w,
        used_buy_attrs=used_buy_attrs,
        used_sell_attrs=used_sell_attrs,
        used_tariff=used_tariff,
        raw_solar_forecast_w=raw_solar_forecast_w,
        current_slot_curtailed=current_slot_curtailed,
    )


def solve_battery_schedule(
    battery: BatteryConfig,
    cfg: Mapping[str, Any],
    *,
    forecaster: HabitForecaster,
    price_slots: list[PriceSlot],
    solar_forecast_w: list[float],
    latest_breakdown: LoadBreakdown | None,
    active_modifiers: list[LoadModifier],
    soc_pct: float,
    temp_c: float | None,
    vacation_mode: bool,
    now: datetime,
) -> SolveDispatchOutput:
    """Solve deterministic LP schedule and prepare cold-safe live hardware dispatch slot."""
    intervals = [(s.start, s.end) for s in price_slots]
    current_load_w = latest_breakdown.reconstructed_load_w if latest_breakdown else None
    load_forecast_w = forecaster.forecast_horizon(
        slot_intervals=intervals,
        now=now,
        current_load_w=current_load_w,
        active_modifiers=active_modifiers,
    )

    # In Vacation Mode, focus on profit arbitrage & skip low-wattage trickle self-consumption
    base_battery = battery
    if vacation_mode:
        base_battery = replace(
            battery,
            allow_grid_export=True,
            min_useful_discharge_w=float(
                cfg.get(CONF_VACATION_MIN_DISCHARGE_W, DEFAULT_VACATION_MIN_DISCHARGE_W)
            ),
        )

    # Cold-weather BMS derating applies ONLY to the LP planner so timing/capacity estimates
    # stay realistic while the battery's own BMS ramps live wattage safely as cells warm up.
    opt_battery = apply_temperature_derating(
        base_battery, temp_c, build_cold_derating_config(cfg)
    )

    opt_input = OptimizationInput(
        battery=opt_battery,
        initial_soc_pct=soc_pct,
        slots=price_slots,
        load_forecast_w=load_forecast_w,
        solar_forecast_w=solar_forecast_w,
    )
    result = optimize_schedule(opt_input)

    dispatch_slot: ScheduleSlot | None = None
    if result.current_slot is not None:
        curr = result.current_slot
        dispatch_slot = curr
        # During full-speed cold charge/discharge slots, send the un-derated configured
        # ceiling so the battery's own BMS can ramp smoothly as self-heating warms cells.
        if (
            curr.action == "charge"
            and opt_battery.max_charge_power_w < base_battery.max_charge_power_w
            and opt_battery.max_charge_power_w > 0
            and curr.charge_w >= 0.95 * opt_battery.max_charge_power_w
        ):
            dispatch_slot = replace(curr, charge_w=base_battery.max_charge_power_w)
        elif (
            curr.action == "discharge_export"
            and opt_battery.max_discharge_power_w < base_battery.max_discharge_power_w
            and opt_battery.max_discharge_power_w > 0
            and curr.discharge_w >= 0.95 * opt_battery.max_discharge_power_w
        ):
            dispatch_slot = replace(curr, discharge_w=base_battery.max_discharge_power_w)

    return SolveDispatchOutput(
        result=result,
        dispatch_slot=dispatch_slot,
        dispatch_battery=base_battery,
    )
