"""Unit tests for offline 15-min battery/P1 gap detection, Recorder backfill, and fallback handling."""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from custom_components.solix_optimizer.backfill import (
    BackfillSensorConfig,
    ChartHistoryBackfillConfig,
    interpolate_short_chart_history_gaps,
    merge_chart_history_slots,
    reconstruct_chart_history_slots,
)
from custom_components.solix_optimizer.chart_history import (
    build_chart_history_slot,
    build_missing_chart_history_slot,
    compute_chart_day_totals,
    find_chart_history_gaps,
    is_backfilled_chart_slot,
    is_missing_chart_slot,
    seed_today_past_price_history,
)
from custom_components.solix_optimizer.const import (
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_POWER_ENTITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_P1_EXPORT_POWER_ENTITY,
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_PV_COUPLING_MODE,
    PV_COUPLING_AC,
)
from custom_components.solix_optimizer.forecaster import HabitForecaster, reconstruct_gross_load
from custom_components.solix_optimizer.price_adapter import TariffConfig
from custom_components.solix_optimizer.telemetry import sample_load_breakdown


@dataclass
class _FakeState:
    state: str
    last_updated: datetime | None = None
    attributes: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.attributes is None:
            self.attributes = {}


class _FakeStates:
    def __init__(self, mapping: dict[str, _FakeState | None]) -> None:
        self._mapping = mapping

    def get(self, entity_id: str) -> _FakeState | None:
        return self._mapping.get(entity_id)


class _FakeHass:
    def __init__(self, states: dict[str, _FakeState | None]) -> None:
        self.states = _FakeStates(states)


