"""Unit tests for the 4-mode multi-unit SolixController & guardrails."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.solix_optimizer.const import (
    ACTION_CHARGE,
    ACTION_DISCHARGE_EXPORT,
    ACTION_IDLE,
    ACTION_SELF_CONSUMPTION,
)
from custom_components.solix_optimizer.controller import ControllerConfig, SolixController
from custom_components.solix_optimizer.models import BatteryConfig, ScheduleSlot


def _make_slot(action: str, charge_w: float = 0.0, discharge_w: float = 0.0) -> ScheduleSlot:
    now = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)
    return ScheduleSlot(
        start=now,
        end=now + timedelta(minutes=15),
        buy_price=0.45,
        sell_price=0.40,
        load_forecast_w=800.0,
        solar_forecast_w=0.0,
        charge_w=charge_w,
        discharge_w=discharge_w,
        battery_to_home_w=min(discharge_w, 800.0),
        battery_to_grid_w=max(0.0, discharge_w - 800.0),
        grid_import_w=0.0,
        grid_export_w=max(0.0, discharge_w - 800.0),
        soc_start_pct=80.0,
        soc_end_pct=70.0,
        action=action,
        slot_cost_eur=0.0,
        baseline_cost_eur=0.10,
    )


async def test_shadow_mode_never_calls_ha_services() -> None:
    """Shadow mode computes intended commands but makes zero HA service calls."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _svc(domain: str, service: str, data: dict[str, Any]) -> None:
        calls.append((domain, service, data))

    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_mode"],
            discharge_number_entities=["number.battery_output"],
            mode_discharge_export="Manual Output",
            shadow_mode=True,
        )
    )
    bat = BatteryConfig(capacity_kwh=7.0, connection_groups=1, max_discharge_power_w=3000.0)
    cmd = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=3000.0),
        bat,
        datetime(2026, 6, 15, 18, 0, tzinfo=UTC),
        call_service=_svc,
    )
    assert cmd.shadow_mode is True
    assert cmd.applied is False
    assert cmd.reason == "shadow_mode"
    assert len(calls) == 0


