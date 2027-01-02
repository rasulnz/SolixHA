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
    assert empty.max_browse_offset(ref, "month") == 0
    assert empty.max_browse_offset(ref, "year") == 0
    assert empty.max_browse_offset(ref, "years") == 0
    assert empty.browse_period(ref, "day", 5)["offset"] == 0
    assert empty.browse_period(ref, "month", 5)["offset"] == 0
    assert empty.browse_period(ref, "month", 0)["recent"] == []
    assert empty.browse_period(ref, "year", 0)["recent"] == []
    assert empty.browse_period(ref, "years", 0)["recent"] == []
    assert "No recorded savings history for this period." in empty.format_browse_markdown(ref, "month", 0)

    m0 = tracker.browse_period(ref, "month", 0)
    assert "December 2026" in m0["label"]
    assert m0["summary"].net_eur == pytest.approx(2.40)
    # Month view shows selected month summary and table of all days in that month (Dec 23, 22, 21)
    assert len(m0["recent"]) == 3
    assert m0["recent"][0]["label"] == "2026-12-23"
    assert m0["recent"][0]["summary"].net_eur == pytest.approx(1.20)
    assert m0["recent"][1]["label"] == "2026-12-22"
    assert m0["recent"][1]["summary"].net_eur == pytest.approx(0.80)
    assert m0["recent"][2]["label"] == "2026-12-21"
    assert m0["recent"][2]["summary"].net_eur == pytest.approx(0.40)

    y0 = tracker.browse_period(ref, "year", 0)
    assert "2026" in y0["label"]
    assert y0["summary"].net_eur == pytest.approx(2.40)
    # Year view shows selected year summary and all months (YYYY-MM) in that year
    assert len(y0["recent"]) == 1
    assert y0["recent"][0]["label"] == "2026-12"
    assert y0["recent"][0]["summary"].net_eur == pytest.approx(2.40)

    ys0 = tracker.browse_period(ref, "years", 0)
    assert ys0["label"] == "All Years"
    assert ys0["summary"].net_eur == pytest.approx(2.40)
    # Years view shows all recorded years aggregated from permanent monthly history
    assert len(ys0["recent"]) == 1
    assert ys0["recent"][0]["label"] == "2026"
    assert ys0["recent"][0]["summary"].net_eur == pytest.approx(2.40)

    # HTML table headers reflect period natural sub-breakdown
    md_m = tracker.format_browse_markdown(ref, "month", 0)
    assert "Day" in md_m
    assert "Net €" in md_m
    assert "Gross €" in md_m
    assert "Cycled kWh" in md_m
    assert "2026-12-23" in md_m

    md_y = tracker.format_browse_markdown(ref, "year", 0)
    assert "Month" in md_y
    assert "2026-12" in md_y

    md_ys = tracker.format_browse_markdown(ref, "years", 0)
    assert "Year" in md_ys
    assert "2026" in md_ys

    md = tracker.format_browse_markdown(ref, "day", 1)
    assert "Yesterday" in md
    assert "€0.80" in md


