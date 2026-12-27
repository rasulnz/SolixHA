"""Unit tests for the 7-day hierarchical habit forecaster & gross load reconstruction."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.solix_optimizer.const import (
    DEFAULT_HOME_ALL_DAY_END_HOUR,
    DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
    DEFAULT_HOME_ALL_DAY_START_HOUR,
    PV_COUPLING_AC,
    PV_COUPLING_DC_BATTERY,
)
from custom_components.solix_optimizer.forecaster import (
    HabitForecaster,
    build_chart_history_slot,
    compute_home_all_day_until,
    habit_window_to_alpha,
    reconstruct_gross_load,
)
from custom_components.solix_optimizer.models import LoadModifier


def test_reconstruct_gross_load_stays_flat_during_battery_and_pv() -> None:
    """True 800 W household load must stay 800 W whether battery charges, discharges, or PV runs."""
    # Idle battery, no PV: P1 = 800 W
    b_idle = reconstruct_gross_load(p1_net_w=800.0, pv_w=0.0, battery_signed_w=0.0)
    assert b_idle.reconstructed_load_w == pytest.approx(800.0)

    # Battery AC charging at +2,500 W -> P1 jumps to 3,300 W -> reconstructed stays 800 W
    b_ch = reconstruct_gross_load(p1_net_w=3300.0, pv_w=0.0, battery_signed_w=2500.0)
    assert b_ch.reconstructed_load_w == pytest.approx(800.0)
    assert b_ch.battery_charge_w == 2500.0
    assert b_ch.battery_discharge_w == 0.0

    # Battery AC discharging at -2,000 W (exporting 1,200 W to grid) -> P1 = -1,200 W -> 800 W
    b_dis = reconstruct_gross_load(p1_net_w=-1200.0, pv_w=0.0, battery_signed_w=-2000.0)
    assert b_dis.reconstructed_load_w == pytest.approx(800.0)
    assert b_dis.battery_discharge_w == 2000.0

    # AC-coupled PV producing 1,500 W + battery charging +1,000 W -> P1 = 800 - 1500 + 1000 = 300 W
    b_pv_ac = reconstruct_gross_load(
        p1_net_w=300.0, pv_w=1500.0, battery_signed_w=1000.0, pv_coupling_mode=PV_COUPLING_AC
    )
    assert b_pv_ac.reconstructed_load_w == pytest.approx(800.0)
    assert b_pv_ac.pv_included_in_balance is True

    # DC-coupled PV in battery: solar already reflected in battery AC port -> do NOT double-count
    b_pv_dc = reconstruct_gross_load(
        p1_net_w=200.0,
        pv_w=1500.0,
        battery_signed_w=-600.0,
        pv_coupling_mode=PV_COUPLING_DC_BATTERY,
    )
    assert b_pv_dc.reconstructed_load_w == pytest.approx(800.0)
    assert b_pv_dc.pv_included_in_balance is False

    # Sign inversion & separate charge/discharge sensors
    b_inv = reconstruct_gross_load(
        p1_net_w=3300.0, battery_signed_w=-2500.0, invert_battery_sign=True
    )
    assert b_inv.reconstructed_load_w == pytest.approx(800.0)

    b_sep = reconstruct_gross_load(
        p1_net_w=300.0, pv_w=1500.0, battery_signed_w=None, battery_charge_w=1000.0
    )
    assert b_sep.reconstructed_load_w == pytest.approx(800.0)


def test_seven_day_of_week_distinct_habits() -> None:
    """Learns distinct profiles for Sunday (low), Saturday (medium), and Monday/Friday (high)."""
    fc = HabitForecaster(habit_window_weeks=4)
    # Feed 5 weeks of distinct 18:00 habits
    base_mon = datetime(2026, 5, 4, 18, 0, tzinfo=UTC)  # Monday
    assert base_mon.weekday() == 0

    for week in range(5):
        offset = timedelta(days=7 * week)
        fc.observe(base_mon + offset, 2200.0)  # Monday: high
        fc.observe(base_mon + offset + timedelta(days=4), 2100.0)  # Friday: high
        fc.observe(base_mon + offset + timedelta(days=5), 1100.0)  # Saturday: medium
        fc.observe(base_mon + offset + timedelta(days=6), 400.0)  # Sunday: low (going out)

    mon_pred = fc.predict_slot_baseline(base_mon + timedelta(days=35))
    fri_pred = fc.predict_slot_baseline(base_mon + timedelta(days=39))
    sat_pred = fc.predict_slot_baseline(base_mon + timedelta(days=40))
    sun_pred = fc.predict_slot_baseline(base_mon + timedelta(days=41))

    assert mon_pred > 1900.0
    assert fri_pred > 1850.0
    assert 850.0 < sat_pred < 1300.0
    assert sun_pred < 650.0


def test_no_cooking_tonight_modifies_forecast_and_pauses_learning() -> None:
    """'No Cooking Tonight' reduces 17:00-20:00 forecast and skips EWMA habit pollution."""
    fc = HabitForecaster()
    mon_18 = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)
    for w in range(6):
        fc.observe(mon_18 + timedelta(days=7 * w), 1800.0)

    baseline_before = fc.predict_slot_baseline(mon_18)
    no_cook = LoadModifier(
        name="no_cooking_tonight",
        active=True,
        start_hour=17,
        end_hour=20,
        delta_w=-600.0,
        pause_habit_learning=True,
    )

    # Forecast for today 18:00 is reduced by 600 W
    f_today = fc.forecast_interval(
        mon_18,
        mon_18 + timedelta(minutes=15),
        now=mon_18 - timedelta(hours=5),
        active_modifiers=[no_cook],
    )
    assert f_today == pytest.approx(baseline_before - 600.0, abs=1.0)

    # Forecast for tomorrow 18:00 is untouched
    tue_18 = mon_18 + timedelta(days=1)
    f_tomorrow = fc.forecast_interval(
        tue_18,
        tue_18 + timedelta(minutes=15),
        now=mon_18 - timedelta(hours=5),
        active_modifiers=[no_cook],
    )
    assert f_tomorrow > baseline_before - 100.0

    # Observing low takeout load (300 W) while toggle is active must NOT alter learned habit
    recorded = fc.observe(mon_18 + timedelta(days=42), 300.0, active_modifiers=[no_cook])
    assert recorded is False
    assert fc.predict_slot_baseline(mon_18) == pytest.approx(baseline_before)


def test_vacation_mode_overrides_today_and_tomorrow_and_pauses_learning() -> None:
    """Vacation Mode applies flat low baseload across BOTH today and tomorrow and pauses learning."""
    fc = HabitForecaster()
    mon_18 = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)
    for w in range(4):
        fc.observe(mon_18 + timedelta(days=7 * w), 2000.0)
    baseline_before = fc.predict_slot_baseline(mon_18)

    vac = LoadModifier(
        name="vacation_mode",
        active=True,
        start_hour=0,
        end_hour=0,
        override_w=120.0,
        all_days=True,
        pause_habit_learning=True,
    )

    # Applies to today AND tomorrow
    f_today = fc.forecast_interval(
        mon_18, mon_18 + timedelta(minutes=15), now=mon_18 - timedelta(hours=4), active_modifiers=[vac]
    )
    tue_18 = mon_18 + timedelta(days=1)
    f_tomorrow = fc.forecast_interval(
        tue_18, tue_18 + timedelta(minutes=15), now=mon_18 - timedelta(hours=4), active_modifiers=[vac]
    )
    assert f_today == pytest.approx(120.0)
    assert f_tomorrow == pytest.approx(120.0)

    # Does not pollute learned habits during 2-4 week vacation
    assert fc.observe(mon_18 + timedelta(days=28), 110.0, active_modifiers=[vac]) is False
    assert fc.predict_slot_baseline(mon_18) == pytest.approx(baseline_before)


def test_habit_window_weeks_and_serialization_roundtrip() -> None:
    """Rolling window maps smoothly to EWMA alpha and round-trips through JSON dict."""
    assert habit_window_to_alpha(2) > habit_window_to_alpha(4) > habit_window_to_alpha(12)
    assert 0.18 <= habit_window_to_alpha(4) <= 0.23

    fc = HabitForecaster(habit_window_weeks=6)
    dt = datetime(2026, 6, 3, 19, 15, tzinfo=UTC)
    fc.observe(dt, 1450.0)
    fc.mark_bootstrapped()

    payload = fc.to_dict()
    fc2 = HabitForecaster()
    fc2.load_dict(payload)
    assert fc2.habit_window_weeks == 6
    assert fc2.is_bootstrapped is True
    assert fc2.total_observations == 1
    assert fc2.predict_slot_baseline(dt) == pytest.approx(fc.predict_slot_baseline(dt))


def test_no_cooking_modifier_respects_baseload_floor_and_local_timezone() -> None:
    """No Cooking Tonight keeps >= min_load_w baseload and aligns 17:00-20:00 to local time."""
    from datetime import timezone

    cet = timezone(timedelta(hours=1))
    fc = HabitForecaster()
    mod = LoadModifier(
        name="no_cooking_tonight",
        active=True,
        start_hour=17,
        end_hour=20,
        delta_w=-500.0,
        min_load_w=200.0,
        pause_habit_learning=True,
    )
    now_cet = datetime(2026, 12, 24, 12, 0, tzinfo=cet)
    # 16:00 UTC == 17:00 CET -> INSIDE 17:00-20:00 local window -> floored at 200 W (never 0 W!)
    slot_17_cet_in_utc = datetime(2026, 12, 24, 16, 0, tzinfo=UTC)
    pred_17 = fc.forecast_interval(
        slot_17_cet_in_utc,
        slot_17_cet_in_utc + timedelta(minutes=15),
        now=now_cet,
        active_modifiers=[mod],
    )
    assert pred_17 == pytest.approx(200.0)

    # 19:00 UTC == 20:00 CET -> OUTSIDE 17:00-20:00 local window -> full 450 W baseline
    slot_20_cet_in_utc = datetime(2026, 12, 24, 19, 0, tzinfo=UTC)
    pred_20 = fc.forecast_interval(
        slot_20_cet_in_utc,
        slot_20_cet_in_utc + timedelta(minutes=15),
        now=now_cet,
        active_modifiers=[mod],
    )
    assert pred_20 == pytest.approx(450.0)


def test_build_chart_history_slot_from_reconstructed_telemetry() -> None:
    """Converts P1 + battery + solar telemetry into compact ApexCharts history slots."""
    # Case 1: Overnight grid charging (P1=+2900W, batt=+2400W, PV=0W -> home=500W)
    bd_ch = reconstruct_gross_load(p1_net_w=2900.0, pv_w=0.0, battery_charge_w=2400.0)
    s_ch = build_chart_history_slot("2026-12-23T03:00:00+01:00", bd_ch, 45.2, 0.18, 0.14)
    assert s_ch["action"] == "charge"
    assert s_ch["grid_charge_w"] == 2400
    assert s_ch["solar_charge_w"] == 0
    assert s_ch["grid_import_w"] == 2900
    assert s_ch["soc_start_pct"] == 45.2

    # Case 2: Evening peak export (P1=-2000W, batt_dis=2600W, PV=0W -> home=600W, export=2000W)
    bd_exp = reconstruct_gross_load(p1_net_w=-2000.0, pv_w=0.0, battery_discharge_w=2600.0)
    s_exp = build_chart_history_slot("2026-12-23T18:00:00+01:00", bd_exp, 72.0, 0.44, 0.40)
    assert s_exp["action"] == "discharge_export"
    assert s_exp["self_consumption_w"] == -600
    assert s_exp["export_w"] == -2000
    assert s_exp["grid_import_w"] == 0


def test_forecast_interval_crossing_midnight_advances_weekday() -> None:
    """Multi-quarter interval crossing midnight looks up the next day-of-week after 00:00."""
    fc = HabitForecaster()
    # Monday 23:30/23:45 = 200 W; Tuesday 00:00/00:15 = 1,000 W (train 5 weeks so prior shrinks)
    mon = datetime(2026, 6, 1, 23, 30, tzinfo=UTC)
    for w in range(5):
        off = timedelta(days=7 * w)
        fc.observe(mon + off, 200.0)
        fc.observe(mon + off + timedelta(minutes=15), 200.0)
        fc.observe(mon + off + timedelta(minutes=30), 1000.0)  # Tuesday 00:00
        fc.observe(mon + off + timedelta(minutes=45), 1000.0)  # Tuesday 00:15

    # 60-min slot spanning Mon 23:30 -> Tue 00:30 averages Mon 23:30/23:45 (200W) and Tue 00:00/00:15 (1000W)
    pred = fc.forecast_interval(mon + timedelta(days=35), mon + timedelta(days=35, hours=1))
    assert 500.0 < pred < 700.0


def test_home_all_day_daytime_scaling_smart_cutoff_and_pauses_learning() -> None:
    """Home All Day scales 08:00-22:00 only, covers tomorrow if toggled >= 18:00, and pauses learning."""
    from datetime import date, timezone

    cet = timezone(timedelta(hours=1))
    fc = HabitForecaster()

    # Smart one-shot cutoff helper: < 18:00 -> today only; >= 18:00 -> today & tomorrow
    day_morning = datetime(2026, 6, 1, 10, 0, tzinfo=cet)
    day_evening = datetime(2026, 6, 1, 18, 0, tzinfo=cet)
    assert compute_home_all_day_until(day_morning) == date(2026, 6, 1)
    assert compute_home_all_day_until(day_evening) == date(2026, 6, 2)

    # Train 5 weeks of 500 W daytime (12:00 CET) and 250 W overnight (03:00 CET)
    base_mon_noon = datetime(2026, 5, 4, 12, 0, tzinfo=cet)
    base_mon_night = datetime(2026, 5, 4, 3, 0, tzinfo=cet)
    for w in range(5):
        off = timedelta(days=7 * w)
        fc.observe(base_mon_noon + off, 500.0)
        fc.observe(base_mon_noon + off + timedelta(days=1), 500.0)
        fc.observe(base_mon_night + off + timedelta(days=1), 250.0)

    baseline_mon_noon = fc.predict_slot_baseline(datetime(2026, 6, 1, 12, 0, tzinfo=cet))
    baseline_tue_noon = fc.predict_slot_baseline(datetime(2026, 6, 2, 12, 0, tzinfo=cet))
    baseline_tue_night = fc.predict_slot_baseline(datetime(2026, 6, 2, 3, 0, tzinfo=cet))

    # Case 1: Toggled in morning (10:00 CET) -> applies Today 08:00-22:00 only, NOT Tomorrow
    mod_morning = LoadModifier(
        name="home_all_day",
        active=True,
        start_hour=DEFAULT_HOME_ALL_DAY_START_HOUR,
        end_hour=DEFAULT_HOME_ALL_DAY_END_HOUR,
        scale_factor=DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
        active_until=compute_home_all_day_until(day_morning),
        pause_habit_learning=True,
    )
    # 11:00 UTC == 12:00 CET (inside 08:00-22:00 local)
    today_noon_utc = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
    tomorrow_noon_utc = datetime(2026, 6, 2, 11, 0, tzinfo=UTC)
    assert fc.forecast_interval(
        today_noon_utc,
        today_noon_utc + timedelta(minutes=15),
        now=day_morning,
        active_modifiers=[mod_morning],
    ) == pytest.approx(baseline_mon_noon * DEFAULT_HOME_ALL_DAY_SCALE_FACTOR, abs=1.0)
    assert fc.forecast_interval(
        tomorrow_noon_utc,
        tomorrow_noon_utc + timedelta(minutes=15),
        now=day_morning,
        active_modifiers=[mod_morning],
    ) == pytest.approx(baseline_tue_noon, abs=1.0)

    # Case 2: Toggled in evening (20:30 CET) -> covers Today AND Tomorrow 08:00-22:00, NOT overnight or Day+2
    now_evening = datetime(2026, 6, 1, 20, 30, tzinfo=cet)
    mod_evening = LoadModifier(
        name="home_all_day",
        active=True,
        start_hour=DEFAULT_HOME_ALL_DAY_START_HOUR,
        end_hour=DEFAULT_HOME_ALL_DAY_END_HOUR,
        scale_factor=DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
        active_until=compute_home_all_day_until(now_evening),
        pause_habit_learning=True,
    )
    # Overnight 03:00 CET (02:00 UTC) is outside 08:00-22:00 -> untouched
    tomorrow_night_utc = datetime(2026, 6, 2, 2, 0, tzinfo=UTC)
    assert fc.forecast_interval(
        tomorrow_night_utc,
        tomorrow_night_utc + timedelta(minutes=15),
        now=now_evening,
        active_modifiers=[mod_evening],
    ) == pytest.approx(baseline_tue_night, abs=1.0)
    # Tomorrow daytime 12:00 CET -> scaled by 2.0x
    assert fc.forecast_interval(
        tomorrow_noon_utc,
        tomorrow_noon_utc + timedelta(minutes=15),
        now=now_evening,
        active_modifiers=[mod_evening],
    ) == pytest.approx(baseline_tue_noon * DEFAULT_HOME_ALL_DAY_SCALE_FACTOR, abs=1.0)
    # Day+2 daytime 12:00 CET -> untouched (> active_until)
    day2_noon_utc = datetime(2026, 6, 3, 11, 0, tzinfo=UTC)
    baseline_wed_noon = fc.predict_slot_baseline(datetime(2026, 6, 3, 12, 0, tzinfo=cet))
    assert fc.forecast_interval(
        day2_noon_utc,
        day2_noon_utc + timedelta(minutes=15),
        now=now_evening,
        active_modifiers=[mod_evening],
    ) == pytest.approx(baseline_wed_noon, abs=1.0)

    # Habit learning paused during active daytime window, resumes overnight and after active_until
    assert (
        fc.observe(
            datetime(2026, 6, 2, 12, 0, tzinfo=cet),
            2400.0,
            active_modifiers=[mod_evening],
        )
        is False
    )
    assert fc.predict_slot_baseline(datetime(2026, 6, 2, 12, 0, tzinfo=cet)) == pytest.approx(
        baseline_tue_noon
    )
    assert (
        fc.observe(
            datetime(2026, 6, 2, 3, 0, tzinfo=cet),
            260.0,
            active_modifiers=[mod_evening],
        )
        is True
    )
    assert (
        fc.observe(
            datetime(2026, 6, 3, 12, 0, tzinfo=cet),
            520.0,
            active_modifiers=[mod_evening],
        )
        is True
    )


def test_retroactive_away_flag_excludes_full_day_and_is_reversible() -> None:
    """Flagging a past day as Away removes the full day's distortion from the rolling baseline."""
    fc = HabitForecaster(habit_window_weeks=4)
    base_mon = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)  # Monday

    # 4 normal Mondays across morning, evening, and late night
    for w in range(4):
        day = base_mon + timedelta(days=7 * w)
        fc.observe(day.replace(hour=10, minute=0), 750.0)
        fc.observe(day.replace(hour=18, minute=0), 2000.0)
        fc.observe(day.replace(hour=22, minute=0), 500.0)

    baseline_morning = fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0))
    baseline_evening = fc.predict_slot_baseline(base_mon.replace(hour=18, minute=0))
    baseline_night = fc.predict_slot_baseline(base_mon.replace(hour=22, minute=0))

    # Week 5 Monday: user forgot to toggle Away Today -> low 120 W usage all day
    away_mon = base_mon + timedelta(days=28)
    fc.observe(away_mon.replace(hour=10, minute=0), 120.0)
    fc.observe(away_mon.replace(hour=18, minute=0), 120.0)
    fc.observe(away_mon.replace(hour=22, minute=0), 120.0)

    # Without retroactive flag, baseline load estimates are dragged down across the entire day
    distorted_morning = fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0))
    distorted_evening = fc.predict_slot_baseline(base_mon.replace(hour=18, minute=0))
    distorted_night = fc.predict_slot_baseline(base_mon.replace(hour=22, minute=0))
    assert distorted_morning < baseline_morning - 50.0
    assert distorted_evening < baseline_evening - 150.0
    assert distorted_night < baseline_night - 30.0

    # Retroactively mark that past date as Away -> exact pre-outlier baseline restored everywhere
    changed = fc.set_day_flags(away_mon.date(), away=True)
    assert changed is True
    assert fc.get_day_flags(away_mon.date()) == {
        "away": True,
        "no_cooking": False,
        "home_all_day": False,
    }
    assert fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0)) == pytest.approx(
        baseline_morning
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=18, minute=0)) == pytest.approx(
        baseline_evening
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=22, minute=0)) == pytest.approx(
        baseline_night
    )

    # Unmarking Away cleanly re-includes the day's observations
    assert fc.set_day_flags(away_mon.date(), away=False) is True
    assert fc.get_day_flags(away_mon.date()) == {
        "away": False,
        "no_cooking": False,
        "home_all_day": False,
    }
    assert fc.predict_slot_baseline(base_mon.replace(hour=18, minute=0)) == pytest.approx(
        distorted_evening
    )


