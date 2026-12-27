"""Unit tests for Home Assistant Recorder history/statistics load forecast backfill."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from custom_components.solix_optimizer.const import (
    DEFAULT_FALLBACK_LOAD_W,
    MIN_HABIT_BOOTSTRAP_OBSERVATIONS,
    PV_COUPLING_AC,
    PV_COUPLING_DC_BATTERY,
)
from custom_components.solix_optimizer.forecaster import (
    BackfillSensorConfig,
    HabitForecaster,
    backfill_forecaster_from_recorder_data,
    bucket_state_history_to_15m,
    bucket_statistics_to_15m,
)


@dataclass
class _FakeHAState:
    """Minimal stand-in for Home Assistant's State / LazyState object."""

    state: str
    last_updated: datetime
    attributes: dict[str, str] | None = None


def _true_household_profile_w(local_dt: datetime) -> float:
    """Realistic deterministic Dutch household profile (weekday vs weekend)."""
    hour = local_dt.hour
    is_weekend = local_dt.weekday() >= 5
    if 0 <= hour < 7:
        return 300.0
    if 17 <= hour < 20:
        return 1800.0 if not is_weekend else 1400.0
    return 650.0 if is_weekend else 500.0


def _build_synthetic_hourly_statistics(
    start_local: datetime,
    num_days: int,
    *,
    p1_unit_kw: bool = False,
    include_pv: bool = True,
    include_battery: bool = True,
    missing_hours: set[int] | None = None,
) -> dict[str, list[dict[str, object]]]:
    """Generate realistic hourly Recorder statistics with battery & PV disturbances."""
    p1_rows: list[dict[str, object]] = []
    pv_rows: list[dict[str, object]] = []
    batt_rows: list[dict[str, object]] = []

    total_hours = num_days * 24
    for h in range(total_hours):
        if missing_hours and h in missing_hours:
            continue
        dt_local = start_local + timedelta(hours=h)
        dt_utc = dt_local.astimezone(UTC)
        hour = dt_local.hour

        true_load_w = _true_household_profile_w(dt_local)
        pv_w = 1200.0 if (include_pv and 10 <= hour < 15) else 0.0
        # Battery charges overnight (+2000 W) and discharges in evening (-1500 W)
        if include_battery and 2 <= hour < 4:
            batt_w = 2000.0
        elif include_battery and 17 <= hour < 20:
            batt_w = -1500.0
        else:
            batt_w = 0.0

        # P1 net = gross_load - pv_ac + batt_ac
        p1_net_w = true_load_w - pv_w + batt_w
        p1_val = p1_net_w / 1000.0 if p1_unit_kw else p1_net_w

        start_ts = dt_utc.timestamp()
        end_ts = (dt_utc + timedelta(hours=1)).timestamp()
        p1_rows.append({"start": start_ts, "end": end_ts, "mean": p1_val})
        if include_pv:
            pv_rows.append({"start": start_ts, "end": end_ts, "mean": pv_w})
        if include_battery:
            batt_rows.append({"start": start_ts, "end": end_ts, "mean": batt_w})

    stats: dict[str, list[dict[str, object]]] = {"sensor.p1_net": p1_rows}
    if include_pv:
        stats["sensor.pv_power"] = pv_rows
    if include_battery:
        stats["sensor.battery_power"] = batt_rows
    return stats


