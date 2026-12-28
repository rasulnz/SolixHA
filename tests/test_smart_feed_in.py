"""Unit tests for Smart Feed-In (Slim Terugleveren) config, curtailment detection, and exclusions."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.solix_optimizer.backfill import merge_chart_history_slots
from custom_components.solix_optimizer.chart_history import (
    build_chart_history_slot,
    export_chart_history_dict,
    filter_non_curtailed_solar_slots,
    is_solar_curtailed_slot,
    parse_chart_history_dict,
)
from custom_components.solix_optimizer.config_factory import (
    build_battery_config,
    build_smart_feed_in_config,
    build_tariff_config,
)
from custom_components.solix_optimizer.const import (
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICING_MODE,
    CONF_PV_POWER_ENTITY,
    CONF_SMART_FEED_IN_BONUS_PCT,
    CONF_SMART_FEED_IN_ENABLED,
    CONF_SOLAR_FORECAST_ENTITY,
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
    PRICING_MODE_SEPARATE_ALL_IN,
    PRICING_MODE_SPOT_FORMULA,
)
from custom_components.solix_optimizer.models import (
    LoadBreakdown,
    OptimizationInput,
    PriceSlot,
)
from custom_components.solix_optimizer.optimization_pipeline import async_fetch_market_inputs
from custom_components.solix_optimizer.optimizer import optimize_schedule
from custom_components.solix_optimizer.price_adapter import (
    TariffConfig,
    build_price_slots,
    estimate_bare_spot_price,
    is_market_price_non_positive,
)
from custom_components.solix_optimizer.solar_adapter import (
    apply_live_solar_nowcast,
    detect_solar_curtailment,
)

# Netherlands reference coordinates (Amsterdam)
NL_LAT = 52.37
NL_LON = 4.90
SUMMER_NOON_UTC = datetime(2026, 6, 21, 11, 0, tzinfo=UTC)
SUMMER_NIGHT_UTC = datetime(2026, 6, 21, 1, 0, tzinfo=UTC)


def test_smart_feed_in_config_factory_defaults_and_clamping() -> None:
    """SmartFeedInConfig defaults to disabled / 0.0% and clamps percentage safely."""
    default_cfg = build_smart_feed_in_config({})
    assert default_cfg.enabled is False
    assert default_cfg.bonus_pct == pytest.approx(0.0)

    enabled_cfg = build_smart_feed_in_config(
        {
            CONF_SMART_FEED_IN_ENABLED: True,
            CONF_SMART_FEED_IN_BONUS_PCT: 15.0,
        }
    )
    assert enabled_cfg.enabled is True
    assert enabled_cfg.bonus_pct == pytest.approx(15.0)

    clamped_low = build_smart_feed_in_config({CONF_SMART_FEED_IN_BONUS_PCT: -5.0})
    clamped_high = build_smart_feed_in_config({CONF_SMART_FEED_IN_BONUS_PCT: 150.0})
    assert clamped_low.bonus_pct == pytest.approx(0.0)
    assert clamped_high.bonus_pct == pytest.approx(100.0)


def test_translations_and_strings_contain_smart_feed_in_descriptions() -> None:
    """Both strings.json and translations/en.json define identical Smart Feed-In UI descriptions."""
    base = Path(__file__).resolve().parent.parent / "custom_components" / "solix_optimizer"
    strings_data = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    en_data = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings_data == en_data

    setup_sec = strings_data["config"]["step"]["prices_solar"]["sections"]["smart_feed_in"]
    opts_sec = strings_data["options"]["step"]["solar"]["sections"]["smart_feed_in"]
    for sec in (setup_sec, opts_sec):
        assert CONF_SMART_FEED_IN_ENABLED in sec["data"]
        assert CONF_SMART_FEED_IN_BONUS_PCT in sec["data"]
        assert CONF_SMART_FEED_IN_ENABLED in sec["data_description"]
        bonus_desc = sec["data_description"][CONF_SMART_FEED_IN_BONUS_PCT].lower()
        assert "sunrise" in bonus_desc and "sunset" in bonus_desc
        assert "positive" in bonus_desc
        assert "battery" in bonus_desc


def test_bare_spot_price_detection_across_all_pricing_modes() -> None:
    """Bare spot <= 0 is detected in spot_formula & derived modes; separate mode uses sell_price."""
    # 1. spot_formula: negative bare spot (-0.02) still produces positive all-in buy/sell prices
    tariff_spot = TariffConfig(
        pricing_mode=PRICING_MODE_SPOT_FORMULA,
        vat_rate=0.21,
        energy_tax_ex_vat=0.08802,
        buy_fee_ex_vat=0.015,
        sell_fee_ex_vat=0.015,
        apply_vat_to_sell=True,
        saldering_enabled=True,
    )
    attrs_spot = {
        "prices": [
            {"from": "2026-06-21T11:00:00+00:00", "till": "2026-06-21T11:15:00+00:00", "price": -0.02},
            {"from": "2026-06-21T11:15:00+00:00", "till": "2026-06-21T11:30:00+00:00", "price": 0.0},
            {"from": "2026-06-21T11:30:00+00:00", "till": "2026-06-21T11:45:00+00:00", "price": 0.03},
        ]
    }
    slots_spot = build_price_slots(attrs_spot, tariff=tariff_spot)
    assert slots_spot[0].buy_price > 0.0
    assert slots_spot[0].sell_price > 0.0
    assert slots_spot[0].spot_price == pytest.approx(-0.02)
    assert is_market_price_non_positive(
        slots_spot[0].buy_price, slots_spot[0].sell_price, tariff_spot, spot_price=slots_spot[0].spot_price
    )
    assert is_market_price_non_positive(
        slots_spot[1].buy_price, slots_spot[1].sell_price, tariff_spot, spot_price=slots_spot[1].spot_price
    )
    assert not is_market_price_non_positive(
        slots_spot[2].buy_price, slots_spot[2].sell_price, tariff_spot, spot_price=slots_spot[2].spot_price
    )

    # 2. buy_all_in_derived_sell: backs out exact bare spot from all-in buy price
    tariff_derived = TariffConfig(
        pricing_mode=PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
        vat_rate=0.21,
        energy_tax_ex_vat=0.08802,
        buy_fee_ex_vat=0.015,
        sell_fee_ex_vat=0.015,
        saldering_enabled=True,
    )
    all_in_zero_spot = (0.0 + 0.015 + 0.08802) * 1.21
    all_in_neg_spot = (-0.015 + 0.015 + 0.08802) * 1.21
    all_in_pos_spot = (0.04 + 0.015 + 0.08802) * 1.21
    assert estimate_bare_spot_price(all_in_zero_spot, tariff_derived) == pytest.approx(0.0, abs=1e-9)
    assert is_market_price_non_positive(all_in_zero_spot, 0.08, tariff_derived)
    assert is_market_price_non_positive(all_in_neg_spot, 0.06, tariff_derived)
    assert not is_market_price_non_positive(all_in_pos_spot, 0.12, tariff_derived)

    # 3. separate_buy_sell: spot_price is None, falls back to sell_price <= 0
    tariff_sep = TariffConfig(pricing_mode=PRICING_MODE_SEPARATE_ALL_IN)
    slots_sep = build_price_slots(
        buy_attributes={
            "prices": [
                {"from": "2026-06-21T11:00:00+00:00", "till": "2026-06-21T11:15:00+00:00", "price": 0.12},
                {"from": "2026-06-21T11:15:00+00:00", "till": "2026-06-21T11:30:00+00:00", "price": 0.20},
            ]
        },
        sell_attributes={
            "prices": [
                {"from": "2026-06-21T11:00:00+00:00", "till": "2026-06-21T11:15:00+00:00", "price": -0.01},
                {"from": "2026-06-21T11:15:00+00:00", "till": "2026-06-21T11:30:00+00:00", "price": 0.05},
            ]
        },
        tariff=tariff_sep,
    )
    assert slots_sep[0].spot_price is None
    assert is_market_price_non_positive(slots_sep[0].buy_price, slots_sep[0].sell_price, tariff_sep)
    assert not is_market_price_non_positive(slots_sep[1].buy_price, slots_sep[1].sell_price, tariff_sep)


def test_detect_solar_curtailment_conditions() -> None:
    """Reactive curtailment detection enforces all thresholds and avoids cloud/disabled false positives."""
    # Disabled mode -> never triggers
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=False,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2500.0,
        actual_pv_w=0.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # Normal cloudy drop during positive market price -> NOT curtailed
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2500.0,
        actual_pv_w=10.0,
        has_pv_sensor=True,
        market_price_non_positive=False,
    )

    # Clear curtailment: enabled + negative price + daytime + expected >= 300 W + PV ~ 0 W
    assert detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2500.0,
        actual_pv_w=0.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # Partial throttling curtailment (< 15% of 2000 W = 300 W)
    assert detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2000.0,
        actual_pv_w=250.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )
    # Not curtailed when PV >= 15% (e.g. 400 W / 2000 W = 20%)
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2000.0,
        actual_pv_w=400.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # 50 W floor rule when expected is 300 W (15% = 45 W, floor = 50 W)
    assert detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=300.0,
        actual_pv_w=48.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=300.0,
        actual_pv_w=55.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # Below 300 W meaningful solar threshold -> False
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=250.0,
        actual_pv_w=0.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # Nighttime (solar elevation <= 0°) -> False
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NIGHT_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=1000.0,
        actual_pv_w=0.0,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )

    # Missing or unavailable live PV sensor -> False
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2500.0,
        actual_pv_w=0.0,
        has_pv_sensor=False,
        market_price_non_positive=True,
    )
    assert not detect_solar_curtailment(
        smart_feed_in_enabled=True,
        slot_time=SUMMER_NOON_UTC,
        latitude=NL_LAT,
        longitude=NL_LON,
        expected_solar_w=2500.0,
        actual_pv_w=None,
        has_pv_sensor=True,
        market_price_non_positive=True,
    )


def test_apply_live_solar_nowcast_protects_upcoming_slots_when_curtailed() -> None:
    """When curtailed=True, upcoming forecast slots are NOT dragged down by 0 W live PV."""
    base_fc = [3000.0, 2900.0, 2800.0, 2700.0]
    intervals = [
        (SUMMER_NOON_UTC + timedelta(minutes=15 * i), SUMMER_NOON_UTC + timedelta(minutes=15 * (i + 1)))
        for i in range(4)
    ]

    # Without curtailment (e.g., sudden thick cloud): upcoming slots ARE blended downward
    cloudy = apply_live_solar_nowcast(
        base_fc, intervals, now=SUMMER_NOON_UTC, current_pv_w=0.0, curtailed=False
    )
    assert cloudy[0] < 1000.0
    assert cloudy[1] < 2000.0
    assert cloudy[2] < 2500.0

    # With curtailment: only current slot (i=0) reflects curtailed PV; upcoming slots remain intact
    curtailed = apply_live_solar_nowcast(
        base_fc, intervals, now=SUMMER_NOON_UTC, current_pv_w=0.0, curtailed=True
    )
    assert curtailed[0] == pytest.approx(cloudy[0])
    assert curtailed[1] == pytest.approx(2900.0)
    assert curtailed[2] == pytest.approx(2800.0)
    assert curtailed[3] == pytest.approx(2700.0)


def test_chart_history_curtailment_flag_roundtrip_filter_and_backfill_protection() -> None:
    """Curtailed slots are flagged, survive serialization, are excluded by helper, and resist backfill."""
    bd = LoadBreakdown(
        p1_net_w=400.0,
        pv_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
        battery_net_w=0.0,
        reconstructed_load_w=400.0,
        pv_included_in_balance=True,
    )
    normal_slot = build_chart_history_slot(
        "2026-06-21T11:00:00+00:00", bd, soc_pct=50.0, buy_price=0.20, sell_price=0.10
    )
    curtailed_slot = build_chart_history_slot(
        "2026-06-21T11:15:00+00:00",
        bd,
        soc_pct=50.0,
        buy_price=0.10,
        sell_price=0.05,
        solar_curtailed=True,
    )

    assert "solar_curtailed" not in normal_slot
    assert curtailed_slot["solar_curtailed"] is True
    assert not is_solar_curtailed_slot(normal_slot)
    assert is_solar_curtailed_slot(curtailed_slot)

    filtered = filter_non_curtailed_solar_slots([normal_slot, curtailed_slot])
    assert len(filtered) == 1
    assert filtered[0]["start"] == "2026-06-21T11:00:00+00:00"

    # Storage round-trip preserves solar_curtailed
    payload = export_chart_history_dict(
        {"2026-06-21": {normal_slot["start"]: normal_slot, curtailed_slot["start"]: curtailed_slot}},
        {},
        backfilled=True,
    )
    parsed = parse_chart_history_dict(payload)
    assert parsed is not None
    parsed_days, _, _ = parsed
    assert parsed_days["2026-06-21"]["2026-06-21T11:15:00+00:00"]["solar_curtailed"] is True

    # Backfill merge preserves curtailed slot (even without explicit source="live")
    existing = {"2026-06-21": {"2026-06-21T11:15:00+00:00": dict(curtailed_slot)}}
    backfill_slot = dict(normal_slot, start="2026-06-21T11:15:00+00:00", source="backfill")
    changed = merge_chart_history_slots(
        existing,
        {"2026-06-21": {"2026-06-21T11:15:00+00:00": backfill_slot}},
    )
    assert changed == 0
    assert existing["2026-06-21"]["2026-06-21T11:15:00+00:00"]["solar_curtailed"] is True


def test_optimizer_does_not_apply_smart_feed_in_bonus_to_battery_export() -> None:
    """Smart Feed-In config/bonus must NOT alter home battery export pricing in optimizer.py."""
    base_cfg = {CONF_SMART_FEED_IN_ENABLED: False, CONF_SMART_FEED_IN_BONUS_PCT: 0.0}
    sfi_cfg = {CONF_SMART_FEED_IN_ENABLED: True, CONF_SMART_FEED_IN_BONUS_PCT: 15.0}

    slots = [
        PriceSlot(
            start=SUMMER_NOON_UTC + timedelta(minutes=15 * i),
            end=SUMMER_NOON_UTC + timedelta(minutes=15 * (i + 1)),
            buy_price=0.10 if i < 4 else 0.40,
            sell_price=0.05 if i < 4 else 0.30,
            spot_price=-0.01 if i < 4 else 0.25,
        )
        for i in range(8)
    ]

    res_base = optimize_schedule(
        OptimizationInput(
            battery=build_battery_config(base_cfg),
            initial_soc_pct=50.0,
            slots=slots,
            load_forecast_w=[300.0] * 8,
            solar_forecast_w=[0.0] * 8,
        )
    )
    res_sfi = optimize_schedule(
        OptimizationInput(
            battery=build_battery_config(sfi_cfg),
            initial_soc_pct=50.0,
            slots=slots,
            load_forecast_w=[300.0] * 8,
            solar_forecast_w=[0.0] * 8,
        )
    )
    assert build_tariff_config(base_cfg) == build_tariff_config(sfi_cfg)
    assert res_base.total_cost_eur == pytest.approx(res_sfi.total_cost_eur)
    assert [s.action for s in res_base.slots] == [s.action for s in res_sfi.slots]
    assert [s.battery_to_grid_w for s in res_base.slots] == [
        s.battery_to_grid_w for s in res_sfi.slots
    ]


@pytest.mark.asyncio
async def test_async_fetch_market_inputs_detects_curtailment_and_preserves_upcoming_solar() -> None:
    """Pipeline reactively detects curtailment on slot 0 and keeps upcoming positive-price solar intact."""

    class _FakeStates:
        def __init__(self, states: dict[str, SimpleNamespace]) -> None:
            self._states = states

        def get(self, entity_id: str) -> SimpleNamespace | None:
            return self._states.get(entity_id)

    price_attrs = {
        "prices": [
            {"from": "2026-06-21T11:00:00+00:00", "till": "2026-06-21T11:15:00+00:00", "price": -0.02},
            {"from": "2026-06-21T11:15:00+00:00", "till": "2026-06-21T11:30:00+00:00", "price": 0.04},
            {"from": "2026-06-21T11:30:00+00:00", "till": "2026-06-21T11:45:00+00:00", "price": 0.06},
        ]
    }
    solar_attrs = {
        "watts": {
            "2026-06-21T11:00:00+00:00": 2400,
            "2026-06-21T11:15:00+00:00": 2500,
            "2026-06-21T11:30:00+00:00": 2600,
            "2026-06-21T11:45:00+00:00": 2600,
        }
    }
    cfg = {
        CONF_PRICE_BUY_ENTITY: "sensor.price_buy",
        CONF_PRICING_MODE: PRICING_MODE_SPOT_FORMULA,
        CONF_SOLAR_FORECAST_ENTITY: "sensor.solar_forecast",
        CONF_PV_POWER_ENTITY: "sensor.pv_power",
        CONF_SMART_FEED_IN_ENABLED: True,
        CONF_SMART_FEED_IN_BONUS_PCT: 15.0,
    }
    latest_bd = LoadBreakdown(
        p1_net_w=400.0,
        pv_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
        battery_net_w=0.0,
        reconstructed_load_w=400.0,
        pv_included_in_balance=True,
    )

    # Case 1: PV sensor online and reporting 0 W during negative bare spot -> curtailed
    hass_curtailed = SimpleNamespace(
        config=SimpleNamespace(latitude=NL_LAT, longitude=NL_LON),
        states=_FakeStates(
            {
                "sensor.price_buy": SimpleNamespace(state="0.10", attributes=price_attrs),
                "sensor.solar_forecast": SimpleNamespace(state="2400", attributes=solar_attrs),
                "sensor.pv_power": SimpleNamespace(state="0", attributes={"unit_of_measurement": "W"}),
            }
        ),
    )
    fetched = await async_fetch_market_inputs(
        hass_curtailed, cfg, latest_breakdown=latest_bd, now=SUMMER_NOON_UTC
    )
    assert fetched is not None
    assert fetched.current_slot_curtailed is True
    assert fetched.raw_solar_forecast_w[0] == pytest.approx(2450.0)
    # Current slot reflects depressed live PV; upcoming positive-price slots remain untouched
    assert fetched.solar_forecast_w[0] < 1000.0
    assert fetched.solar_forecast_w[1] == pytest.approx(fetched.raw_solar_forecast_w[1])
    assert fetched.solar_forecast_w[2] == pytest.approx(fetched.raw_solar_forecast_w[2])

    # Case 2: PV sensor unavailable -> NOT falsely marked as curtailed
    hass_unavail = SimpleNamespace(
        config=SimpleNamespace(latitude=NL_LAT, longitude=NL_LON),
        states=_FakeStates(
            {
                "sensor.price_buy": SimpleNamespace(state="0.10", attributes=price_attrs),
                "sensor.solar_forecast": SimpleNamespace(state="2400", attributes=solar_attrs),
                "sensor.pv_power": SimpleNamespace(
                    state="unavailable", attributes={"unit_of_measurement": "W"}
                ),
            }
        ),
    )
    fetched_unavail = await async_fetch_market_inputs(
        hass_unavail, cfg, latest_breakdown=latest_bd, now=SUMMER_NOON_UTC
    )
    assert fetched_unavail is not None
    assert fetched_unavail.current_slot_curtailed is False