def test_savings_browse_multi_year_and_compacted_history() -> None:
    """Verifies Year and Years views with multi-year and compacted permanent monthly history."""
    tracker = SavingsTracker()
    # Populate historical months in 2024 and 2025 via monthly/daily buckets
    tracker.load_dict(
        {
            "monthly": {
                "2024-01": {"net": 10.0, "gross": 12.0, "deg": 2.0, "shadow": 0.0, "ch_kwh": 50.0, "dis_kwh": 50.0, "n": 300},
                "2024-02": {"net": 15.0, "gross": 18.0, "deg": 3.0, "shadow": 0.0, "ch_kwh": 70.0, "dis_kwh": 70.0, "n": 280},
                "2025-06": {"net": 25.0, "gross": 30.0, "deg": 5.0, "shadow": 0.0, "ch_kwh": 100.0, "dis_kwh": 100.0, "n": 400},
            },
            "daily": {
                "2026-03-10": {"net": 1.5, "gross": 2.0, "deg": 0.5, "shadow": 0.0, "ch_kwh": 10.0, "dis_kwh": 10.0, "n": 96},
                "2026-03-11": {"net": 2.5, "gross": 3.0, "deg": 0.5, "shadow": 0.0, "ch_kwh": 12.0, "dis_kwh": 12.0, "n": 96},
            },
        }
    )
    ref = date(2026, 3, 11)

    # Years view: all recorded years aggregated from permanent monthly + daily history (2026, 2025, 2024)
    ys = tracker.browse_period(ref, "years", 0)
    assert ys["label"] == "All Years"
    assert ys["summary"].net_eur == pytest.approx(54.0)  # 25 (2024) + 25 (2025) + 4.0 (2026)
    assert [r["label"] for r in ys["recent"]] == ["2026", "2025", "2024"]
    assert ys["recent"][0]["summary"].net_eur == pytest.approx(4.0)
    assert ys["recent"][1]["summary"].net_eur == pytest.approx(25.0)
    assert ys["recent"][2]["summary"].net_eur == pytest.approx(25.0)

    # Year view for 2024 (offset 2)
    y_2024 = tracker.browse_period(ref, "year", offset=2)
    assert "2024" in y_2024["label"]
    assert y_2024["summary"].net_eur == pytest.approx(25.0)
    assert len(y_2024["recent"]) == 12  # Full past year shows all 12 months (2024-12..2024-01)
    assert y_2024["recent"][0]["label"] == "2024-12"
    assert y_2024["recent"][-1]["label"] == "2024-01"
    assert y_2024["recent"][-1]["summary"].net_eur == pytest.approx(10.0)

    # Month view for 2026-03 shows the recorded days in that month
    m_mar = tracker.browse_period(ref, "month", offset=0)
    assert "March 2026" in m_mar["label"]
    assert m_mar["summary"].net_eur == pytest.approx(4.0)
    assert len(m_mar["recent"]) == 11  # min_d=1 to max_d=11
    assert m_mar["recent"][0]["label"] == "2026-03-11"
    assert m_mar["recent"][0]["summary"].net_eur == pytest.approx(2.5)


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


def test_savings_format_browse_markdown_no_html_and_pipe_tables() -> None:
    """Verifies format_browse_markdown uses native markdown and pipe tables without raw HTML."""
    tracker = SavingsTracker()
    tracker.record_interval(
        slot_start=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=0.0,
        reconstructed_load_w=2000.0,
        pv_ac_w=0.0,
        battery_charge_w=0.0,
        battery_discharge_w=2000.0,
        buy_price=0.40,
        sell_price=0.30,
        degradation_cost_eur_kwh=0.04,
        shadow_mode=True,
        shadow_planned_savings_eur=0.50,
    )
    ref = date(2026, 12, 23)
    for period in ("day", "week", "month", "year", "years"):
        md = tracker.format_browse_markdown(ref, period=period, offset=0, shadow_mode=True)
        for tag in ("<div", "</div", "<table", "</table", "<tr", "</tr", "<td", "</td", "<th", "</th", "style="):
            assert tag not in md, f"Found forbidden HTML tag '{tag}' in markdown for period {period}: {md}"
        assert "**Net:**" in md
        assert "**Gross:**" in md
        assert "**Degradation:**" in md
        assert "**Cycled:**" in md
        assert "**Shadow:**" in md
        assert "|" in md
        assert "---" in md

    empty = SavingsTracker()
    empty_md = empty.format_browse_markdown(ref, "month", 0)
    for tag in ("<div", "</div", "<table", "</table", "<tr", "</tr", "<td", "</td", "<th", "</th", "style="):
        assert tag not in empty_md
    assert "No recorded savings history for this period." in empty_md


