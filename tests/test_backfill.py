"""Unit tests for Home Assistant Recorder history/statistics load forecast backfill."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from custom_components.solix_optimizer.const import (
    DEFAULT_FALLBACK_LOAD_W,
    MIN_HABIT_BOOTSTRAP_OBSERVATIONS,
    PRICING_MODE_SPOT_FORMULA,
    PV_COUPLING_AC,
    PV_COUPLING_DC_BATTERY,
)
from custom_components.solix_optimizer.forecaster import (
    BackfillSensorConfig,
    ChartHistoryBackfillConfig,
    HabitForecaster,
    backfill_forecaster_from_recorder_data,
    bucket_state_history_to_15m,
    bucket_statistics_to_15m,
    entities_needing_state_history_fallback,
    merge_chart_history_slots,
    reconstruct_chart_history_slots,
)
from custom_components.solix_optimizer.price_adapter import TariffConfig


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


def test_entities_needing_state_history_fallback_detects_missing_and_partial_lts() -> None:
    """Missing LTS sensors and sensors whose LTS starts late both trigger state-history fallback."""
    coverage_start = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    statistics = {
        # Full 7-day coverage starting right at coverage_start -> no fallback needed
        "sensor.full_lts": [
            {"start": coverage_start.timestamp(), "mean": 400.0},
            {"start": (coverage_start + timedelta(days=6)).timestamp(), "mean": 450.0},
        ],
        # Partial LTS starting 6 days late (e.g. yesterday 18:00 only) -> needs fallback
        "sensor.partial_lts": [
            {"start": (coverage_start + timedelta(days=6, hours=18)).timestamp(), "mean": 195.0},
        ],
        # Empty list -> needs fallback
        "sensor.empty_lts": [],
    }
    needed = entities_needing_state_history_fallback(
        ["sensor.full_lts", "sensor.partial_lts", "sensor.empty_lts", "sensor.absent_lts"],
        statistics,
        coverage_start,
    )
    assert needed == ["sensor.absent_lts", "sensor.empty_lts", "sensor.partial_lts"]


def test_chart_history_backfill_from_state_history_enables_multi_day_browsing() -> None:
    """Sensors without Long-Term Statistics still backfill 7 past days via Recorder state history."""
    tz_cet = timezone(timedelta(hours=1))
    now_local = datetime(2026, 12, 24, 10, 0, tzinfo=tz_cet)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)

    # Build 7 days + Today morning of raw Recorder state history (NO LTS rows at all)
    p1_states: list[_FakeHAState] = []
    batt_states: list[_FakeHAState] = []
    soc_states: list[_FakeHAState] = []
    pv_states: list[_FakeHAState] = []
    price_states: list[_FakeHAState] = []

    cursor = start_local
    while cursor < now_local:
        if 2 <= cursor.hour < 4:
            # Grid charging at 2000 W (home load 400 W -> P1 = 2400 W = 2.4 kW)
            p1_states.append(_FakeHAState("2.4", cursor, {"unit_of_measurement": "kW"}))
            batt_states.append(_FakeHAState("2000", cursor, {"unit_of_measurement": "W"}))
            soc_states.append(_FakeHAState("62.5", cursor, {"unit_of_measurement": "%"}))
            pv_states.append(_FakeHAState("0", cursor, {"unit_of_measurement": "W"}))
            price_states.append(_FakeHAState("120.0", cursor, {"unit_of_measurement": "EUR/MWh"}))
        elif 18 <= cursor.hour < 20:
            # Evening discharge to home + export: load 800 W, batt -1500 W -> P1 = -700 W (-0.7 kW)
            p1_states.append(_FakeHAState("-0.7", cursor, {"unit_of_measurement": "kW"}))
            batt_states.append(_FakeHAState("-1500", cursor, {"unit_of_measurement": "W"}))
            soc_states.append(_FakeHAState("40.0", cursor, {"unit_of_measurement": "%"}))
            pv_states.append(_FakeHAState("0", cursor, {"unit_of_measurement": "W"}))
            price_states.append(_FakeHAState("380.0", cursor, {"unit_of_measurement": "EUR/MWh"}))
        else:
            # Idle grid import 300 W (0.3 kW)
            p1_states.append(_FakeHAState("0.3", cursor, {"unit_of_measurement": "kW"}))
            batt_states.append(_FakeHAState("0", cursor, {"unit_of_measurement": "W"}))
            soc_states.append(_FakeHAState("25.0", cursor, {"unit_of_measurement": "%"}))
            pv_states.append(_FakeHAState("0", cursor, {"unit_of_measurement": "W"}))
            price_states.append(_FakeHAState("200.0", cursor, {"unit_of_measurement": "EUR/MWh"}))
        cursor += timedelta(hours=1)

    cfg = ChartHistoryBackfillConfig(
        sensors=BackfillSensorConfig(
            p1_net_entity="sensor.p1_net",
            pv_entity="sensor.pv_power",
            battery_power_entities=("sensor.battery_power",),
            entity_units={
                "sensor.p1_net": "kW",
                "sensor.pv_power": "W",
                "sensor.battery_power": "W",
            },
        ),
        battery_soc_entities=("sensor.battery_soc",),
        price_buy_entity="sensor.nordpool_price",
        tariff=TariffConfig(
            pricing_mode=PRICING_MODE_SPOT_FORMULA,
            vat_rate=0.21,
            energy_tax_ex_vat=0.10,
            buy_fee_ex_vat=0.02,
            sell_fee_ex_vat=0.01,
        ),
        fallback_soc_pct=5.0,
        extra_entity_units={
            "sensor.battery_soc": "%",
            "sensor.nordpool_price": "EUR/MWh",
        },
    )

    slots_by_day = reconstruct_chart_history_slots(
        config=cfg,
        start_time=start_local,
        end_time=now_local,
        statistics={},
        state_history={
            "sensor.p1_net": p1_states,
            "sensor.battery_power": batt_states,
            "sensor.battery_soc": soc_states,
            "sensor.pv_power": pv_states,
            "sensor.nordpool_price": price_states,
        },
        local_tz=tz_cet,
    )

    # All 7 past days (Dec 17..Dec 23) AND Today (Dec 24 morning) are reconstructed!
    expected_past_days = [
        (now_local.date() - timedelta(days=d)).isoformat() for d in range(1, 8)
    ]
    for day_str in expected_past_days:
        assert day_str in slots_by_day
        assert len(slots_by_day[day_str]) == 96

    # Check 3 days ago (Dec 21) charging & discharging slots have real battery & SoC & price data
    dec21 = slots_by_day["2026-12-21"]
    charge_slot = dec21[datetime(2026, 12, 21, 2, 0, tzinfo=tz_cet).isoformat()]
    assert charge_slot["action"] == "charge"
    assert charge_slot["grid_charge_w"] == 2000
    assert charge_slot["soc_pct"] == pytest.approx(62.5)
    assert charge_slot["buy_price"] > 0.25  # (0.12 + 0.10 + 0.02) * 1.21

    export_slot = dec21[datetime(2026, 12, 21, 18, 0, tzinfo=tz_cet).isoformat()]
    assert export_slot["action"] == "discharge_export"
    assert export_slot["self_consumption_w"] == -800
    assert export_slot["export_w"] == -700
    assert export_slot["soc_pct"] == pytest.approx(40.0)


def test_chart_history_backfill_issue5_partial_yesterday_lts_and_missing_battery_lts() -> None:
    """Reproduces Issue #5: partial yesterday LTS + state history restores older days & battery metrics."""
    tz_cet = timezone(timedelta(hours=1))
    now_local = datetime(2026, 12, 24, 9, 0, tzinfo=tz_cet)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)

    # LTS only has P1 starting Dec 23 18:00 (no battery, no SoC, no earlier days!)
    partial_lts = {
        "sensor.p1_net": [
            {
                "start": datetime(2026, 12, 23, h, 0, tzinfo=tz_cet).timestamp(),
                "mean": 195.0,
            }
            for h in range(18, 24)
        ]
    }
    # Raw state history has 4 days (Dec 20..Dec 23) for P1 (updating every 3h while HA is online),
    # plus battery power and SoC
    hist_start = datetime(2026, 12, 20, 0, 0, tzinfo=tz_cet)
    dec23_18 = datetime(2026, 12, 23, 18, 0, tzinfo=tz_cet)
    p1_hist = [
        _FakeHAState("500", hist_start + timedelta(hours=h))
        for h in range(0, 90, 3)
    ] + [
        _FakeHAState("195", dec23_18 + timedelta(hours=h))
        for h in range(0, 6, 3)
    ]
    state_history = {
        "sensor.p1_net": p1_hist,
        "sensor.battery_power": [
            _FakeHAState("-400", hist_start),
            _FakeHAState("0", dec23_18),
        ],
        "sensor.battery_soc": [
            _FakeHAState("55.0", hist_start),
            _FakeHAState("5.0", dec23_18),
        ],
    }

    cfg = ChartHistoryBackfillConfig(
        sensors=BackfillSensorConfig(
            p1_net_entity="sensor.p1_net",
            battery_power_entities=("sensor.battery_power",),
        ),
        battery_soc_entities=("sensor.battery_soc",),
        fallback_soc_pct=5.0,
    )

    slots_by_day = reconstruct_chart_history_slots(
        config=cfg,
        start_time=start_local,
        end_time=now_local,
        statistics=partial_lts,
        state_history=state_history,
        local_tz=tz_cet,
    )

    # Days Dec 20..Dec 23 are all populated, while Dec 17..Dec 19 (no history) are NOT fabricated
    assert "2026-12-19" not in slots_by_day
    for day_str in ("2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"):
        assert len(slots_by_day[day_str]) == 96

    # Earlier yesterday (Dec 23 12:00) has real battery self-consumption & 55% SoC (not flat 5% / 0 W!)
    noon_yest = slots_by_day["2026-12-23"][datetime(2026, 12, 23, 12, 0, tzinfo=tz_cet).isoformat()]
    assert noon_yest["action"] == "self_consumption"
    assert noon_yest["self_consumption_w"] == -400
    assert noon_yest["soc_pct"] == pytest.approx(55.0)