def test_retroactive_no_cooking_flag_excludes_only_evening_window() -> None:
    """Flagging a past day as No Cooking excludes only the evening cooking window."""
    fc = HabitForecaster(habit_window_weeks=4, no_cooking_start_hour=17, no_cooking_end_hour=19)
    base_mon = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)

    # 4 normal Mondays
    for w in range(4):
        day = base_mon + timedelta(days=7 * w)
        fc.observe(day.replace(hour=10, minute=0), 700.0)
        fc.observe(day.replace(hour=17, minute=30), 2200.0)
        fc.observe(day.replace(hour=18, minute=30), 2100.0)
        fc.observe(day.replace(hour=21, minute=0), 600.0)

    baseline_1730 = fc.predict_slot_baseline(base_mon.replace(hour=17, minute=30))
    baseline_1830 = fc.predict_slot_baseline(base_mon.replace(hour=18, minute=30))

    # Week 5 Monday: normal/busier daytime + night, but skipped cooking during 17:00-19:00
    no_cook_mon = base_mon + timedelta(days=28)
    fc.observe(no_cook_mon.replace(hour=10, minute=0), 1100.0)
    fc.observe(no_cook_mon.replace(hour=17, minute=30), 250.0)
    fc.observe(no_cook_mon.replace(hour=18, minute=30), 250.0)
    fc.observe(no_cook_mon.replace(hour=21, minute=0), 900.0)

    morning_with_day = fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0))
    night_with_day = fc.predict_slot_baseline(base_mon.replace(hour=21, minute=0))
    assert fc.predict_slot_baseline(base_mon.replace(hour=17, minute=30)) < baseline_1730 - 150.0
    assert fc.predict_slot_baseline(base_mon.replace(hour=18, minute=30)) < baseline_1830 - 150.0

    # Retroactively flag No Cooking -> evening cooking window restored, daytime & night preserved
    assert fc.set_day_flags(no_cook_mon.date(), no_cooking=True) is True
    assert fc.predict_slot_baseline(base_mon.replace(hour=17, minute=30)) == pytest.approx(
        baseline_1730
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=18, minute=30)) == pytest.approx(
        baseline_1830
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0)) == pytest.approx(
        morning_with_day
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=21, minute=0)) == pytest.approx(
        night_with_day
    )

    # Updating cooking window to 18:00-20:00 immediately re-includes 17:30 while excluding 18:30
    fc.set_no_cooking_window(18, 20)
    assert fc.predict_slot_baseline(base_mon.replace(hour=17, minute=30)) < baseline_1730 - 150.0
    assert fc.predict_slot_baseline(base_mon.replace(hour=18, minute=30)) == pytest.approx(
        baseline_1830
    )