async def test_dual_group_7000w_splitting_and_3500w_per_unit_clamp() -> None:
    """Two battery units on 2 separate connection groups split 6,000 W -> 3,000 W each, clamped <= 3,500 W."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _svc(domain: str, service: str, data: dict[str, Any]) -> None:
        calls.append((domain, service, data))

    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_1_mode", "select.battery_2_mode"],
            discharge_number_entities=["number.battery_1_out", "number.battery_2_out"],
            mode_discharge_export="Manual Output",
            shadow_mode=False,
        )
    )
    bat = BatteryConfig(
        capacity_kwh=14.0,
        connection_groups=2,
        max_power_per_unit_w=3500.0,
        max_discharge_power_w=7000.0,
    )

    cmd = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=6000.0),
        bat,
        datetime(2026, 6, 15, 18, 0, tzinfo=UTC),
        call_service=_svc,
    )
    assert cmd.applied is True
    assert cmd.total_target_w == pytest.approx(-6000.0)
    assert cmd.per_unit_target_w == [3000.0, 3000.0]

    num_calls = [c for c in calls if c[0] == "number" and c[1] == "set_value"]
    assert len(num_calls) == 2
    assert num_calls[0][2] == {"entity_id": "number.battery_1_out", "value": 3000}
    assert num_calls[1][2] == {"entity_id": "number.battery_2_out", "value": 3000}

    # Even if 9,000 W were somehow requested, hard guardrail caps to 7,000 W (3,500 W per unit)
    total, per_unit = SolixController.split_and_clamp_power(9000.0, 2, bat, is_charge=False)
    assert total == 7000.0
    assert per_unit == [3500.0, 3500.0]


async def test_cooldown_and_manual_override_detection() -> None:
    """Respects mode-switch cooldown and pauses control when user manually overrides mode."""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    current_mode = "Self-Consumption"

    async def _svc(domain: str, service: str, data: dict[str, Any]) -> None:
        nonlocal current_mode
        calls.append((domain, service, data))
        if domain == "select":
            current_mode = data["option"]

    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_mode"],
            discharge_number_entities=["number.battery_out"],
            mode_self_consumption="Self-Consumption",
            mode_idle="Manual Output",
            mode_charge="AC Backup Charge",
            shadow_mode=False,
            cooldown_seconds=180,
            override_pause_minutes=60,
        )
    )
    bat = BatteryConfig()
    t0 = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)

    # First switch: Self-Consumption applied
    c1 = await ctrl.apply_slot(
        _make_slot(ACTION_SELF_CONSUMPTION, discharge_w=800.0),
        bat,
        t0,
        call_service=_svc,
        read_state=lambda _e: current_mode,
    )
    assert c1.applied is True

    # 60 seconds later: mode switch blocked by 180s cooldown
    c2 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=2000.0),
        bat,
        t0 + timedelta(seconds=60),
        call_service=_svc,
        read_state=lambda _e: current_mode,
    )
    assert c2.applied is False
    assert c2.reason == "cooldown_active"

    # User manually switches battery to "Time of Use" -> SolixHA detects override and pauses
    current_mode = "Time of Use"
    c3 = await ctrl.apply_slot(
        _make_slot(ACTION_IDLE),
        bat,
        t0 + timedelta(minutes=5),
        call_service=_svc,
        read_state=lambda _e: current_mode,
    )
    assert c3.applied is False
    assert c3.reason == "manual_override_paused"
    assert ctrl.is_manual_override_active is True

    # After 65 minutes (> 60 min override_pause_minutes), automated control resumes automatically
    c4 = await ctrl.apply_slot(
        _make_slot(ACTION_IDLE),
        bat,
        t0 + timedelta(minutes=66),
        call_service=_svc,
        read_state=lambda _e: current_mode,
    )
    assert c4.applied is True
    assert ctrl.is_manual_override_active is False


async def test_wattage_deadband_skips_minor_power_jitter() -> None:
    """Skips redundant HA service calls when same mode changes power by < wattage_deadband_w."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _svc(domain: str, service: str, data: dict[str, Any]) -> None:
        calls.append((domain, service, data))

    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_mode"],
            discharge_number_entities=["number.battery_out"],
            mode_discharge_export="Manual Output",
            shadow_mode=False,
            wattage_deadband_w=100.0,
        )
    )
    bat = BatteryConfig()
    t0 = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)

    c1 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2000.0), bat, t0, call_service=_svc
    )
    assert c1.applied is True
    calls.clear()

    # +40 W shift (< 100 W deadband) in same mode -> skipped to protect cloud API / flash
    c2 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2040.0),
        bat,
        t0 + timedelta(minutes=15),
        call_service=_svc,
    )
    assert c2.applied is False
    assert len(calls) == 0