# ---------------------------------------------------------------------------
# 1. Missing/unavailable sensor intervals vs true 0 W readings
# ---------------------------------------------------------------------------
def test_sample_load_breakdown_distinguishes_unavailable_from_zero_watts() -> None:
    """Unavailable P1 or battery sensors return None, while genuine 0 W readings succeed."""
    cfg_signed = {
        CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
        CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_power"],
        CONF_PV_COUPLING_MODE: PV_COUPLING_AC,
    }

    # True 0 W on both P1 and battery -> valid zero-energy reading
    hass_zero = _FakeHass(
        {
            "sensor.p1_net": _FakeState("0", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_power": _FakeState("0", attributes={"unit_of_measurement": "W"}),
        }
    )
    bd_zero = sample_load_breakdown(hass_zero, cfg_signed)  # type: ignore[arg-type]
    assert bd_zero is not None
    assert bd_zero.p1_net_w == 0.0
    assert bd_zero.battery_charge_w == 0.0
    assert bd_zero.battery_discharge_w == 0.0

    # Battery unavailable while P1 is online -> None (must NOT coerce battery to 0 W)
    hass_batt_unavail = _FakeHass(
        {
            "sensor.p1_net": _FakeState("450", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_power": _FakeState("unavailable"),
        }
    )
    assert sample_load_breakdown(hass_batt_unavail, cfg_signed) is None  # type: ignore[arg-type]

    # P1 unavailable while battery is online -> None
    hass_p1_unavail = _FakeHass(
        {
            "sensor.p1_net": _FakeState("unknown"),
            "sensor.batt_power": _FakeState("1200", attributes={"unit_of_measurement": "W"}),
        }
    )
    assert sample_load_breakdown(hass_p1_unavail, cfg_signed) is None  # type: ignore[arg-type]

    # Multi-battery: if one of two configured batteries is unavailable -> None
    cfg_multi = {
        CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
        CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_1", "sensor.batt_2"],
    }
    hass_multi_partial = _FakeHass(
        {
            "sensor.p1_net": _FakeState("500"),
            "sensor.batt_1": _FakeState("800"),
            "sensor.batt_2": _FakeState("unavailable"),
        }
    )
    assert sample_load_breakdown(hass_multi_partial, cfg_multi) is None  # type: ignore[arg-type]

    # Split P1 + split battery charge/discharge: any configured unavailable -> None
    cfg_split = {
        CONF_P1_IMPORT_POWER_ENTITY: "sensor.p1_imp",
        CONF_P1_EXPORT_POWER_ENTITY: "sensor.p1_exp",
        CONF_BATTERY_CHARGE_POWER_ENTITIES: ["sensor.batt_ch"],
        CONF_BATTERY_DISCHARGE_POWER_ENTITIES: ["sensor.batt_dis"],
    }
    hass_split_p1_gap = _FakeHass(
        {
            "sensor.p1_imp": _FakeState("0"),
            "sensor.p1_exp": _FakeState("unavailable"),
            "sensor.batt_ch": _FakeState("0"),
            "sensor.batt_dis": _FakeState("0"),
        }
    )
    assert sample_load_breakdown(hass_split_p1_gap, cfg_split) is None  # type: ignore[arg-type]

    hass_split_batt_gap = _FakeHass(
        {
            "sensor.p1_imp": _FakeState("300"),
            "sensor.p1_exp": _FakeState("0"),
            "sensor.batt_ch": _FakeState("0"),
            "sensor.batt_dis": _FakeState("unavailable"),
        }
    )
    assert sample_load_breakdown(hass_split_batt_gap, cfg_split) is None  # type: ignore[arg-type]

    hass_split_zero = _FakeHass(
        {
            "sensor.p1_imp": _FakeState("0"),
            "sensor.p1_exp": _FakeState("0"),
            "sensor.batt_ch": _FakeState("0"),
            "sensor.batt_dis": _FakeState("0"),
        }
    )
    bd_split_zero = sample_load_breakdown(hass_split_zero, cfg_split)  # type: ignore[arg-type]
    assert bd_split_zero is not None
    assert bd_split_zero.p1_net_w == 0.0


# ---------------------------------------------------------------------------
# 2. Missing chart slots & gap detection
# ---------------------------------------------------------------------------
def test_seed_today_past_slots_marks_missing_not_verified_zeros() -> None:
    """Missing past slots seeded from price data are explicitly tagged missing with None flows."""
    cet = timezone(timedelta(hours=1))
    now_local = datetime(2026, 12, 27, 16, 35, tzinfo=cet)
    day_str = now_local.date().isoformat()
    slot_1600 = datetime(2026, 12, 27, 16, 0, tzinfo=cet)
    slot_1615 = datetime(2026, 12, 27, 16, 15, tzinfo=cet)

    live_1600 = build_chart_history_slot(
        slot_1600.isoformat(),
        reconstruct_gross_load(p1_net_w=600.0, pv_w=0.0, battery_signed_w=0.0),
        soc_pct=45.0,
        buy_price=0.25,
        sell_price=0.12,
    )
    live_1600["source"] = "live"
    chart_history: dict[str, dict[str, dict[str, Any]]] = {
        day_str: {slot_1600.isoformat(): live_1600}
    }

    buy_attrs = {
        "raw_today": [
            {
                "start": slot_1600.isoformat(),
                "end": slot_1615.isoformat(),
                "value": 0.25,
            },
            {
                "start": slot_1615.isoformat(),
                "end": datetime(2026, 12, 27, 16, 30, tzinfo=cet).isoformat(),
                "value": 0.30,
            },
        ]
    }
    seed_today_past_price_history(
        chart_history,
        raw_buy_attrs=buy_attrs,
        raw_sell_attrs=None,
        tariff_cfg=TariffConfig(),
        now_local=now_local,
        current_soc_pct=52.0,
        as_local_fn=lambda dt: dt.astimezone(cet),
    )

    seeded_1615 = chart_history[day_str][slot_1615.isoformat()]
    assert is_missing_chart_slot(seeded_1615) is True
    assert seeded_1615["source"] == "missing"
    assert seeded_1615["action"] == "missing"
    assert seeded_1615["solar_charge_w"] is None
    assert seeded_1615["grid_charge_w"] is None
    assert seeded_1615["self_consumption_w"] is None
    assert seeded_1615["export_w"] is None
    assert seeded_1615["grid_import_w"] is None
    assert seeded_1615["soc_pct"] is None
    assert seeded_1615["buy_price"] == pytest.approx(0.30)

    # Daily totals safely ignore None missing slots while counting live slots
    totals = compute_chart_day_totals(
        list(chart_history[day_str].values()),
        now_local.date(),
        as_local_fn=lambda dt: dt.astimezone(cet),
    )
    assert totals["grid_import_kwh"] == pytest.approx(0.15)  # 600 W * 0.25 h

    # Gap finder detects 16:15–16:30
    found = find_chart_history_gaps(chart_history, now_local)
    assert found is not None
    gap_start, gap_end, gap_keys = found
    assert gap_start == slot_1615
    assert gap_end == datetime(2026, 12, 27, 16, 30, tzinfo=cet)
    assert gap_keys == [slot_1615.isoformat()]


# ---------------------------------------------------------------------------
# 3. Strict Recorder gap backfill & in-slot activity guard
# ---------------------------------------------------------------------------
def test_strict_recorder_gap_backfill_requires_battery_and_in_slot_activity() -> None:
    """Gap backfill restores real Recorder samples and refuses stale pre-outage or battery-missing data."""
    cet = timezone(timedelta(hours=1))
    gap_start = datetime(2026, 12, 27, 16, 15, tzinfo=cet)
    gap_end = datetime(2026, 12, 27, 16, 30, tzinfo=cet)
    pre_outage = datetime(2026, 12, 27, 16, 0, tzinfo=cet)

    sensors = BackfillSensorConfig(
        p1_net_entity="sensor.p1_net",
        battery_power_entities=("sensor.batt_power",),
        entity_units={"sensor.p1_net": "W", "sensor.batt_power": "W"},
    )
    cfg = ChartHistoryBackfillConfig(
        sensors=sensors,
        battery_soc_entities=("sensor.batt_soc",),
        tariff=TariffConfig(),
        fallback_soc_pct=50.0,
        fallback_buy_price=0.28,
        fallback_sell_price=0.14,
        extra_entity_units={"sensor.batt_soc": "%"},
    )

    # Case A: HA was completely offline during 16:15–16:30 -> only stale 16:00 start_time_state exists
    stale_history = {
        "sensor.p1_net": [_FakeState("300", pre_outage, {"unit_of_measurement": "W"})],
        "sensor.batt_power": [_FakeState("0", pre_outage, {"unit_of_measurement": "W"})],
        "sensor.batt_soc": [_FakeState("40", pre_outage, {"unit_of_measurement": "%"})],
    }
    res_stale = reconstruct_chart_history_slots(
        config=cfg,
        start_time=gap_start,
        end_time=gap_end,
        state_history=stale_history,
        local_tz=cet,
        strict_sensors=True,
        require_in_slot_activity=True,
    )
    assert res_stale == {}

    # Case B: P1 updated during 16:15–16:30, but battery sensor was unavailable -> must NOT fabricate 0 W
    batt_unavail_history = {
        "sensor.p1_net": [
            _FakeState("1500", gap_start + timedelta(minutes=2), {"unit_of_measurement": "W"}),
            _FakeState("1600", gap_start + timedelta(minutes=10), {"unit_of_measurement": "W"}),
        ],
        "sensor.batt_power": [
            _FakeState("unavailable", gap_start, {"unit_of_measurement": "W"}),
        ],
    }
    res_unavail = reconstruct_chart_history_slots(
        config=cfg,
        start_time=gap_start,
        end_time=gap_end,
        state_history=batt_unavail_history,
        local_tz=cet,
        strict_sensors=True,
        require_in_slot_activity=True,
    )
    assert res_unavail == {}

    # Case C: Recorder has real in-slot samples for both P1 and battery -> accurately backfilled & tagged
    real_history = {
        "sensor.p1_net": [
            _FakeState("2400", gap_start + timedelta(minutes=1), {"unit_of_measurement": "W"}),
        ],
        "sensor.batt_power": [
            _FakeState("2000", gap_start + timedelta(minutes=1), {"unit_of_measurement": "W"}),
        ],
        "sensor.batt_soc": [
            _FakeState("58.0", gap_start + timedelta(minutes=5), {"unit_of_measurement": "%"}),
        ],
    }
    res_real = reconstruct_chart_history_slots(
        config=cfg,
        start_time=gap_start,
        end_time=gap_end,
        state_history=real_history,
        local_tz=cet,
        strict_sensors=True,
        require_in_slot_activity=True,
    )
    day_str = gap_start.date().isoformat()
    slot = res_real[day_str][gap_start.isoformat()]
    assert slot["source"] == "backfill"
    assert slot["backfilled"] is True
    assert is_backfilled_chart_slot(slot) is True
    assert slot["action"] == "charge"
    assert slot["grid_charge_w"] == 2000
    assert slot["grid_import_w"] == 2400
    assert slot["soc_pct"] == 58.0


# ---------------------------------------------------------------------------
# 4. Short-outage interpolation fallback & source precedence
# ---------------------------------------------------------------------------
def test_short_outage_interpolation_and_source_precedence() -> None:
    """Short gaps interpolate SoC/power between live neighbors; long outages remain missing."""
    cet = timezone(timedelta(hours=1))
    day_str = "2026-12-27"
    t1600 = datetime(2026, 12, 27, 16, 0, tzinfo=cet)
    t1615 = datetime(2026, 12, 27, 16, 15, tzinfo=cet)
    t1630 = datetime(2026, 12, 27, 16, 30, tzinfo=cet)
    t1800 = datetime(2026, 12, 27, 18, 0, tzinfo=cet)

    slot_1600 = build_chart_history_slot(
        t1600.isoformat(),
        reconstruct_gross_load(p1_net_w=1400.0, pv_w=0.0, battery_signed_w=1000.0),
        soc_pct=40.0,
        buy_price=0.20,
        sell_price=0.10,
    )
    slot_1600["source"] = "live"

    slot_1615_missing = build_missing_chart_history_slot(
        t1615.isoformat(), buy_price=0.22, sell_price=0.11
    )

    slot_1630 = build_chart_history_slot(
        t1630.isoformat(),
        reconstruct_gross_load(p1_net_w=2000.0, pv_w=0.0, battery_signed_w=1400.0),
        soc_pct=50.0,
        buy_price=0.24,
        sell_price=0.12,
    )
    slot_1630["source"] = "live"

    # 5-slot gap (16:45..17:45) before 18:00 exceeds max_gap_slots=4 -> must NOT interpolate
    slot_1800 = build_chart_history_slot(
        t1800.isoformat(),
        reconstruct_gross_load(p1_net_w=500.0, pv_w=0.0, battery_signed_w=0.0),
        soc_pct=50.0,
        buy_price=0.35,
        sell_price=0.20,
    )
    slot_1800["source"] = "live"

    history: dict[str, dict[str, dict[str, Any]]] = {
        day_str: {
            t1600.isoformat(): slot_1600,
            t1615.isoformat(): slot_1615_missing,
            t1630.isoformat(): slot_1630,
            t1800.isoformat(): slot_1800,
        }
    }

    count = interpolate_short_chart_history_gaps(history, max_gap_slots=4, local_tz=cet)
    assert count == 1

    interp = history[day_str][t1615.isoformat()]
    assert interp["source"] == "interpolated"
    assert interp["backfilled"] is True
    assert interp["interpolated"] is True
    assert "placeholder" not in interp
    assert is_backfilled_chart_slot(interp) is True
    assert is_missing_chart_slot(interp) is False
    assert interp["soc_pct"] == 45.0
    assert interp["soc_start_pct"] == 45.0
    assert interp["action"] == "charge"
    assert interp["grid_charge_w"] == 1200
    assert interp["grid_import_w"] == 1700
    assert interp["buy_price"] == pytest.approx(0.22)
    assert interp["sell_price"] == pytest.approx(0.11)

    # Long outage (16:45..17:45) was NOT interpolated
    assert datetime(2026, 12, 27, 17, 0, tzinfo=cet).isoformat() not in history[day_str]

    # Idempotent on second run
    assert interpolate_short_chart_history_gaps(history, max_gap_slots=4, local_tz=cet) == 0

    # Real Recorder backfill CAN upgrade an interpolated slot, but interpolated cannot downgrade backfill
    real_backfill = build_chart_history_slot(
        t1615.isoformat(),
        reconstruct_gross_load(p1_net_w=1900.0, pv_w=0.0, battery_signed_w=1350.0),
        soc_pct=46.2,
        buy_price=0.22,
        sell_price=0.11,
    )
    real_backfill["source"] = "backfill"
    real_backfill["backfilled"] = True
    assert merge_chart_history_slots(history, {day_str: {t1615.isoformat(): real_backfill}}) == 1
    assert history[day_str][t1615.isoformat()]["source"] == "backfill"
    assert history[day_str][t1615.isoformat()]["grid_charge_w"] == 1350

    # Attempting to merge interpolated back over real backfill is ignored
    assert merge_chart_history_slots(history, {day_str: {t1615.isoformat(): interp}}) == 0
    assert history[day_str][t1615.isoformat()]["source"] == "backfill"


# ---------------------------------------------------------------------------
# 5. Habit baseline protection against backfilled / interpolated / missing slots
# ---------------------------------------------------------------------------
def test_habit_forecaster_excludes_backfilled_interpolated_and_missing_slots() -> None:
    """HabitForecaster.observe must ignore backfilled, interpolated, and missing slots."""
    fc = HabitForecaster()
    slot_dt = datetime(2026, 12, 27, 16, 15, tzinfo=UTC)

    # Seed realistic live baseline (800 W)
    assert fc.observe(slot_dt - timedelta(days=7), 800.0, slot_source="live") is True
    baseline_before = fc.predict_slot_baseline(slot_dt)
    obs_before = fc.total_observations
    fc._dirty = False

    # Backfilled / interpolated / missing observations must all be rejected
    assert fc.observe(slot_dt, 0.0, is_backfilled=True) is False
    assert fc.observe(slot_dt, 0.0, slot_source="backfill") is False
    assert fc.observe(slot_dt, 0.0, slot_source="interpolated") is False
    assert fc.observe(slot_dt, 0.0, slot_source="missing") is False

    assert fc.predict_slot_baseline(slot_dt) == pytest.approx(baseline_before)
    assert fc.total_observations == obs_before
    assert fc._dirty is False


# ---------------------------------------------------------------------------
# 6. End-to-end coordinator offline gap, Recorder backfill, and fallback test
# ---------------------------------------------------------------------------
def _install_coordinator_stubs(monkeypatch: pytest.MonkeyPatch, now_ref: list[datetime]) -> None:
    """Minimal HA stubs for coordinator gap backfill testing."""

    class _FakeDataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, hass: Any, logger: Any, *, name: str, update_interval: Any = None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None

        async def async_request_refresh(self) -> None:
            return None

    class _FakeStore:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, hass: Any, version: int, key: str) -> None:
            self.delayed_calls = 0

        async def async_load(self) -> Any:
            return None

        async def async_save(self, data: Any) -> None:
            return None

        def async_delay_save(self, data_func: Any, delay: float) -> None:
            self.delayed_calls += 1

    def _mod(name: str, **attrs: Any) -> types.ModuleType:
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        return m

    ha_root = _mod("homeassistant")
    monkeypatch.setitem(sys.modules, "homeassistant", ha_root)
    monkeypatch.setitem(sys.modules, "homeassistant.config_entries", _mod("homeassistant.config_entries", ConfigEntry=object))
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.const",
        _mod("homeassistant.const", EVENT_HOMEASSISTANT_STARTED="ha_started", EVENT_HOMEASSISTANT_STOP="ha_stop"),
    )
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.core",
        _mod("homeassistant.core", CALLBACK_TYPE=Any, Event=object, HomeAssistant=object, callback=lambda fn: fn),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", _mod("homeassistant.helpers"))
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.device_registry",
        _mod("homeassistant.helpers.device_registry", DeviceInfo=dict),
    )
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.event",
        _mod(
            "homeassistant.helpers.event",
            async_track_state_change_event=lambda *a, **kw: (lambda: None),
            async_track_time_change=lambda *a, **kw: (lambda: None),
            async_track_time_interval=lambda *a, **kw: (lambda: None),
        ),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", _mod("homeassistant.helpers.storage", Store=_FakeStore))
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.update_coordinator",
        _mod("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=_FakeDataUpdateCoordinator),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.util", _mod("homeassistant.util"))
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.util.dt",
        _mod(
            "homeassistant.util.dt",
            now=lambda: now_ref[0],
            as_local=lambda dt: dt.astimezone(now_ref[0].tzinfo) if dt.tzinfo else dt.replace(tzinfo=now_ref[0].tzinfo),
        ),
    )
    sys.modules.pop("custom_components.solix_optimizer.coordinator", None)