def test_merge_chart_history_protects_live_slots_replaces_placeholders_and_is_idempotent() -> None:
    """merge_chart_history_slots never overwrites live telemetry, replaces placeholders, and is idempotent."""
    tz_cet = timezone(timedelta(hours=1))
    slot_live_key = datetime(2026, 12, 23, 19, 0, tzinfo=tz_cet).isoformat()
    slot_live_export_idle_key = datetime(2026, 12, 23, 14, 0, tzinfo=tz_cet).isoformat()
    slot_placeholder_key = datetime(2026, 12, 24, 8, 0, tzinfo=tz_cet).isoformat()
    slot_missing_key = datetime(2026, 12, 21, 10, 0, tzinfo=tz_cet).isoformat()

    existing: dict[str, dict[str, dict[str, object]]] = {
        "2026-12-23": {
            # Legacy live slot (no `source` field, non-zero grid import) -> MUST be protected
            slot_live_key: {
                "start": slot_live_key,
                "action": "idle",
                "solar_charge_w": 0,
                "grid_charge_w": 0,
                "self_consumption_w": 0,
                "export_w": 0,
                "grid_import_w": 195,
                "target_w": 0,
                "soc_start_pct": 5.0,
                "soc_pct": 5.0,
                "buy_price": 0.31,
                "sell_price": 0.14,
            },
            # New live slot where solar surplus caused idle + 0 W grid import -> MUST be protected
            slot_live_export_idle_key: {
                "start": slot_live_export_idle_key,
                "action": "idle",
                "solar_charge_w": 0,
                "grid_charge_w": 0,
                "self_consumption_w": 0,
                "export_w": 0,
                "grid_import_w": 0,
                "target_w": 0,
                "soc_start_pct": 100.0,
                "soc_pct": 100.0,
                "buy_price": 0.20,
                "sell_price": 0.08,
                "source": "live",
            },
        },
        "2026-12-24": {
            # Price-only placeholder for earlier Today -> MUST be replaced while keeping exact price
            slot_placeholder_key: {
                "start": slot_placeholder_key,
                "action": "idle",
                "solar_charge_w": 0,
                "grid_charge_w": 0,
                "self_consumption_w": 0,
                "export_w": 0,
                "grid_import_w": 0,
                "target_w": 0,
                "soc_start_pct": 5.0,
                "soc_pct": 5.0,
                "buy_price": 0.275,
                "sell_price": 0.115,
                "placeholder": True,
            }
        },
    }

    backfilled = {
        "2026-12-23": {
            slot_live_key: {
                "start": slot_live_key,
                "action": "charge",
                "grid_charge_w": 1500,
                "grid_import_w": 1700,
                "soc_start_pct": 50.0,
                "soc_pct": 50.0,
                "buy_price": 0.20,
                "sell_price": 0.10,
                "source": "backfill",
            },
            slot_live_export_idle_key: {
                "start": slot_live_export_idle_key,
                "action": "idle",
                "grid_import_w": 999,
                "soc_start_pct": 50.0,
                "soc_pct": 50.0,
                "buy_price": 0.20,
                "sell_price": 0.10,
                "source": "backfill",
            },
        },
        "2026-12-24": {
            slot_placeholder_key: {
                "start": slot_placeholder_key,
                "action": "self_consumption",
                "self_consumption_w": -600,
                "grid_import_w": 100,
                "soc_start_pct": 42.0,
                "soc_pct": 42.0,
                "buy_price": 0.0,
                "sell_price": 0.0,
                "source": "backfill",
            }
        },
        "2026-12-21": {
            slot_missing_key: {
                "start": slot_missing_key,
                "action": "idle",
                "grid_import_w": 350,
                "soc_start_pct": 30.0,
                "soc_pct": 30.0,
                "buy_price": 0.22,
                "sell_price": 0.09,
                "source": "backfill",
            }
        },
    }

    first_changed = merge_chart_history_slots(existing, backfilled)
    assert first_changed == 2  # placeholder replaced + older day inserted; 2 live slots untouched

    # Live slots untouched
    assert existing["2026-12-23"][slot_live_key]["grid_import_w"] == 195
    assert existing["2026-12-23"][slot_live_export_idle_key]["grid_import_w"] == 0
    assert existing["2026-12-23"][slot_live_export_idle_key]["source"] == "live"

    # Placeholder replaced with real telemetry while preserving exact Nord Pool prices
    today_slot = existing["2026-12-24"][slot_placeholder_key]
    assert today_slot["action"] == "self_consumption"
    assert today_slot["soc_pct"] == 42.0
    assert today_slot["buy_price"] == 0.275
    assert today_slot["sell_price"] == 0.115
    assert "placeholder" not in today_slot

    # Older day added
    assert existing["2026-12-21"][slot_missing_key]["grid_import_w"] == 350

    # Second run is strictly idempotent (0 changes)
    assert merge_chart_history_slots(existing, backfilled) == 0