def test_backfill_full_14_day_history_seeds_realistic_today_and_tomorrow_forecasts() -> None:
    """Full 14-day Recorder history strips battery & PV and immediately seeds forecasts."""
    tz_cet = timezone(timedelta(hours=1))
    end_local = datetime(2026, 12, 27, 0, 0, tzinfo=tz_cet)  # Sunday 00:00 local
    start_local = end_local - timedelta(days=14)

    stats = _build_synthetic_hourly_statistics(start_local, num_days=14, p1_unit_kw=True)
    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        pv_entity="sensor.pv_power",
        battery_power_entities=("sensor.battery_power",),
        pv_coupling_mode=PV_COUPLING_AC,
        entity_units={
            "sensor.p1_net": "kW",
            "sensor.pv_power": "W",
            "sensor.battery_power": "W",
        },
    )

    fc = HabitForecaster()
    assert fc.needs_backfill() is True

    inserted = backfill_forecaster_from_recorder_data(
        forecaster=fc,
        sensor_config=cfg,
        start_time=start_local,
        end_time=end_local,
        statistics=stats,
        local_tz=tz_cet,
    )

    assert inserted == 14 * 96
    assert fc.total_observations == 14 * 96
    assert fc.is_bootstrapped is True
    assert fc.is_dirty is True
    assert fc.needs_backfill() is False

    # Today (Sunday) and Tomorrow (Monday) 15-min forecast horizon should immediately reflect
    # reconstructed household load (not the 450 W fallback, and unaffected by battery/PV swings)
    today_night = datetime(2026, 12, 27, 3, 0, tzinfo=tz_cet)  # battery was charging +2000 W
    today_noon = datetime(2026, 12, 27, 12, 0, tzinfo=tz_cet)  # PV was producing 1200 W
    today_evening = datetime(2026, 12, 27, 18, 0, tzinfo=tz_cet)  # Sunday evening (1400 W)
    tomorrow_evening = datetime(2026, 12, 28, 18, 0, tzinfo=tz_cet)  # Monday evening (1800 W)

    intervals = [
        (dt.astimezone(UTC), (dt + timedelta(minutes=15)).astimezone(UTC))
        for dt in (today_night, today_noon, today_evening, tomorrow_evening)
    ]
    preds = fc.forecast_horizon(intervals, now=end_local)

    assert preds[0] == pytest.approx(300.0, abs=15.0)
    assert preds[1] == pytest.approx(650.0, abs=15.0)
    assert preds[2] == pytest.approx(1400.0, abs=15.0)
    assert preds[3] == pytest.approx(1800.0, abs=15.0)


def test_backfill_split_p1_separate_battery_and_dc_pv_coupling() -> None:
    """Reconstructs gross load with split P1 import/export, separate batt sensors, and DC PV."""
    start_utc = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)

    # Hour 12: gross=900W, batt discharging 600W -> P1 import=300W, export=0W.
    # DC PV=1500W must NOT be added to P1 net because PV is DC-coupled in battery.
    # Hour 13: gross=700W, batt charging 1300W -> P1 import=2000W, export=0W.
    stats = {
        "sensor.p1_import": [
            {"start": start_utc.timestamp(), "mean": 300.0},
            {"start": (start_utc + timedelta(hours=1)).timestamp(), "mean": 2000.0},
        ],
        "sensor.p1_export": [
            {"start": start_utc.timestamp(), "mean": 0.0},
            {"start": (start_utc + timedelta(hours=1)).timestamp(), "mean": 0.0},
        ],
        "sensor.pv_dc": [
            {"start": start_utc.timestamp(), "mean": 1500.0},
            {"start": (start_utc + timedelta(hours=1)).timestamp(), "mean": 1500.0},
        ],
        "sensor.batt_charge": [
            {"start": start_utc.timestamp(), "mean": 0.0},
            {"start": (start_utc + timedelta(hours=1)).timestamp(), "mean": 1300.0},
        ],
        "sensor.batt_discharge": [
            {"start": start_utc.timestamp(), "mean": 600.0},
            {"start": (start_utc + timedelta(hours=1)).timestamp(), "mean": 0.0},
        ],
    }
    cfg = BackfillSensorConfig(
        p1_import_entity="sensor.p1_import",
        p1_export_entity="sensor.p1_export",
        pv_entity="sensor.pv_dc",
        battery_charge_entities=("sensor.batt_charge",),
        battery_discharge_entities=("sensor.batt_discharge",),
        pv_coupling_mode=PV_COUPLING_DC_BATTERY,
    )

    fc = HabitForecaster()
    inserted = backfill_forecaster_from_recorder_data(
        fc, cfg, start_utc, end_utc, statistics=stats, local_tz=UTC
    )
    assert inserted == 8
    assert fc.predict_slot_baseline(start_utc) == pytest.approx(900.0, abs=1.0)
    assert fc.predict_slot_baseline(start_utc + timedelta(hours=1)) == pytest.approx(700.0, abs=1.0)


