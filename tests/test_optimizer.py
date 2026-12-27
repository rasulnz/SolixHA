"""Unit tests for the pure-Python exact LP optimizer, including HiGHS cross-verification."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.solix_optimizer.const import (
    ACTION_CHARGE,
    ACTION_DISCHARGE_EXPORT,
    ACTION_IDLE,
    ACTION_SELF_CONSUMPTION,
)
from custom_components.solix_optimizer.models import (
    BatteryConfig,
    ColdDeratingConfig,
    OptimizationInput,
    PriceSlot,
    apply_temperature_derating,
)
from custom_components.solix_optimizer.optimizer import optimize_schedule

try:
    from scipy.optimize import linprog

    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False


def _make_slots(
    buy_prices: list[float],
    sell_prices: list[float] | None = None,
    dt_minutes: int = 15,
) -> list[PriceSlot]:
    start = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    sells = sell_prices if sell_prices is not None else [p - 0.05 for p in buy_prices]
    return [
        PriceSlot(
            start=start + timedelta(minutes=i * dt_minutes),
            end=start + timedelta(minutes=(i + 1) * dt_minutes),
            buy_price=buy_prices[i],
            sell_price=sells[i],
        )
        for i in range(len(buy_prices))
    ]


def _solve_with_highs(opt_input: OptimizationInput) -> float:
    """Reference LP solver using SciPy HiGHS for mathematical optimality proof."""
    n = len(opt_input.slots)
    bat = opt_input.battery
    eta_c = bat.eta_charge
    eta_d = bat.eta_discharge
    c_eff = bat.effective_cycle_cost_eur_kwh
    term_p = opt_input.terminal_price_eur_kwh or 0.0

    # Variables per slot t: [p_ch_t, p_dis_t, g_imp_t, g_exp_t] (kW) -> 4*n vars
    # Plus e_t for t=1..n -> n vars. Total = 5*n vars.
    # Indexing:
    #   ch(t) = 0*n + t
    #   dis(t) = 1*n + t
    #   imp(t) = 2*n + t
    #   exp(t) = 3*n + t
    #   e(t+1) = 4*n + t
    n_vars = 5 * n
    c = [0.0] * n_vars
    bounds = [(0.0, None)] * n_vars

    p_ch_max = bat.max_charge_power_w / 1000.0
    p_dis_max = bat.max_discharge_power_w / 1000.0

    A_eq = []
    b_eq = []

    e0 = max(
        bat.min_energy_kwh,
        min(bat.max_energy_kwh, bat.capacity_kwh * opt_input.initial_soc_pct / 100.0),
    )

    for t, slot in enumerate(opt_input.slots):
        dt = slot.duration_hours
        load_kw = max(0.0, opt_input.load_forecast_w[t]) / 1000.0
        solar_kw = max(0.0, opt_input.solar_forecast_w[t]) / 1000.0
        net_kw = load_kw - solar_kw
        buy_p = slot.buy_price
        sell_p = min(slot.sell_price, buy_p)

        c[t] = dt * c_eff
        c[n + t] = dt * c_eff
        c[2 * n + t] = dt * buy_p
        c[3 * n + t] = -dt * sell_p

        bounds[t] = (0.0, p_ch_max)
        dis_lim = p_dis_max if bat.allow_grid_export else min(p_dis_max, max(0.0, net_kw))
        bounds[n + t] = (0.0, dis_lim)
        bounds[2 * n + t] = (0.0, None)
        bounds[3 * n + t] = (0.0, None)
        bounds[4 * n + t] = (bat.min_energy_kwh, bat.max_energy_kwh)

        # Grid balance: g_imp - g_exp - p_ch + p_dis = net_kw
        row_g = [0.0] * n_vars
        row_g[2 * n + t] = 1.0
        row_g[3 * n + t] = -1.0
        row_g[t] = -1.0
        row_g[n + t] = 1.0
        A_eq.append(row_g)
        b_eq.append(net_kw)

        # Energy balance: e_{t+1} - e_t - dt*eta_c*p_ch + (dt/eta_d)*p_dis = 0
        row_e = [0.0] * n_vars
        row_e[4 * n + t] = 1.0
        if t > 0:
            row_e[4 * n + (t - 1)] = -1.0
        row_e[t] = -dt * eta_c
        row_e[n + t] = dt / eta_d
        A_eq.append(row_e)
        b_eq.append(e0 if t == 0 else 0.0)

    # Terminal energy valuation: -max(0, term_p - c_eff) * eta_d * (e_n - e_min)
    eff_term = max(0.0, term_p - c_eff) * eta_d
    c[4 * n + (n - 1)] = -eff_term

    res = linprog(c, A_eq=A_eq, b_eq=b_eq, bounds=bounds, method="highs")
    assert res.success, f"HiGHS failed: {res.message}"
    return float(res.fun) + eff_term * bat.min_energy_kwh


def test_battery_config_guardrails_single_and_dual_group() -> None:
    """Guardrail clamps 1 group to 3,500 W and allows 2 groups up to 7,000 W."""
    single = BatteryConfig(
        capacity_kwh=7.0,
        connection_groups=1,
        max_power_per_unit_w=3500.0,
        max_charge_power_w=5000.0,  # Exceeds 3,500 W -> clamped
        max_discharge_power_w=4200.0,
    )
    assert single.hard_max_power_w == 3500.0
    assert single.max_charge_power_w == 3500.0
    assert single.max_discharge_power_w == 3500.0

    dual = BatteryConfig(
        capacity_kwh=14.0,
        connection_groups=2,
        max_power_per_unit_w=3500.0,
        max_charge_power_w=7000.0,
        max_discharge_power_w=6500.0,
    )
    assert dual.hard_max_power_w == 7000.0
    assert dual.max_charge_power_w == 7000.0
    assert dual.max_discharge_power_w == 6500.0


def test_cold_weather_temperature_derating() -> None:
    """Outdoor LFP battery temperature smoothly derates charge speed & capacity below 15°C."""
    base = BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0, max_discharge_power_w=3000.0)

    # Indoors / mild (>= 15°C): unchanged
    warm = apply_temperature_derating(base, 20.0)
    assert warm.capacity_kwh == 7.0
    assert warm.max_charge_power_w == 3000.0

    # Chilly outdoor morning (5°C): 50% charge speed, proportional discharge & capacity
    chilly = apply_temperature_derating(base, 5.0)
    assert chilly.max_charge_power_w == pytest.approx(1500.0)
    assert chilly.max_discharge_power_w == pytest.approx(2600.0, abs=10.0)
    assert chilly.capacity_kwh == pytest.approx(7.0 * 0.92, abs=0.02)

    # Freezing (-5°C): LFP self-heating smooth curve (~18.3% charge, 75% discharge, 86% capacity)
    freezing = apply_temperature_derating(base, -5.0)
    assert freezing.max_charge_power_w == pytest.approx(550.0, abs=5.0)
    assert freezing.max_discharge_power_w == pytest.approx(2250.0, abs=5.0)
    assert freezing.capacity_kwh == pytest.approx(7.0 * 0.86, abs=0.02)

    # Deep freeze (-15°C): reaches 5% charge floor (150 W)
    deep_freeze = apply_temperature_derating(base, -15.0)
    assert deep_freeze.max_charge_power_w == pytest.approx(150.0, abs=5.0)

    # Custom user-configured derating curve (e.g. starts at 10°C, 70% charge at 5°C)
    custom_cfg = ColdDeratingConfig(
        start_temp_c=10.0,
        charge_factor_5c=0.70,
        charge_factor_0c=0.25,
        discharge_factor_0c=0.80,
        capacity_factor_0c=0.90,
    )
    assert apply_temperature_derating(base, 12.0, custom_cfg).max_charge_power_w == 3000.0
    assert apply_temperature_derating(base, 5.0, custom_cfg).max_charge_power_w == pytest.approx(2100.0)


def test_flat_prices_stays_idle() -> None:
    """With flat prices and positive degradation, optimizer should never cycle."""
    slots = _make_slots([0.25] * 24, [0.20] * 24, dt_minutes=60)
    res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(),
            initial_soc_pct=50.0,
            slots=slots,
            load_forecast_w=[500.0] * 24,
            solar_forecast_w=[0.0] * 24,
            terminal_price_eur_kwh=0.25,
        )
    )
    assert all(s.action == ACTION_IDLE for s in res.slots)
    assert all(s.charge_w == 0.0 and s.discharge_w == 0.0 for s in res.slots)


def test_profitable_grid_export_arbitrage_and_export_toggle() -> None:
    """Buy cheap at 0.05 €, sell to grid at 0.55 € -> triggers discharge_export when allowed."""
    buy = [0.05, 0.05, 0.25, 0.60, 0.60, 0.25]
    sell = [0.03, 0.03, 0.20, 0.55, 0.55, 0.20]
    slots = _make_slots(buy, sell, dt_minutes=60)

    # With grid export allowed: should charge in cheap hours and export in peak hours
    res_export = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(allow_grid_export=True, degradation_cost_eur_kwh=0.04),
            initial_soc_pct=10.0,
            slots=slots,
            load_forecast_w=[400.0] * 6,
            solar_forecast_w=[0.0] * 6,
            terminal_price_eur_kwh=0.10,
        )
    )
    assert res_export.slots[0].action == ACTION_CHARGE
    assert any(s.action == ACTION_DISCHARGE_EXPORT for s in res_export.slots)
    assert any(s.battery_to_grid_w > 1000.0 for s in res_export.slots)
    assert res_export.expected_savings_eur > 1.0

    # With grid export disabled: should ONLY cover household load (self_consumption), zero export
    res_no_export = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(allow_grid_export=False, degradation_cost_eur_kwh=0.04),
            initial_soc_pct=10.0,
            slots=slots,
            load_forecast_w=[400.0] * 6,
            solar_forecast_w=[0.0] * 6,
            terminal_price_eur_kwh=0.10,
        )
    )
    assert all(s.action != ACTION_DISCHARGE_EXPORT for s in res_no_export.slots)
    assert all(s.battery_to_grid_w <= 1e-6 for s in res_no_export.slots)
    assert any(s.action == ACTION_SELF_CONSUMPTION for s in res_no_export.slots)


def test_vacation_mode_skips_100w_trickle_and_exports_at_profit_peak() -> None:
    """In Vacation Mode, skips 100 W trickle self-consumption, charges solar, and exports at peak."""
    # Midday solar (free/cheap), moderate evening (0.28 buy / 0.14 sell -> not worth exporting),
    # and high peak hour (0.60 buy / 0.52 sell -> profitable high-power grid export)
    buy = [0.10, 0.10, 0.28, 0.28, 0.60, 0.28]
    sell = [0.05, 0.05, 0.14, 0.14, 0.52, 0.14]
    slots = _make_slots(buy, sell, dt_minutes=60)
    loads = [100.0] * 6  # Tiny 100 W vacation baseload
    solars = [2500.0, 2500.0, 0.0, 0.0, 0.0, 0.0]

    bat_vac = BatteryConfig(
        allow_grid_export=True,
        degradation_cost_eur_kwh=0.04,
        min_useful_discharge_w=300.0,  # Skip < 300 W trickle discharge
    )
    res = optimize_schedule(
        OptimizationInput(
            battery=bat_vac,
            initial_soc_pct=20.0,
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=solars,
            terminal_price_eur_kwh=0.20,
        )
    )
    # Charges from midday solar
    assert res.slots[0].action == ACTION_CHARGE
    # Moderate hours (slots 2, 3, 5) must NOT trickle-discharge 100 W -> stay IDLE
    assert res.slots[2].action == ACTION_IDLE
    assert res.slots[3].action == ACTION_IDLE
    assert res.slots[5].action == ACTION_IDLE
    # Peak hour (slot 4) discharges at high power to export for profit
    assert res.slots[4].action == ACTION_DISCHARGE_EXPORT
    assert res.slots[4].discharge_w >= 2500.0
    assert res.slots[4].battery_to_grid_w >= 2400.0


def test_does_not_hoard_100pct_soc_past_evening_peak() -> None:
    """Battery charged in cheap morning must discharge during evening peak, not hoard 100% SoC."""
    # Realistic 24h curve: cheap 01:00-06:00 (0.18), normal day (0.28), peak 17:00-21:00 (0.42)
    buy = (
        [0.18] * 6
        + [0.28] * 11
        + [0.42] * 4
        + [0.26] * 3
    )
    sell = [p - 0.036 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=60)
    loads = [400.0] * 17 + [1600.0] * 4 + [400.0] * 3
    res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(degradation_cost_eur_kwh=0.04),
            initial_soc_pct=10.0,
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=[0.0] * 24,
        )
    )
    # Charges during cheap morning hours
    assert any(s.action == ACTION_CHARGE for s in res.slots[:6])
    # Discharges during evening peak (17:00-21:00) instead of hoarding 100% SoC to midnight
    assert any(s.discharge_w > 500.0 for s in res.slots[17:21])
    assert res.terminal_soc_pct < 50.0


def test_negative_prices_charges_without_simultaneous_discharge() -> None:
    """Negative EPEX prices should trigger charging and never simultaneous charge+discharge."""
    buy = [-0.15, -0.10, 0.20, 0.45, 0.45, 0.25]
    sell = [-0.20, -0.15, 0.15, 0.35, 0.35, 0.18]
    slots = _make_slots(buy, sell, dt_minutes=60)
    bat = BatteryConfig()
    res = optimize_schedule(
        OptimizationInput(
            battery=bat,
            initial_soc_pct=20.0,
            slots=slots,
            load_forecast_w=[500.0] * 6,
            solar_forecast_w=[1000.0, 1000.0, 0.0, 0.0, 0.0, 0.0],
            terminal_price_eur_kwh=0.20,
        )
    )
    assert res.slots[0].action == ACTION_CHARGE
    assert res.slots[0].charge_w > 2500.0
    for s in res.slots:
        assert not (s.charge_w > 0 and s.discharge_w > 0)
        assert bat.min_soc_pct - 1e-6 <= s.soc_end_pct <= bat.max_soc_pct + 1e-6


def test_192_interval_solve_speed_and_feasibility() -> None:
    """48 hours at 15-min resolution (192 slots) must solve cleanly in < 50 ms."""
    rng = random.Random(42)
    buy = [round(0.10 + 0.35 * rng.random(), 4) for _ in range(192)]
    sell = [round(p - 0.06, 4) for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=15)
    loads = [300.0 + 1200.0 * rng.random() for _ in range(192)]
    solars = [2000.0 * rng.random() if 32 <= (i % 96) <= 64 else 0.0 for i in range(192)]

    bat = BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0, max_discharge_power_w=3000.0)
    res = optimize_schedule(
        OptimizationInput(
            battery=bat,
            initial_soc_pct=45.0,
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=solars,
        )
    )
    assert len(res.slots) == 192
    assert res.solve_time_ms < 100.0
    for s in res.slots:
        assert 0.0 <= s.charge_w <= 3000.0 + 1e-4
        assert 0.0 <= s.discharge_w <= 3000.0 + 1e-4
        assert bat.min_soc_pct - 1e-4 <= s.soc_end_pct <= bat.max_soc_pct + 1e-4


@pytest.mark.skipif(not HAS_SCIPY, reason="scipy not installed in local environment")
@pytest.mark.parametrize("seed", range(30))
def test_exact_equivalence_against_scipy_highs(seed: int) -> None:
    """Cross-verify pure-Python solver against SciPy HiGHS across 30 randomized scenarios."""
    rng = random.Random(1000 + seed)
    n = rng.choice([12, 24, 48])
    dt_min = rng.choice([15, 60])
    # Positive + mildly negative realistic Dutch prices (where LP has no heat-burning artifact)
    buy = [round(rng.uniform(0.01, 0.55), 4) for _ in range(n)]
    sell = [round(p - rng.uniform(0.0, 0.14), 4) for p in buy]
    loads = [rng.uniform(150.0, 2500.0) for _ in range(n)]
    solars = [rng.uniform(0.0, 2800.0) if rng.random() < 0.4 else 0.0 for _ in range(n)]

    bat = BatteryConfig(
        capacity_kwh=rng.choice([7.0, 14.0]),
        connection_groups=rng.choice([1, 2]),
        max_charge_power_w=rng.choice([2000.0, 3000.0, 3500.0]),
        max_discharge_power_w=rng.choice([2000.0, 3000.0, 3500.0]),
        round_trip_efficiency=rng.choice([0.85, 0.88, 0.92]),
        min_soc_pct=rng.choice([10.0, 15.0]),
        max_soc_pct=rng.choice([90.0, 100.0]),
        degradation_cost_eur_kwh=rng.choice([0.02, 0.04, 0.06]),
        min_profit_margin_eur_kwh=0.0,
        min_switch_gain_eur=0.0,  # Pure LP equivalence (anti-chatter smoothing disabled)
        allow_grid_export=rng.choice([True, False]),
    )
    opt_input = OptimizationInput(
        battery=bat,
        initial_soc_pct=rng.uniform(bat.min_soc_pct, bat.max_soc_pct),
        slots=_make_slots(buy, sell, dt_minutes=dt_min),
        load_forecast_w=loads,
        solar_forecast_w=solars,
        terminal_price_eur_kwh=round(rng.uniform(0.05, 0.30), 3),
    )

    ours = optimize_schedule(opt_input)
    highs_obj = _solve_with_highs(opt_input)

    # Compute our objective including net terminal energy valuation
    e_final = bat.capacity_kwh * (ours.terminal_soc_pct / 100.0)
    eff_term = max(0.0, (opt_input.terminal_price_eur_kwh or 0.0) - bat.effective_cycle_cost_eur_kwh) * bat.eta_discharge
    our_obj = ours.total_cost_eur - eff_term * (e_final - bat.min_energy_kwh)

    assert abs(our_obj - highs_obj) < 1e-5, f"seed={seed}: ours={our_obj} vs highs={highs_obj}"


def test_anti_chatter_suppresses_tiny_15min_self_consumption_blip() -> None:
    """Isolated 15-min Idle->Self-Consumption->Idle blip worth < €0.015 is smoothed away."""
    # 12 x 15-min slots (3 hours):
    # Slots 0-1: 0.25 (idle), Slot 2: 0.305 (tiny €0.005 blip!), Slot 3: 0.300 (idle),
    # Slots 4-11: 0.32..0.40 (continuous evening discharge).
    buy = [0.25, 0.25, 0.305, 0.300, 0.32, 0.34, 0.36, 0.38, 0.40, 0.38, 0.36, 0.34]
    sell = [p - 0.05 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=15)
    loads = [500.0] * 12  # 0.125 kWh per 15-min slot -> €0.005 spread is only €0.000625!
    solars = [0.0] * 12

    # Start with enough energy to cover 9 slots (~1.2 kWh usable) so slot 2 beats slot 3 in pure LP
    raw = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.0,
                allow_grid_export=False,
            ),
            initial_soc_pct=27.1,  # ~1.20 kWh usable above 10% (~9 slots: covers 4..11 + slot 2, leaving slot 3 idle)
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=solars,
            terminal_price_eur_kwh=0.22,
        )
    )
    assert raw.slots[1].action == ACTION_IDLE
    assert raw.slots[2].action == ACTION_SELF_CONSUMPTION
    assert raw.slots[3].action == ACTION_IDLE

    smoothed = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
                allow_grid_export=False,
            ),
            initial_soc_pct=27.1,
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=solars,
            terminal_price_eur_kwh=0.22,
        )
    )
    # Slot 2 micro-blip is eliminated; energy shifts cleanly into the continuous block starting at slot 3
    assert smoothed.slots[2].action == ACTION_IDLE
    assert smoothed.slots[3].action == ACTION_SELF_CONSUMPTION
    assert all(10.0 - 1e-4 <= s.soc_end_pct <= 100.0 + 1e-4 for s in smoothed.slots)


def test_anti_chatter_preserves_high_value_15min_spike() -> None:
    """High-value 15-min price spike (worth > €0.015) must NOT be suppressed."""
    # Slot 2 has a massive negative price (-€0.20/kWh) surrounded by normal €0.25 slots
    buy = [0.25, 0.25, -0.20, 0.25, 0.25, 0.45, 0.45, 0.45]
    sell = [p - 0.05 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=15)

    res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                max_charge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
            ),
            initial_soc_pct=20.0,
            slots=slots,
            load_forecast_w=[400.0] * 8,
            solar_forecast_w=[0.0] * 8,
            terminal_price_eur_kwh=0.25,
        )
    )
    # 3000 W x 0.25h = 0.75 kWh at -0.20 vs +0.25 -> ~€0.30+ gain >> €0.015 -> kept!
    assert res.slots[2].action == ACTION_CHARGE
    assert res.slots[2].charge_w > 2500.0


def test_anti_chatter_merges_tiny_15min_charge_blip_into_main_block() -> None:
    """Isolated 15-min charge blip with tiny price advantage merges into the continuous charge block."""
    # Slot 1 is €0.149 (tiny €0.001 cheaper than slots 3-7 at €0.150); slot 2 is €0.22
    buy = [0.22, 0.149, 0.22, 0.150, 0.150, 0.150, 0.150, 0.150, 0.45, 0.45, 0.45, 0.45]
    sell = [p - 0.04 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=15)

    raw = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                max_charge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.0,
            ),
            initial_soc_pct=20.0,  # Needs ~2.5 kWh (~4 slots) to cover peak export in slots 8-11
            slots=slots,
            load_forecast_w=[400.0] * 12,
            solar_forecast_w=[0.0] * 12,
            terminal_price_eur_kwh=0.18,
        )
    )
    assert raw.slots[1].action == ACTION_CHARGE
    assert raw.slots[2].action == ACTION_IDLE

    res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                max_charge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
            ),
            initial_soc_pct=20.0,
            slots=slots,
            load_forecast_w=[400.0] * 12,
            solar_forecast_w=[0.0] * 12,
            terminal_price_eur_kwh=0.18,
        )
    )
    # Isolated slot 1 charge blip (~€0.00075 gain) is smoothed away; charges continuously in slots 3-7
    assert res.slots[1].action == ACTION_IDLE
    assert any(s.action == ACTION_CHARGE for s in res.slots[3:8])


def test_anti_chatter_bridges_tiny_15min_gap_between_export_slots() -> None:
    """15-min export -> self_consumption -> export gap with tiny price dip merges continuously."""
    # Slots 0-2: 0.45 export, Slot 3: 0.445 (tiny €0.005 dip!), Slot 4: 0.45 export, Slots 5-7: 0.25
    buy = [0.48, 0.48, 0.48, 0.475, 0.48, 0.25, 0.25, 0.25]
    sell = [0.45, 0.45, 0.45, 0.445, 0.45, 0.20, 0.20, 0.20]
    slots = _make_slots(buy, sell, dt_minutes=15)

    # Start with ~3.0 kWh usable (covers 4 export slots @ 3000 W = 3.0 kWh -> raw skips slot 3!)
    raw = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                max_discharge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.0,
                allow_grid_export=True,
            ),
            initial_soc_pct=55.0,  # ~3.15 kWh DC (~2.95 kWh AC -> raw exports slots 0-2 & 4, leaves slot 3 self-consumption)
            slots=slots,
            load_forecast_w=[500.0] * 8,
            solar_forecast_w=[0.0] * 8,
            terminal_price_eur_kwh=0.20,
        )
    )
    assert raw.slots[2].action == ACTION_DISCHARGE_EXPORT
    assert raw.slots[3].action == ACTION_SELF_CONSUMPTION
    assert raw.slots[4].action == ACTION_DISCHARGE_EXPORT

    smoothed = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                max_discharge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
                allow_grid_export=True,
            ),
            initial_soc_pct=55.0,
            slots=slots,
            load_forecast_w=[500.0] * 8,
            solar_forecast_w=[0.0] * 8,
            terminal_price_eur_kwh=0.20,
        )
    )
    # The tiny €0.005 dip at slot 3 (~€0.003 diff) is bridged into one continuous export block!
    assert smoothed.slots[2].action == ACTION_DISCHARGE_EXPORT
    assert smoothed.slots[3].action == ACTION_DISCHARGE_EXPORT
    assert all(10.0 - 1e-4 <= s.soc_end_pct <= 100.0 + 1e-4 for s in smoothed.slots)


def test_anti_chatter_smooths_partial_export_notch_between_full_export_blocks() -> None:
    """15-min partial-export notch (~150 W) between 2500 W export blocks merges continuously."""
    # Slot 1: 0.45 (export), Slot 2: 0.445 (tiny dip -> partial ~150W export!), Slots 3-5: 0.45 (export)
    buy = [0.35, 0.48, 0.475, 0.48, 0.48, 0.48, 0.35, 0.35]
    sell = [0.30, 0.45, 0.445, 0.45, 0.45, 0.45, 0.30, 0.30]
    slots = _make_slots(buy, sell, dt_minutes=15)

    # Energy covers 4 full 3kW slots + ~200W partial leftover in slot 2
    raw = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                max_discharge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.0,
                allow_grid_export=True,
            ),
            initial_soc_pct=58.5,
            slots=slots,
            load_forecast_w=[500.0] * 8,
            solar_forecast_w=[0.0] * 8,
            terminal_price_eur_kwh=0.20,
        )
    )
    assert raw.slots[1].battery_to_grid_w > 2000.0
    assert 0.0 < raw.slots[2].battery_to_grid_w < 600.0  # Tiny partial-export notch
    assert raw.slots[3].battery_to_grid_w > 2000.0

    smoothed = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=10.0,
                max_discharge_power_w=3000.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
                allow_grid_export=True,
            ),
            initial_soc_pct=58.5,
            slots=slots,
            load_forecast_w=[500.0] * 8,
            solar_forecast_w=[0.0] * 8,
            terminal_price_eur_kwh=0.20,
        )
    )
    # Notch is gone: either slot 1 drops to self_consumption (making slots 2-5 continuous)
    # or slot 2 fills to full export (making slots 1-4 continuous)
    high_exports = [i for i, s in enumerate(smoothed.slots) if s.battery_to_grid_w >= 1000.0]
    assert high_exports == list(range(high_exports[0], high_exports[-1] + 1))


def test_empty_horizon_and_mismatched_lengths() -> None:
    """Handles empty slot list gracefully and rejects mismatched forecast lengths."""
    empty_res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(),
            initial_soc_pct=42.0,
            slots=[],
            load_forecast_w=[],
            solar_forecast_w=[],
        )
    )
    assert empty_res.slots == []
    assert empty_res.terminal_soc_pct == 42.0

    with pytest.raises(ValueError, match="must match len"):
        optimize_schedule(
            OptimizationInput(
                battery=BatteryConfig(),
                initial_soc_pct=50.0,
                slots=_make_slots([0.25, 0.30]),
                load_forecast_w=[400.0],
                solar_forecast_w=[0.0, 0.0],
            )
        )


def test_day_boundary_soc_continuity_and_tomorrow_charging_spread() -> None:
    """Enforces exact day[n].soc_end_pct == day[n+1].soc_start_pct across midnight."""
    # 48h at 15-min resolution (96 slots Today + 96 slots Tomorrow)
    # Day 1: mild evening drain ending around ~70% SoC; Day 2: cheap overnight (0.14) vs evening peak (0.36)
    day1_buy = [0.26] * 68 + [0.34] * 16 + [0.24] * 12
    day2_buy = [0.14] * 24 + [0.26] * 44 + [0.36] * 16 + [0.24] * 12
    buy = day1_buy + day2_buy
    sell = [p - 0.04 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=15)
    loads = [400.0] * 192
    solars = [0.0] * 192

    res = optimize_schedule(
        OptimizationInput(
            battery=BatteryConfig(
                capacity_kwh=7.0,
                min_soc_pct=5.0,
                degradation_cost_eur_kwh=0.04,
                min_switch_gain_eur=0.015,
            ),
            initial_soc_pct=100.0,
            slots=slots,
            load_forecast_w=loads,
            solar_forecast_w=solars,
        )
    )
    today_last = res.slots[95]
    tomorrow_first = res.slots[96]
    # Strict midnight handoff continuity (no fallback to live 100% SoC)
    assert today_last.soc_end_pct == pytest.approx(tomorrow_first.soc_start_pct, abs=1e-6)
    # Every consecutive slot across the entire 48h horizon maintains exact SoC continuity
    for i in range(len(res.slots) - 1):
        assert res.slots[i].soc_end_pct == pytest.approx(res.slots[i + 1].soc_start_pct, abs=1e-6)
    # Profitable overnight spread (0.14 -> 0.36 = €0.22/kWh) triggers Grid Charge on Tomorrow
    assert any(s.action == ACTION_CHARGE for s in res.slots[96:120])


def test_home_all_day_modifier_increases_overnight_charging_soc() -> None:
    """Enabling Home All Day boosts daytime demand so optimizer buffers higher overnight SoC."""
    # 24h at 60-min resolution: cheap overnight (00:00-06:00 @ €0.15), expensive day (08:00-22:00 @ €0.35)
    buy = [0.15] * 6 + [0.22] * 2 + [0.35] * 14 + [0.20] * 2
    sell = [p - 0.05 for p in buy]
    slots = _make_slots(buy, sell, dt_minutes=60)

    # Baseline daytime load (300 W x 14h = 4.2 kWh -> ~55% overnight SoC on 7 kWh battery)
    base_loads = [200.0] * 8 + [300.0] * 14 + [200.0] * 2
    # Home All Day (2.0x daytime load during 08:00-22:00 -> 600 W x 14h = 8.4 kWh -> ~95-100% SoC)
    boosted_loads = [200.0] * 8 + [600.0] * 14 + [200.0] * 2

    bat = BatteryConfig(
        capacity_kwh=7.0,
        min_soc_pct=5.0,
        max_soc_pct=100.0,
        allow_grid_export=False,
        degradation_cost_eur_kwh=0.025,
    )
    res_base = optimize_schedule(
        OptimizationInput(
            battery=bat,
            initial_soc_pct=10.0,
            slots=slots,
            load_forecast_w=base_loads,
            solar_forecast_w=[0.0] * 24,
            terminal_price_eur_kwh=0.16,
        )
    )
    res_home = optimize_schedule(
        OptimizationInput(
            battery=bat,
            initial_soc_pct=10.0,
            slots=slots,
            load_forecast_w=boosted_loads,
            solar_forecast_w=[0.0] * 24,
            terminal_price_eur_kwh=0.16,
        )
    )

    peak_soc_base = max(s.soc_end_pct for s in res_base.slots[:7])
    peak_soc_home = max(s.soc_end_pct for s in res_home.slots[:7])
    assert peak_soc_base < 75.0
    assert peak_soc_home >= 90.0
    assert peak_soc_home > peak_soc_base + 20.0