class _DummyEntry:
    def __init__(self, data: dict[str, Any]) -> None:
        self.entry_id = "test_gap_entry"
        self.data = data
        self.options: dict[str, Any] = {}


class _DummyCoordHass:
    def __init__(self, states: dict[str, _FakeState | None]) -> None:
        self.states = _FakeStates(states)
        self.config = types.SimpleNamespace(latitude=52.37, longitude=4.90)
        self.is_running = True
        self.created_tasks: list[Any] = []

    def async_create_task(self, coro: Any) -> Any:
        self.created_tasks.append(coro)
        return coro


async def test_coordinator_offline_gap_recorder_backfill_and_interpolation_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinator marks unavailable slots missing, backfills from Recorder, falls back to interpolation, and protects habits."""
    cet = timezone(timedelta(hours=1))
    now_ref = [datetime(2026, 12, 27, 16, 32, tzinfo=cet)]
    _install_coordinator_stubs(monkeypatch, now_ref)
    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")

    entry = _DummyEntry(
        {
            CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
            CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_power"],
            CONF_BATTERY_SOC_ENTITIES: ["sensor.batt_soc"],
        }
    )
    hass = _DummyCoordHass(
        {
            "sensor.p1_net": _FakeState("400", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_power": _FakeState("unavailable"),
            "sensor.batt_soc": _FakeState("52.0", attributes={"unit_of_measurement": "%"}),
        }
    )
    coord = coord_mod.SolixOptimizerCoordinator(hass=hass, entry=entry)
    coord._chart_history_backfilled = True  # Initial 7-day backfill already ran days ago!

    # Seed 7-day habit baseline for Sunday 16:15 at 900 W
    t1600 = datetime(2026, 12, 27, 16, 0, tzinfo=cet)
    t1615 = datetime(2026, 12, 27, 16, 15, tzinfo=cet)
    t1630 = datetime(2026, 12, 27, 16, 30, tzinfo=cet)
    day_str = t1600.date().isoformat()
    coord.forecaster.observe(t1615 - timedelta(days=7), 900.0, slot_source="live")
    baseline_1615_before = coord.forecaster.predict_slot_baseline(t1615)

    # 1. Unavailable battery during 16:15–16:30 must NOT persist verified 0 W or corrupt habits
    coord._bucket_start = t1615
    await coord._handle_telemetry_sample(t1615 + timedelta(minutes=2))
    await coord._handle_telemetry_sample(t1615 + timedelta(minutes=5))
    assert coord._bucket_samples == []
    assert coord._bucket_missed_samples == 2

    # Pretend 16:00 was a live charging slot (SoC 40%)
    live_1600 = build_chart_history_slot(
        t1600.isoformat(),
        reconstruct_gross_load(p1_net_w=1400.0, pv_w=0.0, battery_signed_w=1000.0),
        soc_pct=40.0,
        buy_price=0.20,
        sell_price=0.10,
    )
    live_1600["source"] = "live"
    coord._chart_history[day_str] = {t1600.isoformat(): live_1600}

    # Finalize 16:15–16:30 at 16:30 -> recorded as explicit missing slot, habits untouched!
    now_ref[0] = t1630
    await coord._handle_quarter_hour(t1630)
    # Close any scheduled task coroutines from _handle_quarter_hour
    for coro in hass.created_tasks:
        coro.close()
    hass.created_tasks.clear()

    slot_1615 = coord._chart_history[day_str][t1615.isoformat()]
    assert is_missing_chart_slot(slot_1615) is True
    assert slot_1615["source"] == "missing"
    assert slot_1615["grid_charge_w"] is None
    assert coord.forecaster.predict_slot_baseline(t1615) == pytest.approx(baseline_1615_before)

    # 2. Case A: Recorder has actual history for 16:15–16:30 -> async_backfill_chart_gaps repairs it
    async def _fake_fetch_with_recorder(
        _hass: Any,
        *,
        entity_ids: Any,
        start_time: datetime,
        end_time: datetime,
        context_label: str = "",
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], bool]:
        return (
            {},
            {
                "sensor.p1_net": [_FakeState("1800", t1615 + timedelta(minutes=3), {"unit_of_measurement": "W"})],
                "sensor.batt_power": [_FakeState("1200", t1615 + timedelta(minutes=3), {"unit_of_measurement": "W"})],
                "sensor.batt_soc": [_FakeState("46.0", t1615 + timedelta(minutes=3), {"unit_of_measurement": "%"})],
            },
            True,
        )

    monkeypatch.setattr(coord_mod, "async_fetch_recorder_gap_data", _fake_fetch_with_recorder)
    now_ref[0] = datetime(2026, 12, 27, 16, 32, tzinfo=cet)
    repaired = await coord.async_backfill_chart_gaps()
    assert repaired == 1
    fixed_1615 = coord._chart_history[day_str][t1615.isoformat()]
    assert fixed_1615["source"] == "backfill"
    assert fixed_1615["backfilled"] is True
    assert fixed_1615["grid_charge_w"] == 1200
    assert fixed_1615["grid_import_w"] == 1800
    assert fixed_1615["soc_pct"] == 46.0
    assert coord.forecaster.predict_slot_baseline(t1615) == pytest.approx(baseline_1615_before)

    # 3. Case B: Complete HA outage where Recorder ALSO has no data -> waits until 16:30 finishes,
    # then interpolates 16:15 smoothly between 16:00 and 16:30 without corrupting habits!
    coord._chart_history[day_str][t1615.isoformat()] = build_missing_chart_history_slot(
        t1615.isoformat(), buy_price=0.21, sell_price=0.105
    )

    async def _fake_fetch_empty(
        _hass: Any,
        *,
        entity_ids: Any,
        start_time: datetime,
        end_time: datetime,
        context_label: str = "",
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], bool]:
        return {}, {}, True

    monkeypatch.setattr(coord_mod, "async_fetch_recorder_gap_data", _fake_fetch_empty)
    # At 16:32, 16:30 hasn't completed yet -> cannot interpolate yet, stays missing (not fake zeros!)
    assert await coord.async_backfill_chart_gaps() == 0
    assert coord._chart_history[day_str][t1615.isoformat()]["source"] == "missing"
    assert t1615.isoformat() in coord._gap_backfill_checked_keys

    # Now sensors are back online during 16:30–16:45 (charging at 1400 W, SoC reaches 52%)
    hass.states = _FakeStates(
        {
            "sensor.p1_net": _FakeState("2000", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_power": _FakeState("1400", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_soc": _FakeState("52.0", attributes={"unit_of_measurement": "%"}),
        }
    )
    coord._bucket_start = t1630
    await coord._handle_telemetry_sample(t1630 + timedelta(minutes=5))
    t1645 = datetime(2026, 12, 27, 16, 45, tzinfo=cet)
    now_ref[0] = t1645
    await coord._handle_quarter_hour(t1645)

    # Completing 16:30 re-opened 16:15 and scheduled async_backfill_chart_gaps!
    assert t1615.isoformat() not in coord._gap_backfill_checked_keys
    assert len(hass.created_tasks) == 1
    repaired_fallback = await hass.created_tasks.pop()
    assert repaired_fallback == 1

    interp_1615 = coord._chart_history[day_str][t1615.isoformat()]
    assert interp_1615["source"] == "interpolated"
    assert interp_1615["backfilled"] is True
    assert interp_1615["interpolated"] is True
    assert interp_1615["soc_pct"] == 46.0  # midpoint of 40.0% and 52.0%
    assert interp_1615["grid_charge_w"] == 1200  # midpoint of 1000 W and 1400 W
    assert interp_1615["buy_price"] == pytest.approx(0.21)
    # 7-day habit baseline for 16:15 remains completely uncorrupted!
    assert coord.forecaster.predict_slot_baseline(t1615) == pytest.approx(baseline_1615_before)


async def test_startup_schedules_gap_backfill_when_initial_backfill_already_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After HA restart with existing history, startup detects offline gaps and schedules gap backfill."""
    cet = timezone(timedelta(hours=1))
    now_ref = [datetime(2026, 12, 27, 16, 32, tzinfo=cet)]
    _install_coordinator_stubs(monkeypatch, now_ref)
    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")

    entry = _DummyEntry(
        {
            CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
            CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_power"],
        }
    )
    hass = _DummyCoordHass(
        {
            "sensor.p1_net": _FakeState("500", attributes={"unit_of_measurement": "W"}),
            "sensor.batt_power": _FakeState("0", attributes={"unit_of_measurement": "W"}),
        }
    )
    coord = coord_mod.SolixOptimizerCoordinator(hass=hass, entry=entry)
    coord._chart_history_backfilled = True
    monkeypatch.setattr(coord.forecaster, "needs_backfill", lambda _min_obs: False)

    # Populate yesterday (so initial 7-day backfill isn't triggered) + today's 16:00 live slot,
    # leaving 16:15–16:30 missing from HA downtime.
    yest_slot = datetime(2026, 12, 26, 12, 0, tzinfo=cet)
    t1600 = datetime(2026, 12, 27, 16, 0, tzinfo=cet)
    t1615 = datetime(2026, 12, 27, 16, 15, tzinfo=cet)

    yest_live = build_chart_history_slot(
        yest_slot.isoformat(),
        reconstruct_gross_load(p1_net_w=500.0, pv_w=0.0, battery_signed_w=0.0),
        soc_pct=50.0,
        buy_price=0.25,
        sell_price=0.12,
    )
    yest_live["source"] = "live"
    t1600_live = build_chart_history_slot(
        t1600.isoformat(),
        reconstruct_gross_load(p1_net_w=500.0, pv_w=0.0, battery_signed_w=0.0),
        soc_pct=50.0,
        buy_price=0.25,
        sell_price=0.12,
    )
    t1600_live["source"] = "live"
    coord._chart_history[yest_slot.date().isoformat()] = {yest_slot.isoformat(): yest_live}
    coord._chart_history[t1600.date().isoformat()] = {
        t1600.isoformat(): t1600_live,
        t1615.isoformat(): build_missing_chart_history_slot(t1615.isoformat(), 0.28, 0.14),
    }

    called: list[tuple[datetime, datetime]] = []

    async def _fake_fetch(
        _hass: Any,
        *,
        entity_ids: Any,
        start_time: datetime,
        end_time: datetime,
        context_label: str = "",
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], bool]:
        called.append((start_time, end_time))
        return (
            {},
            {
                "sensor.p1_net": [_FakeState("900", t1615 + timedelta(minutes=2), {"unit_of_measurement": "W"})],
                "sensor.batt_power": [_FakeState("0", t1615 + timedelta(minutes=2), {"unit_of_measurement": "W"})],
            },
            True,
        )

    monkeypatch.setattr(coord_mod, "async_fetch_recorder_gap_data", _fake_fetch)

    assert coord.needs_chart_history_backfill() is False
    coord._schedule_startup_backfill()
    assert len(hass.created_tasks) == 1
    repaired = await hass.created_tasks.pop()
    assert repaired == 1
    assert len(called) == 1
    assert called[0] == (t1615, datetime(2026, 12, 27, 16, 30, tzinfo=cet))
    assert coord._chart_history[t1600.date().isoformat()][t1615.isoformat()]["source"] == "backfill"
    assert coord._chart_history[t1600.date().isoformat()][t1615.isoformat()]["grid_import_w"] == 900


