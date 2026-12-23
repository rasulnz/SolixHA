"""Unit tests for multi-period euro SavingsTracker and versioned Backup & Restore."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.solix_optimizer.backup import (
    create_backup_payload,
    read_backup_file,
    validate_and_restore_backup,
    write_backup_file,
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
    # and older days were rolled into compact YYYY-MM monthly buckets so past months/years stay browsable.
    assert tracker.summary_total().net_eur == pytest.approx(450 * 0.20, abs=1e-4)
    serialized = tracker.to_dict()
    assert len(serialized["daily"]) <= 431
    assert "monthly" in serialized
    assert "2024-01" in serialized["monthly"]

    restored = SavingsTracker()
    restored.load_dict(serialized)
    assert restored.summary_total().net_eur == pytest.approx(450 * 0.20, abs=1e-4)
    # Past compacted month (Jan 2024 = 31 days * 0.20 = 6.20 €) and year (2024 = 366 days * 0.20) remain exact!
    jan_2024 = restored.browse_period(date(2025, 3, 25), period="month", offset=14)
    assert jan_2024["summary"].net_eur == pytest.approx(31 * 0.20, abs=1e-4)
    yr_2024 = restored.browse_period(date(2025, 3, 25), period="year", offset=1)
    assert yr_2024["summary"].net_eur == pytest.approx(366 * 0.20, abs=1e-4)


def test_savings_browse_day_week_month_year_and_markdown() -> None:
    """Verifies browsing Today/Yesterday/2 days ago and Week/Month/Year + markdown formatting."""
    tracker = SavingsTracker()
    # Record 3 distinct days: Dec 21 (0.40), Dec 22 (0.80), Dec 23 (1.20)
    for day_num, load_w in ((21, 1000.0), (22, 2000.0), (23, 3000.0)):
        tracker.record_interval(
            slot_start=datetime(2026, 12, day_num, 18, 0, tzinfo=UTC),
            duration_hours=1.0,
            p1_net_w=0.0,
            reconstructed_load_w=load_w,
            pv_ac_w=0.0,
            battery_charge_w=0.0,
            battery_discharge_w=load_w,
            buy_price=0.44,
            sell_price=0.30,
            degradation_cost_eur_kwh=0.04,
        )
    ref = date(2026, 12, 23)
    d0 = tracker.browse_period(ref, "day", 0)
    d1 = tracker.browse_period(ref, "day", 1)
    d2 = tracker.browse_period(ref, "day", 2)
    d_clamped = tracker.browse_period(ref, "day", 10)  # Cannot go earlier than Dec 21 (offset 2)
    assert d0["label"].startswith("Today")
    assert d0["summary"].net_eur == pytest.approx(1.20)
    assert d1["label"].startswith("Yesterday")
    assert d1["summary"].net_eur == pytest.approx(0.80)
    assert d2["summary"].net_eur == pytest.approx(0.40)
    assert d_clamped["offset"] == 2
    assert d_clamped["max_offset"] == 2
    assert len(d0["recent"]) == 3  # Only shows the 3 days with data, not empty days before install

    w0 = tracker.browse_period(ref, "week", 0)
    assert w0["label"].startswith("This Week")
    assert w0["summary"].net_eur == pytest.approx(2.40)
    # All 3 days are in the current week -> cannot step back to Last Week (clamped at 0)
    w1 = tracker.browse_period(ref, "week", 1)
    assert w1["offset"] == 0
    assert w1["label"].startswith("This Week")

    # Empty tracker cannot step back at all
    empty = SavingsTracker()
    assert empty.max_browse_offset(ref, "day") == 0
    assert empty.browse_period(ref, "day", 5)["offset"] == 0

    m0 = tracker.browse_period(ref, "month", 0)
    assert "December 2026" in m0["label"]
    assert m0["summary"].net_eur == pytest.approx(2.40)

    y0 = tracker.browse_period(ref, "year", 0)
    assert "2026" in y0["label"]
    assert y0["summary"].net_eur == pytest.approx(2.40)

    md = tracker.format_browse_markdown(ref, "day", 1)
    assert "Yesterday" in md
    assert "€0.80" in md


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


def test_backup_atomic_file_io_and_corrupt_rollback(tmp_path: Path) -> None:
    """Verifies atomic disk write/read and ensures corrupt payloads never partially overwrite RAM."""
    fc = HabitForecaster()
    dt = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
    fc.observe(dt, 1200.0)
    sv = SavingsTracker()
    payload = create_backup_payload(fc, sv)

    target = tmp_path / "nested" / "backup.json"
    write_backup_file(target, payload)
    assert target.exists()
    assert not target.with_suffix(".json.tmp").exists()

    loaded = read_backup_file(target)
    assert loaded["schema_version"] == payload["schema_version"]

    with pytest.raises(FileNotFoundError):
        read_backup_file(tmp_path / "missing.json")

    with pytest.raises(ValueError, match="Unsupported backup schema_version"):
        validate_and_restore_backup({**payload, "schema_version": 999}, fc, sv)

    # Atomic rollback: valid habits + corrupt savings date key must NOT overwrite existing fc
    corrupt = {
        **payload,
        "habits": HabitForecaster(habit_window_weeks=8).to_dict(),
        "savings": {"daily": {"not-a-date": {}}},
    }
    with pytest.raises(ValueError):
        validate_and_restore_backup(corrupt, fc, sv)
    assert fc.habit_window_weeks == 4
    assert fc.total_observations == 1