def test_backfill_partial_history_two_days_and_missing_auxiliary_sensors() -> None:
    """Partial 2-day history with gaps and missing PV/battery still seeds useful baselines."""
    tz_cet = timezone(timedelta(hours=1))
    # Monday Dec 21 & Tuesday Dec 22 only (missing hours 5 and 6 on Monday)
    start_local = datetime(2026, 12, 21, 0, 0, tzinfo=tz_cet)
    end_local = start_local + timedelta(days=2)

    stats = _build_synthetic_hourly_statistics(
        start_local,
        num_days=2,
        include_pv=False,
        include_battery=False,
        missing_hours={5, 6},
    )
    # Include an explicit None mean row to verify graceful skipping
    stats["sensor.p1_net"].append(
        {"start": (start_local + timedelta(hours=5)).astimezone(UTC).timestamp(), "mean": None}
    )

    # Configured PV and battery entities exist in config, but Recorder has no rows for them yet
    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        pv_entity="sensor.pv_power",
        battery_power_entities=("sensor.battery_power",),
    )

    fc = HabitForecaster()
    inserted = backfill_forecaster_from_recorder_data(
        fc, cfg, start_local, end_local, statistics=stats, local_tz=tz_cet
    )

    # 48 hours - 2 missing hours = 46 hours = 184 15-min slots
    assert inserted == 46 * 4
    assert fc.is_bootstrapped is True

    # Wednesday (never directly observed!) still gets realistic evening & night curve via weekday prior
    wed_night = datetime(2026, 12, 23, 2, 0, tzinfo=tz_cet)
    wed_evening = datetime(2026, 12, 23, 18, 0, tzinfo=tz_cet)
    assert fc.predict_slot_baseline(wed_night) == pytest.approx(300.0, abs=10.0)
    assert fc.predict_slot_baseline(wed_evening) == pytest.approx(1800.0, abs=10.0)


def test_backfill_empty_and_invalid_history_falls_back_to_defaults() -> None:
    """Empty or unavailable Recorder history does not crash, does not mark bootstrapped, and uses fallback."""
    start_utc = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        pv_entity="sensor.pv_power",
        battery_power_entities=("sensor.battery_power",),
    )

    fc = HabitForecaster()
    inserted = backfill_forecaster_from_recorder_data(
        fc,
        cfg,
        start_utc,
        end_utc,
        statistics={"sensor.p1_net": [{"start": start_utc.timestamp(), "mean": None}]},
        state_history={
            "sensor.p1_net": [
                _FakeHAState("unknown", start_utc),
                _FakeHAState("unavailable", start_utc + timedelta(hours=1)),
            ]
        },
        local_tz=UTC,
    )

    assert inserted == 0
    assert fc.total_observations == 0
    assert fc.is_bootstrapped is False
    assert fc.is_dirty is False
    assert fc.needs_backfill() is True

    # Forecast gracefully falls back to DEFAULT_FALLBACK_LOAD_W
    pred = fc.predict_slot_baseline(end_utc)
    assert pred == pytest.approx(DEFAULT_FALLBACK_LOAD_W)