def test_retroactive_home_all_day_flag_excludes_daytime_window_only() -> None:
    """Flagging a past day as Home All Day excludes 08:00-22:00 high-load slots while keeping night."""
    fc = HabitForecaster(habit_window_weeks=4)
    base_mon = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)

    for w in range(4):
        day = base_mon + timedelta(days=7 * w)
        fc.observe(day.replace(hour=3, minute=0), 250.0)
        fc.observe(day.replace(hour=14, minute=0), 500.0)
        fc.observe(day.replace(hour=23, minute=0), 300.0)

    baseline_14 = fc.predict_slot_baseline(base_mon.replace(hour=14, minute=0))

    # Week 5 Monday: heavy baking/laundry all day (2400 W at 14:00), slightly higher night (400 W at 03:00)
    busy_mon = base_mon + timedelta(days=28)
    fc.observe(busy_mon.replace(hour=3, minute=0), 400.0)
    fc.observe(busy_mon.replace(hour=14, minute=0), 2400.0)
    fc.observe(busy_mon.replace(hour=23, minute=0), 420.0)

    night_with_day = fc.predict_slot_baseline(base_mon.replace(hour=3, minute=0))
    late_with_day = fc.predict_slot_baseline(base_mon.replace(hour=23, minute=0))
    assert fc.predict_slot_baseline(base_mon.replace(hour=14, minute=0)) > baseline_14 + 150.0

    # Retroactively flag Home All Day -> 14:00 restored to baseline, 03:00 and 23:00 preserved
    assert fc.set_day_flags(busy_mon.date(), home_all_day=True) is True
    assert fc.predict_slot_baseline(base_mon.replace(hour=14, minute=0)) == pytest.approx(
        baseline_14
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=3, minute=0)) == pytest.approx(
        night_with_day
    )
    assert fc.predict_slot_baseline(base_mon.replace(hour=23, minute=0)) == pytest.approx(
        late_with_day
    )