def test_chart_history_price_units_cents_and_negative_prices() -> None:
    """Price sensor unit conversion handles ct/kWh, EUR/MWh, and negative wholesale prices."""
    start_utc = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    end_utc = start_utc + timedelta(minutes=30)

    state_history = {
        "sensor.p1_net": [_FakeHAState("500", start_utc)],
        "sensor.price_cents": [
            _FakeHAState("25.0", start_utc, {"unit_of_measurement": "ct/kWh"}),
            _FakeHAState("-5.0", start_utc + timedelta(minutes=15), {"unit_of_measurement": "ct/kWh"}),
        ],
    }
    cfg = ChartHistoryBackfillConfig(
        sensors=BackfillSensorConfig(p1_net_entity="sensor.p1_net"),
        price_buy_entity="sensor.price_cents",
        tariff=TariffConfig(
            pricing_mode=PRICING_MODE_SPOT_FORMULA,
            vat_rate=0.0,
            energy_tax_ex_vat=0.0,
            buy_fee_ex_vat=0.0,
            sell_fee_ex_vat=0.0,
        ),
        extra_entity_units={"sensor.price_cents": "ct/kWh"},
    )
    by_day = reconstruct_chart_history_slots(
        config=cfg,
        start_time=start_utc,
        end_time=end_utc,
        state_history=state_history,
        local_tz=UTC,
    )
    day_slots = by_day["2026-12-22"]
    assert day_slots[start_utc.isoformat()]["buy_price"] == pytest.approx(0.25)
    assert day_slots[(start_utc + timedelta(minutes=15)).isoformat()]["buy_price"] == pytest.approx(
        -0.05
    )