def test_backfill_state_history_fallback_and_5min_statistics() -> None:
    """Sensors without Long-Term Statistics fall back cleanly to Recorder state history."""
    start_utc = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 22, 19, 0, tzinfo=UTC)

    # P1 has 5-minute statistics (18:00..18:15 -> mean of 1000, 1300, 1600 = 1300 W)
    # and 18:15..18:30 -> 1500 W.
    stats = {
        "sensor.p1_net": [
            {
                "start": start_utc.timestamp(),
                "end": (start_utc + timedelta(minutes=5)).timestamp(),
                "mean": 1000.0,
            },
            {
                "start": (start_utc + timedelta(minutes=5)).timestamp(),
                "end": (start_utc + timedelta(minutes=10)).timestamp(),
                "mean": 1300.0,
            },
            {
                "start": (start_utc + timedelta(minutes=10)).timestamp(),
                "end": (start_utc + timedelta(minutes=15)).timestamp(),
                "mean": 1600.0,
            },
            {
                "start": (start_utc + timedelta(minutes=15)).timestamp(),
                "end": (start_utc + timedelta(minutes=30)).timestamp(),
                "mean": 1500.0,
            },
        ]
    }
    # Battery has NO statistics, only Recorder state history:
    # -0.5 kW (-500 W discharging) for 18:00..18:15, then unavailable for 18:15..18:30
    state_history = {
        "sensor.battery_power": [
            _FakeHAState("-0.5", start_utc - timedelta(minutes=5), {"unit_of_measurement": "kW"}),
            {"state": "unavailable", "last_updated": (start_utc + timedelta(minutes=15)).isoformat()},
        ]
    }

    stat_buckets = bucket_statistics_to_15m(stats, {}, start_utc, end_utc)
    hist_buckets = bucket_state_history_to_15m(state_history, {}, start_utc, end_utc)
    slot_0 = int(start_utc.timestamp())
    slot_1 = slot_0 + 900
    assert stat_buckets[slot_0]["sensor.p1_net"] == pytest.approx(1300.0)
    assert hist_buckets[slot_0]["sensor.battery_power"] == pytest.approx(-500.0)
    assert slot_1 not in hist_buckets

    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        battery_power_entities=("sensor.battery_power",),
    )
    fc = HabitForecaster()
    inserted = backfill_forecaster_from_recorder_data(
        fc,
        cfg,
        start_utc,
        end_utc,
        statistics=stats,
        state_history=state_history,
        local_tz=UTC,
    )
    assert inserted == 2
    # Slot 0: P1=1300 W, battery=-500 W (discharging 500 W) -> gross load = 1300 - (-500) = 1800 W
    assert fc.predict_slot_baseline(start_utc) == pytest.approx(1800.0, abs=1.0)
    # Slot 1: P1=1500 W, battery unavailable (defaults to 0 W) -> gross load = 1500 W
    assert fc.predict_slot_baseline(start_utc + timedelta(minutes=15)) == pytest.approx(
        1500.0, abs=1.0
    )


def test_backfill_is_idempotent_on_repeated_runs() -> None:
    """Running backfill twice on the same history inserts 0 duplicates and leaves state identical."""
    tz_cet = timezone(timedelta(hours=1))
    end_local = datetime(2026, 12, 27, 0, 0, tzinfo=tz_cet)
    start_local = end_local - timedelta(days=7)

    stats = _build_synthetic_hourly_statistics(start_local, num_days=7)
    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        pv_entity="sensor.pv_power",
        battery_power_entities=("sensor.battery_power",),
    )

    fc = HabitForecaster()
    first = backfill_forecaster_from_recorder_data(
        fc, cfg, start_local, end_local, statistics=stats, local_tz=tz_cet
    )
    assert first == 7 * 96
    fc.mark_saved()
    snapshot_after_first = fc.to_dict()

    second = backfill_forecaster_from_recorder_data(
        fc, cfg, start_local, end_local, statistics=stats, local_tz=tz_cet
    )
    assert second == 0
    assert fc.is_dirty is False
    assert fc.to_dict() == snapshot_after_first