def test_retroactive_flags_persist_roundtrip_and_survive_pruning() -> None:
    """Flags & recent days survive serialization round-trip and stay excluded when pruned."""
    fc = HabitForecaster(habit_window_weeks=4, no_cooking_start_hour=17, no_cooking_end_hour=19)
    base_mon = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)

    for w in range(3):
        day = base_mon + timedelta(days=7 * w)
        fc.observe(day.replace(hour=10, minute=0), 800.0)
        fc.observe(day.replace(hour=18, minute=0), 2000.0)

    baseline_10 = fc.predict_slot_baseline(base_mon.replace(hour=10, minute=0))
    baseline_18 = fc.predict_slot_baseline(base_mon.replace(hour=18, minute=0))

    # Recent outlier Monday (away) and Tuesday (no cooking)
    mon_out = base_mon + timedelta(days=21)
    tue_out = mon_out + timedelta(days=1)
    fc.observe(mon_out.replace(hour=10, minute=0), 100.0)
    fc.observe(mon_out.replace(hour=18, minute=0), 100.0)
    fc.observe(tue_out.replace(hour=10, minute=0), 900.0)
    fc.observe(tue_out.replace(hour=18, minute=0), 200.0)

    fc.set_day_flags(mon_out.date(), away=True)
    fc.set_day_flags(tue_out.date(), no_cooking=True)

    # Round-trip serialization preserves flags, recent observations, and baseline
    restored = HabitForecaster(
        habit_window_weeks=4, no_cooking_start_hour=17, no_cooking_end_hour=19
    )
    restored.load_dict(fc.to_dict())
    assert restored.get_day_flags(mon_out.date()) == {
        "away": True,
        "no_cooking": False,
        "home_all_day": False,
    }
    assert restored.get_day_flags(tue_out.date()) == {
        "away": False,
        "no_cooking": True,
        "home_all_day": False,
    }
    assert restored.predict_slot_baseline(mon_out.replace(hour=18, minute=0)) == pytest.approx(
        baseline_18
    )
    mon_10_before_prune = restored.predict_slot_baseline(mon_out.replace(hour=10, minute=0))

    # Advance >7 days and prune -> excluded outliers must NEVER enter permanent base EWMA
    pruned = restored.prune_recent_days(tue_out.date() + timedelta(days=8))
    assert pruned is True
    assert restored.predict_slot_baseline(mon_out.replace(hour=10, minute=0)) == pytest.approx(
        mon_10_before_prune
    )
    assert restored.predict_slot_baseline(mon_out.replace(hour=18, minute=0)) == pytest.approx(
        baseline_18
    )
    assert restored.predict_slot_baseline(mon_out.replace(hour=10, minute=0)) > baseline_10