def test_savings_format_browse_markdown_negative_shadow_and_archived_month() -> None:
    """Shows negative shadow values even when shadow_mode=False, and notes archived (>400d) months."""
    tracker = SavingsTracker()
    tracker.record_interval(
        slot_start=datetime(2026, 12, 28, 3, 0, tzinfo=UTC),
        duration_hours=1.0,
        p1_net_w=2000.0,
        reconstructed_load_w=0.0,
        pv_ac_w=0.0,
        battery_charge_w=2000.0,
        battery_discharge_w=0.0,
        buy_price=0.20,
        sell_price=0.05,
        degradation_cost_eur_kwh=0.025,
        shadow_mode=True,
        shadow_planned_savings_eur=-0.76,
    )
    # Even after switching to live mode (shadow_mode=False), negative shadow history stays visible
    md_neg = tracker.format_browse_markdown(
        date(2026, 12, 28), period="month", offset=0, shadow_mode=False
    )
    assert "**Shadow:** €-0.76" in md_neg
    assert "Shadow €" in md_neg

    # Archived >400d monthly rollup must NOT falsely say "No recorded savings history"
    archived = SavingsTracker()
    archived.load_dict(
        {
            "daily": {},
            "monthly": {
                "2025-01": {
                    "net": 42.5,
                    "gross": 48.0,
                    "deg": 5.5,
                    "shadow": 0.0,
                    "ch_kwh": 95.0,
                    "dis_kwh": 90.0,
                    "n": 2976,
                }
            },
        }
    )
    # Browse back from 2026-12 to 2025-01 (offset = 23 months)
    md_arch = archived.format_browse_markdown(
        date(2026, 12, 31), period="month", offset=23, shadow_mode=False
    )
    assert "**Net:** €42.50" in md_arch
    assert "Daily breakdown archived (> 400 days)" in md_arch
    assert "No recorded savings history" not in md_arch


def test_mark_to_market_shadow_savings_prevents_soc_drawdown_inflation_and_cancels_on_full_cycle() -> None:
    """Shadow P&L deducts stored energy drawn down (e.g. 50%->30%) and cancels to €0 over a full cycle."""
    import math

    from custom_components.solix_optimizer.savings import compute_mark_to_market_shadow_savings

    rte = 0.85
    eta = math.sqrt(rte)
    deg = 0.025
    term_price = 0.24  # reference mid-day value

    # 1. Pure drawdown (e.g. day starts at 50% and discharges 1.0 kWh AC at €0.33/kWh peak):
    #    Raw cashflow = +€0.33 - €0.025 wear = +€0.305, which would falsely treat yesterday's
    #    stored energy as free. Mark-to-market deducts (1.0/eta) * (0.24 - 0.025) * eta = €0.215,
    #    leaving ONLY the true spread (+€0.090).
    drawdown_pnl = compute_mark_to_market_shadow_savings(
        baseline_cost_eur=0.33,
        slot_cost_eur=0.025,
        charge_w=0.0,
        discharge_w=4000.0,
        duration_hours=0.25,
        round_trip_efficiency=rte,
        terminal_price_eur_kwh=term_price,
        degradation_cost_eur_kwh=deg,
    )
    assert drawdown_pnl == pytest.approx(0.09, abs=1e-4)

    # 2. Full cycle: charge enough AC energy (+1.0 kWh DC stored) at €0.18/kWh,
    #    then discharge that exact 1.0 kWh DC (-1.0 kWh DC -> eta kWh AC) at €0.33/kWh.
    #    Mark-to-market inventory adjustments must cancel to €0.00, leaving exact cashflow profit.
    ch_ac_kwh = 1.0 / eta
    dis_ac_kwh = 1.0 * eta
    ch_slot_cost = ch_ac_kwh * (0.18 + deg)
    dis_baseline_cost = dis_ac_kwh * 0.33
    dis_slot_cost = dis_ac_kwh * deg

    ch_pnl = compute_mark_to_market_shadow_savings(
        baseline_cost_eur=0.0,
        slot_cost_eur=ch_slot_cost,
        charge_w=ch_ac_kwh * 4000.0,
        discharge_w=0.0,
        duration_hours=0.25,
        round_trip_efficiency=rte,
        terminal_price_eur_kwh=term_price,
        degradation_cost_eur_kwh=deg,
    )
    dis_pnl = compute_mark_to_market_shadow_savings(
        baseline_cost_eur=dis_baseline_cost,
        slot_cost_eur=dis_slot_cost,
        charge_w=0.0,
        discharge_w=dis_ac_kwh * 4000.0,
        duration_hours=0.25,
        round_trip_efficiency=rte,
        terminal_price_eur_kwh=term_price,
        degradation_cost_eur_kwh=deg,
    )
    exact_cashflow_cycle_profit = (0.0 - ch_slot_cost) + (dis_baseline_cost - dis_slot_cost)
    assert (ch_pnl + dis_pnl) == pytest.approx(exact_cashflow_cycle_profit, abs=1e-6)