def test_state_history_backfill_does_not_fabricate_offline_days() -> None:
    """Multi-day HA outage gaps must not stretch a stale P1 reading into fabricated flat days."""
    tz_cet = timezone(timedelta(hours=1))
    now_local = datetime(2026, 12, 27, 14, 0, tzinfo=tz_cet)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=4)

    # HA was online Dec 24 until 20:00, then offline all of Dec 25 & Dec 26, back online Dec 27 13:00
    state_history = {
        "sensor.p1_net": [
            _FakeHAState("380", datetime(2026, 12, 24, 17, 0, tzinfo=tz_cet)),
            _FakeHAState("380", datetime(2026, 12, 24, 20, 0, tzinfo=tz_cet)),
            _FakeHAState("420", datetime(2026, 12, 27, 13, 0, tzinfo=tz_cet)),
        ]
    }
    cfg = ChartHistoryBackfillConfig(
        sensors=BackfillSensorConfig(p1_net_entity="sensor.p1_net"),
    )
    by_day = reconstruct_chart_history_slots(
        config=cfg,
        start_time=start_local,
        end_time=now_local,
        state_history=state_history,
        local_tz=tz_cet,
    )
    assert "2026-12-24" in by_day
    # Dec 26 (completely offline, > 6h after Dec 24 20:00) must NOT be fabricated as a flat 380 W day
    assert "2026-12-26" not in by_day
    # Dec 25 only gets at most the 2h tail (00:00..02:00) from the 6h hold cap, never 96 flat slots
    assert len(by_day.get("2026-12-25", {})) <= 8