def test_retroactive_flag_works_on_backfilled_past_7_days() -> None:
    """Past days seeded by Recorder backfill within 7 days can be retroactively flagged."""
    fc = HabitForecaster(habit_window_weeks=4)
    start_mon = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)
    samples: list[tuple[datetime, float]] = []
    # 3 normal Mondays at 2000 W + 4th (recent) Monday at 100 W
    for w in range(3):
        samples.append((start_mon + timedelta(days=7 * w), 2000.0))
    recent_mon = start_mon + timedelta(days=21)
    samples.append((recent_mon, 100.0))

    assert fc.seed_from_backfill(samples) == 4
    distorted = fc.predict_slot_baseline(recent_mon)
    assert distorted < 1800.0

    assert fc.set_day_flags(recent_mon.date(), away=True) is True
    assert fc.predict_slot_baseline(recent_mon) == pytest.approx(2000.0, abs=1.0)


def test_load_dict_backward_compatible_with_legacy_payload() -> None:
    """Legacy persisted payloads without base_dow/recent_days/day_flags load cleanly."""
    fc = HabitForecaster()
    dt = datetime(2026, 6, 8, 18, 0, tzinfo=UTC)
    fc.observe(dt, 1600.0)
    legacy = fc.to_dict()
    for key in ("base_dow", "base_weekday_prior", "base_weekend_prior", "recent_days", "day_flags"):
        legacy.pop(key, None)

    restored = HabitForecaster()
    restored.load_dict(legacy)
    assert restored.predict_slot_baseline(dt) == pytest.approx(1600.0)