def test_sample_load_breakdown_prefers_split_battery_sensors_over_stale_signed() -> None:
    """When both split charge/discharge and legacy signed sensors exist, live split sensors win."""
    from types import SimpleNamespace

    from custom_components.solix_optimizer.const import (
        CONF_BATTERY_CHARGE_POWER_ENTITIES,
        CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
        CONF_BATTERY_POWER_ENTITIES,
        CONF_P1_NET_POWER_ENTITY,
    )
    from custom_components.solix_optimizer.telemetry import sample_load_breakdown

    states = {
        "sensor.p1_net": SimpleNamespace(state="400", attributes={"unit_of_measurement": "W"}),
        "sensor.batt_signed": SimpleNamespace(state="unavailable", attributes={"unit_of_measurement": "W"}),
        "sensor.batt_ch": SimpleNamespace(state="0", attributes={"unit_of_measurement": "W"}),
        "sensor.batt_dis": SimpleNamespace(state="200", attributes={"unit_of_measurement": "W"}),
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: states.get(eid)))
    cfg = {
        CONF_P1_NET_POWER_ENTITY: "sensor.p1_net",
        CONF_BATTERY_POWER_ENTITIES: ["sensor.batt_signed"],
        CONF_BATTERY_CHARGE_POWER_ENTITIES: ["sensor.batt_ch"],
        CONF_BATTERY_DISCHARGE_POWER_ENTITIES: ["sensor.batt_dis"],
    }
    bd = sample_load_breakdown(hass, cfg)
    assert bd is not None
    assert bd.battery_discharge_w == pytest.approx(200.0)
    assert bd.reconstructed_load_w == pytest.approx(600.0)