async def test_controller_avoids_redundant_mode_and_reserve_api_calls() -> None:
    """Only sends changed entities: skips duplicate select/reserve calls and Self-Consumption load jitter."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _svc(domain: str, service: str, data: dict[str, Any]) -> None:
        calls.append((domain, service, data))

    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_mode"],
            discharge_number_entities=["number.battery_out"],
            reserve_soc_entities=["number.battery_reserve"],
            mode_self_consumption="Self-Consumption",
            mode_discharge_export="Manual Output",
            shadow_mode=False,
            wattage_deadband_w=100.0,
        )
    )
    bat = BatteryConfig(min_soc_pct=10.0)
    t0 = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)

    # 1. Initial export applies mode + wattage + reserve SoC
    c1 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2000.0), bat, t0, call_service=_svc
    )
    assert c1.applied is True
    assert len(calls) == 3
    calls.clear()

    # 2. Same export mode with +500 W change: updates ONLY discharge wattage (no duplicate select or reserve!)
    c2 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2500.0),
        bat,
        t0 + timedelta(minutes=15),
        call_service=_svc,
    )
    assert c2.applied is True
    assert calls == [
        ("number", "set_value", {"entity_id": "number.battery_out", "value": 2500})
    ]
    calls.clear()

    # 3. Switch to Self-Consumption (after cooldown): sends ONLY select_option (reserve unchanged)
    c3 = await ctrl.apply_slot(
        _make_slot(ACTION_SELF_CONSUMPTION, discharge_w=600.0),
        bat,
        t0 + timedelta(minutes=30),
        call_service=_svc,
    )
    assert c3.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_mode", "option": "Self-Consumption"})
    ]
    calls.clear()

    # 4. Stay in Self-Consumption while forecasted load jumps +800 W: ZERO API calls (hardware tracks load locally)
    c4 = await ctrl.apply_slot(
        _make_slot(ACTION_SELF_CONSUMPTION, discharge_w=1400.0),
        bat,
        t0 + timedelta(minutes=45),
        call_service=_svc,
    )
    assert c4.applied is False
    assert c4.reason == "within_deadband"
    assert calls == []

    # 5. User changes min_soc_pct to 15%: sends ONLY reserve_soc update
    bat_updated = BatteryConfig(min_soc_pct=15.0)
    c5 = await ctrl.apply_slot(
        _make_slot(ACTION_SELF_CONSUMPTION, discharge_w=1400.0),
        bat_updated,
        t0 + timedelta(minutes=60),
        call_service=_svc,
    )
    assert c5.applied is True
    assert calls == [
        ("number", "set_value", {"entity_id": "number.battery_reserve", "value": 15})
    ]


@pytest.mark.asyncio
async def test_controller_secondary_flow_select_and_shared_power_control() -> None:
    """Mode select + secondary Grid Flow select + shared Power Control dispatch in strict order."""
    calls: list[tuple[str, str, dict]] = []

    async def _svc(domain: str, service: str, data: dict) -> None:
        calls.append((domain, service, data))

    bat = BatteryConfig(
        capacity_kwh=7.0,
        connection_groups=1,
        max_power_per_unit_w=3500.0,
        max_charge_power_w=3000.0,
        max_discharge_power_w=3000.0,
        min_soc_pct=5.0,
    )
    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_operating_mode"],
            flow_select_entities=["select.battery_grid_flow"],
            charge_number_entities=["number.battery_power_control"],
            discharge_number_entities=["number.battery_power_control"],
            reserve_soc_entities=["number.battery_discharge_limit"],
            mode_self_consumption="Self-Consumption Mode",
            mode_idle="Third-Party Controlled",
            mode_charge="Third-Party Controlled",
            mode_discharge_export="Third-Party Controlled",
            flow_charge="Grid-to-Battery Charge Power",
            flow_discharge="On-Grid Port Output Power",
            shadow_mode=False,
            cooldown_seconds=300,
        )
    )
    t0 = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)

    # 1. Charge: Mode -> Flow -> Power -> Reserve SoC in strict order
    c1 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=3000.0), bat, t0, call_service=_svc
    )
    assert c1.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Third-Party Controlled"}),
        ("select", "select_option", {"entity_id": "select.battery_grid_flow", "option": "Grid-to-Battery Charge Power"}),
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 3000}),
        ("number", "set_value", {"entity_id": "number.battery_discharge_limit", "value": 5}),
    ]
    calls.clear()

    # 2. Switch to Grid Export (same Operating Mode, different Grid Flow): Flow -> Power only
    c2 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2500.0),
        bat,
        t0 + timedelta(minutes=15),
        call_service=_svc,
    )
    assert c2.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_grid_flow", "option": "On-Grid Port Output Power"}),
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 2500}),
    ]
    calls.clear()

    # 3. Switch to Idle: sets shared Power Control to 0 W ONCE (no duplicate call)
    c3 = await ctrl.apply_slot(
        _make_slot(ACTION_IDLE),
        bat,
        t0 + timedelta(minutes=30),
        call_service=_svc,
    )
    assert c3.applied is True
    assert calls == [
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 0}),
    ]
    calls.clear()

    # 4. Switch to Self-Consumption: sets Operating Mode only (never touches unavailable Grid Flow)
    c4 = await ctrl.apply_slot(
        _make_slot(ACTION_SELF_CONSUMPTION, discharge_w=600.0),
        bat,
        t0 + timedelta(minutes=45),
        call_service=_svc,
    )
    assert c4.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Self-Consumption Mode"}),
    ]
    calls.clear()

    # 5. Return to Grid Export from Self-Consumption: re-applies BOTH Mode and Flow before Power
    c5 = await ctrl.apply_slot(
        _make_slot(ACTION_DISCHARGE_EXPORT, discharge_w=2000.0),
        bat,
        t0 + timedelta(minutes=60),
        call_service=_svc,
    )
    assert c5.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Third-Party Controlled"}),
        ("select", "select_option", {"entity_id": "select.battery_grid_flow", "option": "On-Grid Port Output Power"}),
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 2000}),
    ]


@pytest.mark.asyncio
async def test_solar_only_charge_uses_self_consumption_while_grid_charge_uses_third_party() -> None:
    """Pure solar-surplus charging delegates to Self-Consumption Mode so passing clouds never buy grid power."""
    calls: list[tuple[str, str, dict]] = []

    async def _svc(domain: str, service: str, data: dict) -> None:
        calls.append((domain, service, data))

    bat = BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0, max_discharge_power_w=3000.0)
    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_operating_mode"],
            flow_select_entities=["select.battery_grid_flow"],
            charge_number_entities=["number.battery_power_control"],
            discharge_number_entities=["number.battery_power_control"],
            mode_self_consumption="Self-Consumption Mode",
            mode_idle="Third-Party Controlled",
            mode_charge="Third-Party Controlled",
            mode_discharge_export="Third-Party Controlled",
            flow_charge="Grid-to-Battery Charge Power",
            flow_discharge="On-Grid Port Output Power",
            shadow_mode=False,
            cooldown_seconds=300,
        )
    )
    t0 = datetime(2026, 6, 21, 13, 0, tzinfo=UTC)

    # 1. Pure solar-surplus charge: 1500 W solar - 400 W home = 1100 W surplus, charging 1100 W (0 W grid charge)
    solar_slot = ScheduleSlot(
        start=t0,
        end=t0 + timedelta(minutes=15),
        buy_price=0.28,
        sell_price=0.05,
        load_forecast_w=400.0,
        solar_forecast_w=1500.0,
        charge_w=1100.0,
        discharge_w=0.0,
        battery_to_home_w=0.0,
        battery_to_grid_w=0.0,
        grid_import_w=0.0,
        grid_export_w=0.0,
        soc_start_pct=50.0,
        soc_end_pct=54.0,
        action=ACTION_CHARGE,
        slot_cost_eur=0.0,
        baseline_cost_eur=0.0,
    )
    c1 = await ctrl.apply_slot(solar_slot, bat, t0, call_service=_svc)
    assert c1.applied is True
    assert c1.target_mode == "Self-Consumption Mode"
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Self-Consumption Mode"}),
    ]
    calls.clear()

    # 2. Solar + cheap grid charge: 1100 W surplus + 1900 W grid charge = 3000 W total -> uses Third-Party Controlled
    hybrid_slot = ScheduleSlot(
        start=t0 + timedelta(minutes=15),
        end=t0 + timedelta(minutes=30),
        buy_price=-0.02,
        sell_price=-0.05,
        load_forecast_w=400.0,
        solar_forecast_w=1500.0,
        charge_w=3000.0,
        discharge_w=0.0,
        battery_to_home_w=0.0,
        battery_to_grid_w=0.0,
        grid_import_w=1900.0,
        grid_export_w=0.0,
        soc_start_pct=54.0,
        soc_end_pct=65.0,
        action=ACTION_CHARGE,
        slot_cost_eur=0.0,
        baseline_cost_eur=0.0,
    )
    c2 = await ctrl.apply_slot(hybrid_slot, bat, t0 + timedelta(minutes=15), call_service=_svc)
    assert c2.applied is True
    assert c2.target_mode == "Third-Party Controlled"
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Third-Party Controlled"}),
        ("select", "select_option", {"entity_id": "select.battery_grid_flow", "option": "Grid-to-Battery Charge Power"}),
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 3000}),
    ]


@pytest.mark.asyncio
async def test_controller_waits_for_unavailable_flow_after_mode_switch() -> None:
    """After switching to Third-Party Controlled, waits for Grid Flow/Power Control to become available."""
    calls: list[tuple[str, str, dict]] = []
    sleeps: list[float] = []
    reads = {"count": 0}

    async def _svc(domain: str, service: str, data: dict) -> None:
        calls.append((domain, service, data))

    async def _sleep(sec: float) -> None:
        sleeps.append(sec)

    def _read_state(ent_id: str) -> str | None:
        if ent_id == "select.battery_grid_flow":
            reads["count"] += 1
            # Unavailable for 8 polls (4.0s > old 3s limit), then becomes available
            return "unavailable" if reads["count"] <= 8 else "Grid-to-Battery Charge Power"
        return "0"

    bat = BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0, max_discharge_power_w=3000.0)
    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_operating_mode"],
            flow_select_entities=["select.battery_grid_flow"],
            charge_number_entities=["number.battery_power_control"],
            discharge_number_entities=["number.battery_power_control"],
            mode_self_consumption="Self-Consumption Mode",
            mode_charge="Third-Party Controlled",
            mode_discharge_export="Third-Party Controlled",
            flow_charge="Grid-to-Battery Charge Power",
            flow_discharge="On-Grid Port Output Power",
            shadow_mode=False,
        )
    )
    t0 = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)
    cmd = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=500.0),
        bat,
        t0,
        call_service=_svc,
        read_state=_read_state,
        sleep_fn=_sleep,
    )
    assert cmd.applied is True
    assert sleeps == [0.5] * 8
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_operating_mode", "option": "Third-Party Controlled"}),
        ("select", "select_option", {"entity_id": "select.battery_grid_flow", "option": "Grid-to-Battery Charge Power"}),
        ("number", "set_value", {"entity_id": "number.battery_power_control", "value": 500}),
    ]


@pytest.mark.asyncio
async def test_controller_override_grace_period_and_service_error_recovery() -> None:
    """Stale cloud state within 60s of switch doesn't trigger false override, and errors retry cleanly."""
    calls: list[tuple[str, str, dict]] = []
    should_fail = {"flag": False}

    async def _svc(domain: str, service: str, data: dict) -> None:
        if should_fail["flag"] and domain == "number":
            raise RuntimeError("Transient cloud timeout")
        calls.append((domain, service, data))

    bat = BatteryConfig(capacity_kwh=7.0, max_charge_power_w=3000.0, max_discharge_power_w=3000.0)
    ctrl = SolixController(
        ControllerConfig(
            mode_select_entities=["select.battery_mode"],
            charge_number_entities=["number.battery_power"],
            mode_charge="Third-Party Controlled",
            mode_self_consumption="Self-Consumption Mode",
            shadow_mode=False,
            cooldown_seconds=300,
            override_grace_seconds=60,
        )
    )
    t0 = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)

    # 1. Initial live switch to Charge
    c1 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=1000.0), bat, t0, call_service=_svc
    )
    assert c1.applied is True

    # 2. 15 seconds later, cloud state still reports old "Smart Mode" -> within 60s grace, NO false override
    c2 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=1500.0),
        bat,
        t0 + timedelta(seconds=15),
        call_service=_svc,
        read_state=lambda _ent: "Smart Mode",
    )
    assert c2.applied is True
    assert ctrl.is_manual_override_active is False

    # 3. 90 seconds later, user genuinely changed mode to "Smart Mode" -> override triggers
    c3 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=2000.0),
        bat,
        t0 + timedelta(seconds=90),
        call_service=_svc,
        read_state=lambda _ent: "Smart Mode",
    )
    assert c3.applied is False
    assert c3.reason == "manual_override_paused"
    assert ctrl.is_manual_override_active is True

    # 4. Transient service error on Power Control resets applied state so next cycle retries cleanly
    ctrl.clear_manual_override()
    should_fail["flag"] = True
    calls.clear()
    c4 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=2000.0),
        bat,
        t0 + timedelta(minutes=10),
        call_service=_svc,
    )
    assert c4.applied is False
    assert c4.reason == "service_error"

    # Immediate retry 30s after service_error must NOT be blocked by mode-switch cooldown
    should_fail["flag"] = False
    calls.clear()
    c5 = await ctrl.apply_slot(
        _make_slot(ACTION_CHARGE, charge_w=2000.0),
        bat,
        t0 + timedelta(minutes=10, seconds=30),
        call_service=_svc,
    )
    assert c5.applied is True
    assert calls == [
        ("select", "select_option", {"entity_id": "select.battery_mode", "option": "Third-Party Controlled"}),
        ("number", "set_value", {"entity_id": "number.battery_power", "value": 2000}),
    ]
