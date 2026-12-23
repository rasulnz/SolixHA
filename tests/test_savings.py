"""Unit tests for multi-period euro SavingsTracker and versioned Backup & Restore."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.solix_optimizer.backup import (
    create_backup_payload,
    validate_and_restore_backup,
)
from custom_components.solix_optimizer.forecaster import HabitForecaster
from custom_components.solix_optimizer.savings import SavingsTracker


def test_realized_savings_and_period_rollups() -> None:
    """Verifies counterfactual vs actual cost and Today/Week/Month/Year/Total rollups."""
    tracker = SavingsTracker()

    # Day 1 (previous year): Dec 30, 2025 -> battery discharges 2,000 W for 1h covering 2,000 W home load
    # Avoided 2 kWh @ 0.40 € = 0.80 € gross, minus 2 kWh * 0.04 € = 0.08 € deg => 0.72 € net
    s1 = tracker.record_interval(
        slot_start=datetime(2025, 12, 30, 18, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=0.0,
        reconstructed_load_w=2000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=2000.0,
        buy_price=0.40,
        sell_price=0.30,
        degradation_cost_eur_kwh=0.04,
    )
    assert s1 == pytest.approx(0.72)

    # Day 2 (earlier this year, different month): Jan 10, 2026 -> 0.50 € net
    tracker.record_interval(
        slot_start=datetime(2026, 1, 10, 18, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=0.0,
        reconstructed_load_w=1000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=1000.0,
        buy_price=0.54,
        sell_price=0.40,
        degradation_cost_eur_kwh=0.04,
    )

    # Day 3 (Monday of current week): Jun 15, 2026 -> 0.36 € net
    tracker.record_interval(
        slot_start=datetime(2026, 6, 15, 19, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=0.0,
        reconstructed_load_w=1000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=1000.0,
        buy_price=0.40,
        sell_price=0.30,
        degradation_cost_eur_kwh=0.04,
    )

    # Day 4 (Wednesday of current week = today): Jun 17, 2026 -> shadow mode simulated +0.95 €
    tracker.record_interval(
        slot_start=datetime(2026, 6, 17, 19, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=1000.0,
        reconstructed_load_w=1000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
        buy_price=0.40,
        sell_price=0.30,
        degradation_cost_eur_kwh=0.04,
        shadow_mode=True,
        shadow_planned_savings_eur=0.95,
    )

    ref = date(2026, 6, 17)
    assert tracker.summary_today(ref).net_eur == pytest.approx(0.0)
    assert tracker.summary_today(ref).shadow_simulated_eur == pytest.approx(0.95)
    assert tracker.summary_week(ref).net_eur == pytest.approx(0.36)
    assert tracker.summary_month(ref).net_eur == pytest.approx(0.36)
    assert tracker.summary_year(ref).net_eur == pytest.approx(0.86)  # Jan + Jun 2026
    assert tracker.summary_total().net_eur == pytest.approx(1.58)  # 2025 + 2026


def test_savings_multi_year_compaction_keeps_total_exact() -> None:
    """Compacts >400-day-old daily buckets so .storage JSON stays bounded on SD cards."""
    tracker = SavingsTracker()
    base = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    for d in range(450):
        tracker.record_interval(
            slot_start=base + timedelta(days=d),
            duration_hours=1.0,
            p1_net_w=0.0,
            reconstructed_load_w=1000.0,
            pv_ac_w=0.0,
            battery_charge_w=0.0,
            battery_discharge_w=1000.0,
            buy_price=0.24,
            sell_price=0.20,
            degradation_cost_eur_kwh=0.04,
        )
    # 450 days * 0.20 € net/day = 90.0 € total, while active daily dict was compacted <= 430 days
    assert tracker.summary_total().net_eur == pytest.approx(450 * 0.20, abs=1e-4)
    serialized = tracker.to_dict()
    assert len(serialized["daily"]) <= 431
    assert "archived" in serialized

    restored = SavingsTracker()
    restored.load_dict(serialized)
    assert restored.summary_total().net_eur == pytest.approx(450 * 0.20, abs=1e-4)


def test_backup_and_restore_roundtrip_and_diagnostics_unwrap() -> None:
    """Exports habits + savings to portable JSON and restores cleanly (including HA Diagnostics format)."""
    fc = HabitForecaster(habit_window_weeks=5)
    dt = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
    fc.observe(dt, 1950.0)

    sv = SavingsTracker()
    sv.record_interval(
        slot_start=dt,
        duration_hours=1.0,
        p1_net_w=0.0,
        reconstructed_load_w=2000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=2000.0,
        buy_price=0.40,
        sell_price=0.30,
        degradation_cost_eur_kwh=0.04,
    )

    backup = create_backup_payload(fc, sv, metadata={"capacity_kwh": 7.0})

    # Restore directly into fresh instances
    fc_restored = HabitForecaster()
    sv_restored = SavingsTracker()
    stats = validate_and_restore_backup(backup, fc_restored, sv_restored)
    assert stats["habit_observations"] == 1
    assert stats["savings_days"] == 1
    assert fc_restored.habit_window_weeks == 5
    assert fc_restored.predict_slot_baseline(dt) == pytest.approx(1950.0)
    assert sv_restored.summary_total().net_eur == pytest.approx(0.72)

    # Also supports restoring directly from a Home Assistant Diagnostics JSON wrapper
    diag_wrapped = {"home_assistant": {"version": "2026.6"}, "data": {"backup": backup}}
    fc_diag = HabitForecaster()
    sv_diag = SavingsTracker()
    stats2 = validate_and_restore_backup(diag_wrapped, fc_diag, sv_diag)
    assert stats2["habit_observations"] == 1
    assert sv_diag.summary_total().net_eur == pytest.approx(0.72)

    # Reject invalid schema version without mutating target instances
    bad_backup = dict(backup, schema_version=999)
    with pytest.raises(ValueError, match="Unsupported backup schema_version"):
        validate_and_restore_backup(bad_backup, fc_diag, sv_diag)