def test_find_chart_history_gaps_dst_spring_forward_safe() -> None:
    """UTC-epoch stepping in find_chart_history_gaps never duplicates or hangs across DST."""
    from zoneinfo import ZoneInfo

    ams = ZoneInfo("Europe/Amsterdam")
    # 2026-03-29: EU DST spring-forward (01:45+01:00 -> 03:00+02:00)
    t_before = datetime(2026, 3, 29, 1, 30, tzinfo=ams)
    t_now = datetime(2026, 3, 29, 3, 30, tzinfo=ams)
    live_slot = build_chart_history_slot(
        t_before.isoformat(),
        reconstruct_gross_load(p1_net_w=300.0, pv_w=0.0, battery_signed_w=0.0),
        soc_pct=50.0,
        buy_price=0.20,
        sell_price=0.05,
    )
    live_slot["source"] = "live"
    history = {"2026-03-29": {t_before.isoformat(): live_slot}}

    gap = find_chart_history_gaps(history, t_now)
    assert gap is not None
    _, _, keys = gap
    # Real elapsed intervals between 01:45 CET and 03:30 CEST = 3 x 15-min slots:
    # 01:45+01:00, 03:00+02:00, 03:15+02:00
    assert len(keys) == 3
    assert keys[0].endswith("+01:00")
    assert keys[1].endswith("+02:00")
    assert keys[2].endswith("+02:00")