def test_backfill_does_not_overwrite_newer_live_observations_and_live_takes_over() -> None:
    """Backfill skips slots with live SolixFlow records and timestamps >= first_live_ts."""
    tz_cet = timezone(timedelta(hours=1))
    # Live SolixFlow started running on Sunday Dec 27 at 18:00 and collected 4 live slots (18:00..18:45)
    live_start = datetime(2026, 12, 27, 18, 0, tzinfo=tz_cet)
    fc = HabitForecaster()
    for m in (0, 15, 30, 45):
        fc.observe(live_start.replace(minute=m), 2500.0)

    assert fc.total_observations == 4
    assert fc.first_live_ts == pytest.approx(live_start.timestamp())
    assert fc.needs_backfill() is True  # 4 < MIN_HABIT_BOOTSTRAP_OBSERVATIONS

    # Now backfill runs with 14 days of Recorder history up to Sunday Dec 27 20:00
    # (includes older Sundays at 18:00 with 1400 W AND overlapping Dec 27 18:00..19:45!)
    end_local = datetime(2026, 12, 27, 20, 0, tzinfo=tz_cet)
    start_local = end_local - timedelta(days=14)
    stats = _build_synthetic_hourly_statistics(start_local, num_days=14)
    cfg = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        pv_entity="sensor.pv_power",
        battery_power_entities=("sensor.battery_power",),
    )

    inserted = backfill_forecaster_from_recorder_data(
        fc, cfg, start_local, end_local, statistics=stats, local_tz=tz_cet
    )
    assert inserted > 0
    assert fc.is_bootstrapped is True

    # Sunday 18:00..18:45 MUST retain its exact live observation (2500 W, count=1) — NOT overwritten!
    sun_dow = live_start.weekday()
    for idx in range(18 * 4, 19 * 4):
        assert fc._dow[sun_dow][idx].count == 1
        assert fc._dow[sun_dow][idx].mean_w == pytest.approx(2500.0)

    # Within [Dec 13 20:00, Dec 27 20:00), two Sunday 19:00 hours exist (Dec 20 & Dec 27).
    # Dec 27 19:00 is >= first_live_ts so it is skipped; only Dec 20 19:00 is seeded (count == 1).
    assert fc._dow[sun_dow][19 * 4].count == 1
    assert fc._dow[sun_dow][19 * 4].mean_w == pytest.approx(1400.0, abs=10.0)

    # Monday 18:00 (previously empty) WAS seeded with Monday's 1800 W profile!
    mon_evening = datetime(2026, 12, 28, 18, 0, tzinfo=tz_cet)
    assert fc.predict_slot_baseline(mon_evening) == pytest.approx(1800.0, abs=15.0)

    # As SolixFlow continues running live, new live observations naturally take over and refine
    for week in range(1, 10):
        fc.observe(mon_evening + timedelta(weeks=week), 950.0)
    assert fc.predict_slot_baseline(mon_evening) < 1150.0


def test_needs_backfill_threshold_and_serialization_backwards_compatibility() -> None:
    """needs_backfill respects minimum observation threshold and serialization is backwards-compatible."""
    fc = HabitForecaster()
    assert fc.needs_backfill(MIN_HABIT_BOOTSTRAP_OBSERVATIONS) is True

    # Populate below threshold -> still needs backfill
    base = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    for i in range(10):
        fc.observe(base + timedelta(minutes=15 * i), 500.0)
    assert fc.needs_backfill(MIN_HABIT_BOOTSTRAP_OBSERVATIONS) is True
    assert fc.needs_backfill(min_observations=10) is False

    # Round-trip preserves first_live_ts
    payload = fc.to_dict()
    assert payload["first_live_ts"] == pytest.approx(base.timestamp())

    restored = HabitForecaster()
    restored.load_dict(payload)
    assert restored.first_live_ts == pytest.approx(base.timestamp())

    # Legacy payloads without first_live_ts still load cleanly
    payload.pop("first_live_ts")
    legacy = HabitForecaster()
    legacy.load_dict(payload)
    assert legacy.first_live_ts is None
    assert legacy.total_observations == 10
