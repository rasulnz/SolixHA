"""Unit tests for provider-agnostic price adapter and solar/weather fallback adapter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.solix_optimizer.const import (
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
    PRICING_MODE_SEPARATE_ALL_IN,
    PRICING_MODE_SPOT_FORMULA,
)
from custom_components.solix_optimizer.price_adapter import (
    TariffConfig,
    build_price_slots,
    compute_effective_prices,
    convert_nordpool_service_response,
)
from custom_components.solix_optimizer.solar_adapter import (
    apply_live_solar_nowcast,
    build_solar_forecast,
    estimate_solar_from_weather,
    solar_elevation_deg,
)


def test_generic_15min_and_nordpool_and_zonneplan_parsing() -> None:
    """Auto-detects generic 15-min, Nord Pool, ENTSO-E, and Zonneplan schemas."""
    # 1. Generic 15-min prices list
    generic_attrs = {
        "prices": [
            {"from": "2026-06-15T12:00:00+02:00", "till": "2026-06-15T12:15:00+02:00", "price": 0.22},
            {"from": "2026-06-15T12:15:00+02:00", "till": "2026-06-15T12:30:00+02:00", "price": 0.24},
        ]
    }
    slots_f = build_price_slots(generic_attrs)
    assert len(slots_f) == 2
    assert slots_f[0].duration_hours == pytest.approx(0.25)
    assert slots_f[0].buy_price == pytest.approx(0.22)

    # 2. Nord Pool raw_today + raw_tomorrow
    np_attrs = {
        "raw_today": [
            {"start": "2026-06-15T23:00:00+02:00", "end": "2026-06-16T00:00:00+02:00", "value": 0.19}
        ],
        "raw_tomorrow": [
            {"start": "2026-06-16T00:00:00+02:00", "end": "2026-06-16T01:00:00+02:00", "value": 0.15}
        ],
    }
    slots_np = build_price_slots(np_attrs)
    assert len(slots_np) == 2
    assert slots_np[0].duration_hours == pytest.approx(1.0)
    assert slots_np[1].buy_price == pytest.approx(0.15)

    # 3. Zonneplan forecast with 1e-7 EUR scaling
    zp_attrs = {
        "forecast": [
            {"datetime": "2026-06-15T14:00:00+02:00", "electricity_price": 2800000},
            {"datetime": "2026-06-15T15:00:00+02:00", "electricity_price": 3100000},
        ]
    }
    slots_zp = build_price_slots(zp_attrs)
    assert len(slots_zp) == 2
    assert slots_zp[0].buy_price == pytest.approx(0.28)
    assert slots_zp[1].buy_price == pytest.approx(0.31)


def test_official_ha_core_nordpool_service_response_mwh_to_kwh() -> None:
    """Converts official HA Core nordpool.get_prices_for_date (EUR/MWh) to EUR/kWh + spot formula."""
    today_resp = {
        "NL": [
            {"start": "2026-06-15T12:00:00+00:00", "end": "2026-06-15T12:15:00+00:00", "price": 100.0},
            {"start": "2026-06-15T12:15:00+00:00", "end": "2026-06-15T12:30:00+00:00", "price": -50.0},
        ]
    }
    tomorrow_resp = {
        "NL": [
            {"start": "2026-06-16T00:00:00+00:00", "end": "2026-06-16T00:15:00+00:00", "price": 80.0},
        ]
    }
    attrs = convert_nordpool_service_response(today_resp, tomorrow_resp)
    tariff = TariffConfig(
        pricing_mode=PRICING_MODE_SPOT_FORMULA,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.015,
        sell_fee_ex_vat=0.015,
        apply_vat_to_sell=True,
        saldering_enabled=True,
    )
    slots = build_price_slots(attrs, tariff=tariff)
    assert len(slots) == 3
    # 100 EUR/MWh = 0.10 EUR/kWh -> buy = (0.10 + 0.015 + 0.10) * 1.21 = 0.26015
    assert slots[0].buy_price == pytest.approx((0.10 + 0.015 + 0.10) * 1.21)
    assert slots[0].sell_price == pytest.approx((0.10 - 0.015 + 0.10) * 1.21)
    # Negative spot: -50 EUR/MWh = -0.05 EUR/kWh
    assert slots[1].buy_price == pytest.approx((-0.05 + 0.015 + 0.10) * 1.21)


def test_energy_provider_fees_eb_vat_and_saldering_modes() -> None:
    """Verifies buy/sell fees, 21% BTW, energiebelasting, and saldering vs non-saldering."""
    # Mode 1: Spot formula with saldering ON
    cfg_spot_sald = TariffConfig(
        pricing_mode=PRICING_MODE_SPOT_FORMULA,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.02,
        sell_fee_ex_vat=0.02,
        apply_vat_to_sell=True,
        saldering_enabled=True,
    )
    buy, sell = compute_effective_prices(0.10, None, cfg_spot_sald)
    assert buy == pytest.approx((0.10 + 0.02 + 0.10) * 1.21)  # 0.2662
    assert sell == pytest.approx((0.10 - 0.02) * 1.21 + 0.10 * 1.21)  # 0.2178

    # Mode 2: Spot formula with saldering OFF (post-saldering)
    cfg_spot_nosald = TariffConfig(
        pricing_mode=PRICING_MODE_SPOT_FORMULA,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.02,
        sell_fee_ex_vat=0.02,
        apply_vat_to_sell=True,
        saldering_enabled=False,
    )
    buy2, sell2 = compute_effective_prices(0.10, None, cfg_spot_nosald)
    assert buy2 == pytest.approx(0.2662)
    assert sell2 == pytest.approx((0.10 - 0.02) * 1.21)  # 0.0968 (no EB refund)

    # Mode 3: Separate all-in buy & sell sensors with extra sell fee
    cfg_sep = TariffConfig(
        pricing_mode=PRICING_MODE_SEPARATE_ALL_IN,
        sell_sensor_is_ex_vat=False,
        sell_sensor_extra_fee=0.01,
    )
    buy3, sell3 = compute_effective_prices(0.30, 0.22, cfg_sep)
    assert buy3 == pytest.approx(0.30)
    assert sell3 == pytest.approx(0.21)

    # Mode 4: Derived sell from all-in buy sensor matches spot formula
    cfg_derived = TariffConfig(
        pricing_mode=PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.02,
        sell_fee_ex_vat=0.02,
        apply_vat_to_sell=True,
        saldering_enabled=True,
    )
    buy4, sell4 = compute_effective_prices(0.2662, None, cfg_derived)
    assert buy4 == pytest.approx(0.2662)
    assert sell4 == pytest.approx(0.2178, abs=1e-5)

    # Mode 5: Derived sell matches spot formula even when apply_vat_to_sell=False with saldering ON
    cfg_spot_novat = TariffConfig(
        pricing_mode=PRICING_MODE_SPOT_FORMULA,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.02,
        sell_fee_ex_vat=0.02,
        apply_vat_to_sell=False,
        saldering_enabled=True,
    )
    cfg_derived_novat = TariffConfig(
        pricing_mode=PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
        vat_rate=0.21,
        energy_tax_ex_vat=0.10,
        buy_fee_ex_vat=0.02,
        sell_fee_ex_vat=0.02,
        apply_vat_to_sell=False,
        saldering_enabled=True,
    )
    b_spot, s_spot = compute_effective_prices(0.10, None, cfg_spot_novat)
    b_der, s_der = compute_effective_prices(b_spot, None, cfg_derived_novat)
    assert b_der == pytest.approx(b_spot, abs=1e-6)
    assert s_der == pytest.approx(s_spot, abs=1e-6)


def test_solar_forecast_primary_and_weather_fallback() -> None:
    """Tests Forecast.Solar alignment and weather.* cloud-cover + sun-elevation fallback."""
    t0 = datetime(2026, 6, 21, 10, 0, tzinfo=UTC)  # Summer solstice midday in NL
    intervals = [
        (t0 + timedelta(hours=h), t0 + timedelta(hours=h + 1)) for h in range(4)
    ]

    # Primary: Forecast.Solar watts dict
    fs_attrs = {
        "watts": {
            "2026-06-21T10:00:00+00:00": 2000,
            "2026-06-21T12:00:00+00:00": 3200,
            "2026-06-21T14:00:00+00:00": 2400,
        }
    }
    primary = build_solar_forecast(intervals, solar_attributes=fs_attrs)
    assert len(primary) == 4
    assert primary[0] > 2000.0
    assert primary[1] > 2800.0

    # Fallback: HA weather.* hourly cloud_coverage (sunny vs overcast)
    sunny_wx = [{"datetime": (t0 + timedelta(hours=h)).isoformat(), "cloud_coverage": 5} for h in range(4)]
    cloudy_wx = [{"datetime": (t0 + timedelta(hours=h)).isoformat(), "cloud_coverage": 95} for h in range(4)]

    sunny_est = estimate_solar_from_weather(intervals, sunny_wx, 51.9, 4.5, pv_peak_kwp=4.0)
    cloudy_est = estimate_solar_from_weather(intervals, cloudy_wx, 51.9, 4.5, pv_peak_kwp=4.0)

    assert all(s > c * 2.0 for s, c in zip(sunny_est, cloudy_est, strict=True))
    assert max(sunny_est) > 2000.0

    # Nighttime in NL -> elevation < 0 -> 0 W
    night_dt = datetime(2026, 6, 21, 1, 0, tzinfo=UTC)
    assert solar_elevation_deg(night_dt, 51.9, 4.5) < 0.0
    night_est = estimate_solar_from_weather(
        [(night_dt, night_dt + timedelta(hours=1))], sunny_wx, 51.9, 4.5, pv_peak_kwp=4.0
    )
    assert night_est == [0.0]

    # Winter noon in the Netherlands: south-facing 35° roof outperforms flat (0°) and north-facing (0° az)
    winter_noon = datetime(2026, 12, 23, 11, 30, tzinfo=UTC)
    w_iv = [(winter_noon, winter_noon + timedelta(hours=1))]
    w_wx = [{"datetime": winter_noon.isoformat(), "cloud_coverage": 10}]
    south_35 = estimate_solar_from_weather(w_iv, w_wx, 51.9, 4.5, 3.8, pv_tilt_deg=35, pv_azimuth_deg=180)[0]
    flat_0 = estimate_solar_from_weather(w_iv, w_wx, 51.9, 4.5, 3.8, pv_tilt_deg=0, pv_azimuth_deg=180)[0]
    north_35 = estimate_solar_from_weather(w_iv, w_wx, 51.9, 4.5, 3.8, pv_tilt_deg=35, pv_azimuth_deg=0)[0]
    assert south_35 > flat_0 * 1.8
    assert south_35 > north_35 * 3.0


def test_live_solar_nowcast_captures_unforecasted_sunshine() -> None:
    """When forecast predicts clouds (100 W) but live P1 exports 1,800 W, current slot captures it."""
    now = datetime(2026, 6, 21, 12, 0, tzinfo=UTC)
    intervals = [
        (now + timedelta(minutes=15 * i), now + timedelta(minutes=15 * (i + 1)))
        for i in range(12)
    ]
    cloudy_forecast = [100.0] * 12

    updated = apply_live_solar_nowcast(
        solar_forecast_w=cloudy_forecast,
        slot_intervals=intervals,
        now=now,
        current_pv_w=1800.0,
        unforecasted_p1_export_w=1650.0,
    )
    # Active slot immediately reflects live 1,800 W sunshine
    assert updated[0] == pytest.approx(1800.0)
    # Next slot is blended upward, decaying smoothly back to forecast by 1.5h+
    assert 500.0 < updated[1] < 1800.0
    assert updated[6] == pytest.approx(100.0)


def test_stale_primary_solar_forecast_triggers_weather_fallback() -> None:
    """Stale Forecast.Solar data from days ago returns None so weather.* fallback kicks in."""
    from custom_components.solix_optimizer.solar_adapter import align_solar_forecast

    t0 = datetime(2026, 12, 27, 11, 0, tzinfo=UTC)
    intervals = [(t0 + timedelta(hours=h), t0 + timedelta(hours=h + 1)) for h in range(3)]
    stale_attrs = {
        "watts": {
            "2026-12-22T11:00:00+00:00": 900,
            "2026-12-22T12:00:00+00:00": 1100,
        }
    }
    assert align_solar_forecast(intervals, stale_attrs) is None

    sunny_wx = [
        {"datetime": (t0 + timedelta(hours=h)).isoformat(), "cloud_coverage": 10}
        for h in range(3)
    ]
    fallback = build_solar_forecast(
        slot_intervals=intervals,
        solar_attributes=stale_attrs,
        weather_forecasts=sunny_wx,
        latitude=52.0,
        longitude=5.0,
        pv_peak_kwp=4.0,
        pv_tilt_deg=35.0,
        pv_azimuth_deg=180.0,
    )
    assert max(fallback) > 500.0


def test_forecast_solar_wh_hours_alignment_and_outage_fallback() -> None:
    """HA Core Forecast.Solar `wh_hours` dict aligns cleanly onto 15-min slots; empty/outage falls back to weather."""
    from custom_components.solix_optimizer.solar_adapter import align_solar_forecast

    t0 = datetime(2027, 1, 2, 11, 0, tzinfo=UTC)
    intervals = [
        (t0 + timedelta(minutes=15 * i), t0 + timedelta(minutes=15 * (i + 1)))
        for i in range(8)
    ]
    wh_hours_attrs = {
        "wh_hours": {
            "2027-01-02T11:00:00+00:00": 800,
            "2027-01-02T12:00:00+00:00": 1200,
            "2027-01-02T13:00:00+00:00": 900,
        }
    }
    aligned = align_solar_forecast(intervals, wh_hours_attrs)
    assert aligned is not None
    assert len(aligned) == 8
    assert aligned[0] == pytest.approx(850.0, abs=100.0)
    assert max(aligned) >= 1100.0

    # Outage (empty wh_hours) returns None -> build_solar_forecast falls back to weather.*
    assert align_solar_forecast(intervals, {"wh_hours": {}}) is None
    sunny_wx = [
        {"datetime": (t0 + timedelta(hours=h)).isoformat(), "cloud_coverage": 20}
        for h in range(3)
    ]
    fallback = build_solar_forecast(
        slot_intervals=intervals,
        solar_attributes={"wh_hours": {}},
        weather_forecasts=sunny_wx,
        latitude=52.09,
        longitude=5.12,
        pv_peak_kwp=4.0,
        pv_tilt_deg=35.0,
        pv_azimuth_deg=180.0,
    )
    assert max(fallback) > 300.0
