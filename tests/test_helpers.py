"""Direct unit tests for extracted pure-Python helper modules."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.solix_optimizer.chart_history import (
    apply_exclusive_day_flag_update,
    chart_day_label_for_offset,
    chart_day_offset_for_label,
    clamp_chart_day_offset,
    combine_chart_schedule,
    compute_chart_day_totals,
    step_chart_day_offset_value,
    valid_chart_day_offsets,
)
from custom_components.solix_optimizer.config_factory import (
    build_active_modifiers,
    build_battery_config,
    build_cold_derating_config,
    build_tariff_config,
)
from custom_components.solix_optimizer.forecaster import HabitForecaster
from custom_components.solix_optimizer.models import (
    BatteryConfig,
    ColdDeratingConfig,
    LoadBreakdown,
    OptimizationResult,
    PriceSlot,
    ScheduleSlot,
)
from custom_components.solix_optimizer.optimization_pipeline import solve_battery_schedule
from custom_components.solix_optimizer.status_presenter import build_status_note
from custom_components.solix_optimizer.telemetry import (
    average_load_breakdowns,
    should_publish_reconstructed_load,
    should_trigger_solar_surplus_capture,
    to_watts,
)


def test_config_factory_defaults_and_modifier_precedence() -> None:
    """Factories apply defaults cleanly and Vacation Mode overrides daily toggles."""
    batt = build_battery_config({})
    assert batt.capacity_kwh > 0
    assert batt.hard_max_power_w == batt.connection_groups * batt.max_power_per_unit_w

    cold = build_cold_derating_config({})
    assert cold.start_temp_c > 0

    tariff = build_tariff_config({})
    assert tariff.vat_rate == pytest.approx(0.21)

    vac_mods = build_active_modifiers(
        {"vacation_baseload_w": 180.0},
        vacation_mode=True,
        no_cooking_tonight=True,
        away_today=True,
        home_all_day=True,
        home_all_day_until=date(2026, 12, 28),
    )
    assert len(vac_mods) == 1
    assert vac_mods[0].name == "vacation_mode"
    assert vac_mods[0].override_w == 180.0

    cook_mods = build_active_modifiers(
        {"vacation_baseload_w": 250.0, "no_cooking_reduction_w": 900.0},
        vacation_mode=False,
        no_cooking_tonight=True,
        away_today=False,
        home_all_day=False,
        home_all_day_until=None,
    )
    assert len(cook_mods) == 1
    assert cook_mods[0].min_load_w == 250.0


def test_chart_history_navigation_and_exclusive_flags() -> None:
    """Day browser labels, clamping, stepping, and mutually-exclusive flags behave cleanly."""
    assert chart_day_label_for_offset(1) == "Tomorrow"
    assert chart_day_label_for_offset(0) == "Today"
    assert chart_day_label_for_offset(-1) == "Yesterday"
    assert chart_day_label_for_offset(-3) == "3 days ago"
    assert chart_day_offset_for_label("3 days ago") == -3

    today = date(2026, 12, 27)
    hist = {
        "2026-12-26": {"2026-12-26T00:00:00+00:00": {"start": "2026-12-26T00:00:00+00:00"}},
        "2026-12-24": {"2026-12-24T00:00:00+00:00": {"start": "2026-12-24T00:00:00+00:00"}},
    }
    valid = valid_chart_day_offsets(hist, today)
    assert valid == [1, 0, -1, -3]
    assert clamp_chart_day_offset(-2, valid) == -1
    assert step_chart_day_offset_value(-1, -1, valid) == -3
    assert step_chart_day_offset_value(-3, 1, valid) == -1

    flags, changed = apply_exclusive_day_flag_update(
        {"away": False, "no_cooking": True, "home_all_day": False},
        away=True,
    )
    assert changed is True
    assert flags == {"away": True, "no_cooking": False, "home_all_day": False}

    combined_past = combine_chart_schedule(hist, [], -1, today)
    assert len(combined_past) == 1
    assert combined_past[0]["start"] == "2026-12-26T00:00:00+00:00"

    totals = compute_chart_day_totals(
        [
            {
                "start": "2026-12-27T03:00:00+00:00",
                "end": "2026-12-27T03:15:00+00:00",
                "solar_charge_w": 400,
                "grid_charge_w": 2000,
                "self_consumption_w": 0,
                "export_w": 0,
                "grid_import_w": 2400,
            },
            {
                "start": "2026-12-27T18:00:00+00:00",
                "end": "2026-12-27T18:30:00+00:00",  # 30-min slot (0.5 h)
                "solar_charge_w": 0,
                "grid_charge_w": 0,
                "self_consumption_w": -600,
                "export_w": -2000,
                "grid_import_w": 0,
            },
            {
                "start": "2026-12-28T03:00:00+00:00",  # Different date -> ignored
                "solar_charge_w": 1000,
                "grid_charge_w": 3000,
                "self_consumption_w": -500,
                "export_w": -500,
                "grid_import_w": 3000,
            },
        ],
        target_date=today,
    )
    assert totals == {
        "solar_kwh": 0.1,
        "charge_kwh": 0.6,
        "solar_charge_kwh": 0.1,
        "grid_charge_kwh": 0.5,
        "self_consumption_kwh": 0.3,
        "export_kwh": 1.0,
        "grid_import_kwh": 0.6,
    }

    # Explicit solar_w, charge_w, and grid_export_w capture full PV production, solar battery charging, and solar export
    totals_full_pv = compute_chart_day_totals(
        [
            {
                "start": "2026-12-27T12:00:00+00:00",
                "end": "2026-12-27T12:15:00+00:00",
                "solar_w": 1860,
                "charge_w": 600,
                "solar_charge_w": 600,
                "grid_charge_w": 0,
                "self_consumption_w": 0,
                "export_w": 0,
                "grid_export_w": -840,
                "grid_import_w": 0,
            }
        ],
        target_date=today,
    )
    assert totals_full_pv["solar_kwh"] == 0.47
    assert totals_full_pv["charge_kwh"] == 0.15
    assert totals_full_pv["export_kwh"] == 0.21


def test_read_live_soc_pct_holds_fallback_during_unavailable_outage() -> None:
    """When cloud SoC sensors go unavailable, fallback holds last known SoC instead of 50%."""
    from types import SimpleNamespace

    from custom_components.solix_optimizer.const import CONF_BATTERY_SOC_ENTITIES
    from custom_components.solix_optimizer.telemetry import (
        read_current_soc_pct,
        read_live_soc_pct,
    )

    states: dict[str, object] = {"sensor.batt_soc": SimpleNamespace(state="68.5")}
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: states.get(eid)))
    cfg = {CONF_BATTERY_SOC_ENTITIES: ["sensor.batt_soc"]}

    live = read_live_soc_pct(hass, cfg)
    assert live == 68.5

    # Cloud/internet outage: sensor drops to unavailable
    states["sensor.batt_soc"] = SimpleNamespace(state="unavailable")
    assert read_live_soc_pct(hass, cfg) is None
    assert read_current_soc_pct(hass, cfg, fallback_soc_pct=live) == 68.5
    # Cold boot with no prior reading still falls back safely to 50.0%
    assert read_current_soc_pct(hass, cfg) == 50.0


def test_status_presenter_formats_actions_and_cold_derating_badge() -> None:
    """Status presenter formats charging, cold derating, and active override badges."""
    now = datetime(2026, 12, 27, 3, 0, tzinfo=UTC)
    slot = ScheduleSlot(
        start=now,
        end=now + timedelta(minutes=15),
        buy_price=0.12,
        sell_price=0.05,
        load_forecast_w=400.0,
        solar_forecast_w=0.0,
        charge_w=1500.0,
        discharge_w=0.0,
        battery_to_home_w=0.0,
        battery_to_grid_w=0.0,
        grid_import_w=1900.0,
        grid_export_w=0.0,
        soc_start_pct=20.0,
        soc_end_pct=25.0,
        action="charge",
        slot_cost_eur=0.06,
        baseline_cost_eur=0.01,
    )
    res = OptimizationResult(
        slots=[slot],
        total_cost_eur=0.06,
        baseline_cost_eur=0.01,
        expected_savings_eur=-0.05,
        terminal_soc_pct=25.0,
        terminal_price_eur_kwh=0.12,
        solve_time_ms=1.2,
    )
    note = build_status_note(
        res,
        soc_pct=20.0,
        battery=BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0),
        cold_cfg=ColdDeratingConfig(start_temp_c=10.0),
        temp_c=4.0,
        vacation_mode=False,
        no_cooking_tonight=False,
        away_today=False,
        home_all_day=True,
        home_all_day_until=date(2026, 12, 28),
        home_all_day_scale=1.3,
        today=date(2026, 12, 27),
    )
    assert "Charging from cheap grid power" in note
    assert "Home All Day" in note
    assert "active today & tomorrow" in note
    assert "Cold-weather derating active" in note


def test_telemetry_helpers_and_cold_safe_dispatch_pipeline() -> None:
    """Telemetry helpers enforce SD-card throttles, and cold solve sends un-derated ceiling."""
    assert to_watts("1.5", "kW") == 1500.0
    assert to_watts("bad", "W") is None

    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    assert should_publish_reconstructed_load(500.0, None, None, t0) is True
    assert should_publish_reconstructed_load(510.0, 500.0, t0, t0 + timedelta(minutes=10)) is False
    assert should_publish_reconstructed_load(550.0, 500.0, t0, t0 + timedelta(minutes=2)) is False
    assert should_publish_reconstructed_load(550.0, 500.0, t0, t0 + timedelta(minutes=6)) is True

    bd = average_load_breakdowns(
        [
            LoadBreakdown(
                p1_net_w=-400.0,
                pv_w=800.0,
                battery_charge_w=0.0,
                battery_discharge_w=0.0,
                battery_net_w=0.0,
                reconstructed_load_w=400.0,
                pv_included_in_balance=True,
            ),
            LoadBreakdown(
                p1_net_w=-600.0,
                pv_w=1000.0,
                battery_charge_w=0.0,
                battery_discharge_w=0.0,
                battery_net_w=0.0,
                reconstructed_load_w=400.0,
                pv_included_in_balance=True,
            ),
        ],
        pv_coupling_mode="ac_coupled",
    )
    assert bd.p1_net_w == -500.0
    assert (
        should_trigger_solar_surplus_capture(
            current_action="idle",
            breakdown=bd,
            soc_pct=50.0,
            max_soc_pct=100.0,
            last_trigger_at=None,
            now=t0,
        )
        is True
    )

    # Cold-weather solve: LP plans with derated charge speed, but dispatch_slot gets full un-derated ceiling
    slots = [
        PriceSlot(
            start=t0 + timedelta(minutes=15 * i),
            end=t0 + timedelta(minutes=15 * (i + 1)),
            buy_price=0.05 if i < 4 else 0.45,
            sell_price=0.04 if i < 4 else 0.40,
        )
        for i in range(8)
    ]
    batt = BatteryConfig(
        capacity_kwh=7.0,
        max_charge_power_w=3000.0,
        max_discharge_power_w=3000.0,
        degradation_cost_eur_kwh=0.03,
        min_profit_margin_eur_kwh=0.01,
    )
    solved = solve_battery_schedule(
        batt,
        {},
        forecaster=HabitForecaster(),
        price_slots=slots,
        solar_forecast_w=[0.0] * len(slots),
        latest_breakdown=None,
        active_modifiers=[],
        soc_pct=20.0,
        temp_c=0.0,  # Cold! LP charge derated well below 3000 W
        vacation_mode=False,
        now=t0,
    )
    assert solved.result.current_slot is not None
    assert solved.result.current_slot.action == "charge"
    assert solved.result.current_slot.charge_w < 3000.0
    assert solved.dispatch_slot is not None
    assert solved.dispatch_slot.charge_w == pytest.approx(3000.0)


def test_forecaster_lazy_reexports_match_backfill_module() -> None:
    """Backward-compatible backfill re-exports on forecaster resolve identically."""
    from custom_components.solix_optimizer import backfill, forecaster

    assert forecaster.BackfillSensorConfig is backfill.BackfillSensorConfig
    assert forecaster.ChartHistoryBackfillConfig is backfill.ChartHistoryBackfillConfig
    assert forecaster.merge_chart_history_slots is backfill.merge_chart_history_slots


def test_compute_chart_day_average_prices_separates_today_and_tomorrow() -> None:
    """Average buy/sell prices are computed per target local date (not combined horizon)."""
    from datetime import timezone

    from custom_components.solix_optimizer.chart_history import (
        compute_chart_day_average_prices,
    )

    cet = timezone(timedelta(hours=1))
    schedule = [
        # Today (Dec 28 CET): 2 slots -> avg buy 0.20, avg sell 0.05
        {
            "start": "2026-12-28T10:00:00+01:00",
            "end": "2026-12-28T10:15:00+01:00",
            "buy_price": 0.15,
            "sell_price": 0.02,
        },
        {
            "start": "2026-12-28T18:00:00+01:00",
            "end": "2026-12-28T18:15:00+01:00",
            "buy_price": 0.25,
            "sell_price": 0.08,
        },
        # Tomorrow (Dec 29 CET) stored in UTC (23:00 UTC Dec 28 = 00:00 CET Dec 29!)
        {
            "start": "2026-12-28T23:00:00+00:00",
            "end": "2026-12-28T23:15:00+00:00",
            "buy_price": 0.30,
            "sell_price": 0.12,
        },
        {
            "start": "2026-12-29T12:00:00+00:00",
            "end": "2026-12-29T12:15:00+00:00",
            "buy_price": 0.40,
            "sell_price": 0.20,
        },
    ]

    def _as_cet(dt: datetime) -> datetime:
        return dt.astimezone(cet)

    today_buy, today_sell = compute_chart_day_average_prices(
        schedule, date(2026, 12, 28), as_local_fn=_as_cet
    )
    tomorrow_buy, tomorrow_sell = compute_chart_day_average_prices(
        schedule, date(2026, 12, 29), as_local_fn=_as_cet
    )

    assert today_buy == pytest.approx(0.20)
    assert today_sell == pytest.approx(0.05)
    assert tomorrow_buy == pytest.approx(0.35)
    assert tomorrow_sell == pytest.approx(0.16)
    assert today_buy != tomorrow_buy
    assert today_sell != tomorrow_sell


def test_compute_chart_day_totals_before_dt_splits_so_far_and_projected() -> None:
    """`before_dt` excludes upcoming planned slots so Today's Daily Totals reflect elapsed slots only."""
    from datetime import timezone

    from custom_components.solix_optimizer.chart_history import compute_chart_day_totals

    cet = timezone(timedelta(hours=1))
    schedule = [
        # Elapsed 06:00 slot (grid charge 2000 W for 1h = 2.0 kWh)
        {
            "start": "2027-01-01T06:00:00+01:00",
            "end": "2027-01-01T07:00:00+01:00",
            "solar_charge_w": 0,
            "grid_charge_w": 2000,
            "self_consumption_w": 0,
            "export_w": 0,
            "grid_import_w": 2200,
        },
        # Future 12:00 slot (planned solar charge 800 W for 1h = 0.8 kWh)
        {
            "start": "2027-01-01T12:00:00+01:00",
            "end": "2027-01-01T13:00:00+01:00",
            "solar_charge_w": 800,
            "grid_charge_w": 0,
            "self_consumption_w": -400,
            "export_w": 0,
            "grid_import_w": 0,
        },
    ]

    def _as_cet(dt: datetime) -> datetime:
        return dt.astimezone(cet)

    cutoff = datetime(2027, 1, 1, 9, 15, tzinfo=cet)
    so_far = compute_chart_day_totals(
        schedule, date(2027, 1, 1), as_local_fn=_as_cet, before_dt=cutoff
    )
    projected = compute_chart_day_totals(
        schedule, date(2027, 1, 1), as_local_fn=_as_cet
    )

    assert so_far["solar_charge_kwh"] == pytest.approx(0.0)
    assert so_far["grid_charge_kwh"] == pytest.approx(2.0)
    assert so_far["self_consumption_kwh"] == pytest.approx(0.0)
    assert projected["solar_charge_kwh"] == pytest.approx(0.8)
    assert projected["grid_charge_kwh"] == pytest.approx(2.0)
    assert projected["self_consumption_kwh"] == pytest.approx(0.4)


def test_coordinator_samples_live_telemetry_on_update() -> None:
    """Coordinator samples live telemetry and populates latest_breakdown correctly."""
    import importlib
    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")
    from custom_components.solix_optimizer.const import (
        CONF_BATTERY_POWER_ENTITIES,
        CONF_P1_NET_POWER_ENTITY,
    )

    entry = type(
        "DummyEntry",
        (),
        {
            "entry_id": "test_id",
            "data": {
                CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
                CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_power"],
            },
            "options": {},
        },
    )()

    states = {
        "sensor.p1_net": type("State", (), {"state": "2200", "attributes": {"unit_of_measurement": "W"}})(),
        "sensor.batt_power": type("State", (), {"state": "0", "attributes": {"unit_of_measurement": "W"}})(),
    }
    hass = type(
        "DummyHass",
        (),
        {"states": type("States", (), {"get": lambda self, k: states.get(k)})()},
    )()

    coord = coord_mod.SolixOptimizerCoordinator(hass=hass, entry=entry)
    assert coord.latest_breakdown is None

    bd = coord._sample_load_breakdown()
    assert bd is not None
    assert bd.reconstructed_load_w == pytest.approx(2200.0)
    assert bd.p1_net_w == pytest.approx(2200.0)

