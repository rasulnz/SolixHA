"""Decoupled 4-mode supervisory controller for Home Assistant battery entities.

Maps LP actions (self_consumption, idle, charge, discharge_export) to existing HA
`select.*` and `number.*` entities from any compatible home battery integration.

Enforces:
- Shadow Mode (default ON): computes and logs commands without calling HA services.
- Hard power guardrails: total <= connection_groups * max_power_per_unit_w, and
  each individual unit <= max_power_per_unit_w (3,500 W default).
- Multi-unit even wattage splitting when 2+ battery units are configured.
- Mode-switch cooldown & wattage deadband to prevent cloud API spam / relay wear.
- Manual override detection: pauses live control if user changes mode outside SolixFlow.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import (
    ACTION_CHARGE,
    ACTION_DISCHARGE_EXPORT,
    ACTION_IDLE,
    ACTION_SELF_CONSUMPTION,
    DEFAULT_CONTROLLER_COOLDOWN_SECONDS,
    DEFAULT_OVERRIDE_PAUSE_MINUTES,
    DEFAULT_WATTAGE_DEADBAND_W,
)
from .models import BatteryConfig, ControlCommand, ScheduleSlot

ServiceCaller = Callable[[str, str, dict[str, Any]], Awaitable[None]]
StateReader = Callable[[str], str | None]
AsyncSleeper = Callable[[float], Awaitable[None]]


@dataclass(slots=True)
class ControllerConfig:
    """Entity mapping and safety guardrails for home battery control."""

    mode_select_entities: list[str] = field(default_factory=list)
    flow_select_entities: list[str] = field(default_factory=list)
    discharge_number_entities: list[str] = field(default_factory=list)
    charge_number_entities: list[str] = field(default_factory=list)
    reserve_soc_entities: list[str] = field(default_factory=list)

    # User-mapped option strings matching the selected battery mode select.* entity
    mode_self_consumption: str = ""
    mode_idle: str = ""
    mode_charge: str = ""
    mode_discharge_export: str = ""

    # Optional secondary flow/direction select.* options (for hardware using a single
    # external-control mode + separate charge/discharge flow selector + shared power number)
    flow_charge: str = ""
    flow_discharge: str = ""
    flow_idle: str = ""

    shadow_mode: bool = True
    cooldown_seconds: int = DEFAULT_CONTROLLER_COOLDOWN_SECONDS
    wattage_deadband_w: float = DEFAULT_WATTAGE_DEADBAND_W
    override_pause_minutes: int = DEFAULT_OVERRIDE_PAUSE_MINUTES
    override_grace_seconds: int = 60
    mode_ready_timeout_seconds: float = 15.0


class SolixController:
    """High-level 4-mode supervisor over Home Assistant battery entities."""

    def __init__(self, config: ControllerConfig) -> None:
        self.config = config
        self._last_command: ControlCommand | None = None
        self._last_mode_switch_at: datetime | None = None
        self._last_applied_mode: str | None = None
        self._last_applied_flow: str | None = None
        self._last_applied_w: float | None = None
        self._last_applied_reserve_soc: int | None = None
        self._override_until: datetime | None = None

    @property
    def last_command(self) -> ControlCommand | None:
        return self._last_command

    @property
    def is_manual_override_active(self) -> bool:
        return self._override_until is not None

    def clear_manual_override(self) -> None:
        self._override_until = None
        self._last_applied_mode = None
        self._last_applied_flow = None
        self._last_applied_w = None
        self._last_applied_reserve_soc = None

    def _mode_for_action(self, action: str) -> str | None:
        mapping = {
            ACTION_SELF_CONSUMPTION: self.config.mode_self_consumption,
            ACTION_IDLE: self.config.mode_idle,
            ACTION_CHARGE: self.config.mode_charge,
            ACTION_DISCHARGE_EXPORT: self.config.mode_discharge_export,
        }
        val = mapping.get(action, "")
        return val if val else None

    def _flow_for_action(self, action: str) -> str | None:
        mapping = {
            ACTION_CHARGE: self.config.flow_charge,
            ACTION_DISCHARGE_EXPORT: self.config.flow_discharge,
            ACTION_IDLE: self.config.flow_idle,
        }
        val = mapping.get(action, "")
        return val if val else None

    @staticmethod
    def split_and_clamp_power(
        total_requested_w: float,
        unit_count: int,
        battery: BatteryConfig,
        is_charge: bool,
    ) -> tuple[float, list[float]]:
        """Clamp total power to connection-group guardrail and split safely across units.

        Guarantees:
        - total <= min(configured_max_w, connection_groups * max_power_per_unit_w)
        - each unit <= max_power_per_unit_w (e.g., 3,500 W per 16A connection group)
        """
        n_units = max(1, unit_count)
        configured_cap = (
            battery.max_charge_power_w if is_charge else battery.max_discharge_power_w
        )
        hard_total_cap = min(configured_cap, battery.hard_max_power_w)
        clamped_total = max(0.0, min(abs(float(total_requested_w)), hard_total_cap))

        per_unit_raw = clamped_total / n_units
        per_unit_clamped = min(per_unit_raw, battery.max_power_per_unit_w)
        per_unit_list = [round(per_unit_clamped, 1) for _ in range(n_units)]
        effective_total = round(sum(per_unit_list), 1)
        return effective_total, per_unit_list

    def _check_manual_override(
        self, now: datetime, read_state: StateReader | None
    ) -> bool:
        """Detect if user manually changed the battery mode outside SolixFlow."""
        if self._override_until is not None:
            if now < self._override_until:
                return True
            # Override pause expired: clear last_applied state so live control resumes cleanly
            # and re-sends the scheduled mode instead of re-triggering on the user's manual mode.
            self._override_until = None
            self._last_applied_mode = None
            self._last_applied_flow = None
            self._last_applied_w = None
            self._last_applied_reserve_soc = None
            return False

        if (
            read_state is None
            or self._last_applied_mode is None
            or not self.config.mode_select_entities
        ):
            return False

        # Give cloud-polled battery integrations a grace window after SolixFlow's own
        # mode switch so stale pre-switch HA state never triggers a false 60-min pause.
        if (
            self._last_mode_switch_at is not None
            and (now - self._last_mode_switch_at).total_seconds()
            < self.config.override_grace_seconds
        ):
            return False

        for ent_id in self.config.mode_select_entities:
            curr = read_state(ent_id)
            if curr is not None and curr not in ("unknown", "unavailable") and curr != self._last_applied_mode:
                self._override_until = now + timedelta(minutes=self.config.override_pause_minutes)
                return True
        return False

    async def apply_slot(
        self,
        slot: ScheduleSlot,
        battery: BatteryConfig,
        now: datetime,
        call_service: ServiceCaller | None = None,
        read_state: StateReader | None = None,
        sleep_fn: AsyncSleeper | None = None,
    ) -> ControlCommand:
        """Evaluate and (if live mode) dispatch control commands for the current LP slot."""
        action = slot.action
        # Pure solar-surplus charging (0 W intentional grid charge): delegate to native
        # Self-Consumption Mode so the battery's 1-second local meter loop soaks up 100% of
        # live excess PV and instantly throttles to 0 W if a cloud passes (no accidental grid import).
        pv_surplus_w = max(0.0, slot.solar_forecast_w - slot.load_forecast_w)
        grid_charge_w = max(0.0, slot.charge_w - pv_surplus_w)
        solar_only_charge = bool(
            action == ACTION_CHARGE
            and pv_surplus_w > 0.0
            and grid_charge_w < 50.0
            and self.config.mode_self_consumption
        )
        effective_action = ACTION_SELF_CONSUMPTION if solar_only_charge else action
        target_mode = self._mode_for_action(effective_action)

        # Determine unit count for power splitting
        if effective_action == ACTION_CHARGE:
            n_units = max(
                len(self.config.charge_number_entities),
                len(self.config.mode_select_entities),
                battery.connection_groups,
                1,
            )
            eff_total_w, per_unit_w = self.split_and_clamp_power(
                slot.charge_w, n_units, battery, is_charge=True
            )
            signed_total_w = eff_total_w
        elif effective_action == ACTION_DISCHARGE_EXPORT:
            n_units = max(
                len(self.config.discharge_number_entities),
                len(self.config.mode_select_entities),
                battery.connection_groups,
                1,
            )
            eff_total_w, per_unit_w = self.split_and_clamp_power(
                slot.discharge_w, n_units, battery, is_charge=False
            )
            signed_total_w = -eff_total_w
        elif effective_action == ACTION_SELF_CONSUMPTION:
            # Native battery Self-Consumption tracks live variable appliances & excess solar directly
            n_units = max(len(self.config.mode_select_entities), battery.connection_groups, 1)
            eff_total_w, per_unit_w = self.split_and_clamp_power(
                slot.charge_w if solar_only_charge else slot.discharge_w,
                n_units,
                battery,
                is_charge=solar_only_charge,
            )
            signed_total_w = eff_total_w if solar_only_charge else -eff_total_w
        else:
            # ACTION_IDLE: hold SoC untouched (0 W output)
            n_units = max(len(self.config.discharge_number_entities), battery.connection_groups, 1)
            per_unit_w = [0.0 for _ in range(n_units)]
            signed_total_w = 0.0

        # Shadow Mode: never call HA services
        if self.config.shadow_mode:
            cmd = ControlCommand(
                timestamp=now,
                action=action,
                target_mode=target_mode,
                total_target_w=signed_total_w,
                per_unit_target_w=per_unit_w,
                shadow_mode=True,
                applied=False,
                reason="shadow_mode",
            )
            self._last_command = cmd
            return cmd

        if call_service is None:
            cmd = ControlCommand(
                timestamp=now,
                action=action,
                target_mode=target_mode,
                total_target_w=signed_total_w,
                per_unit_target_w=per_unit_w,
                shadow_mode=False,
                applied=False,
                reason="no_service_caller",
            )
            self._last_command = cmd
            return cmd

        # Manual override check
        if self._check_manual_override(now, read_state):
            cmd = ControlCommand(
                timestamp=now,
                action=action,
                target_mode=target_mode,
                total_target_w=signed_total_w,
                per_unit_target_w=per_unit_w,
                shadow_mode=False,
                applied=False,
                reason="manual_override_paused",
            )
            self._last_command = cmd
            return cmd

        # Cooldown & deadband check
        target_flow = self._flow_for_action(effective_action)
        mode_changed = target_mode is not None and target_mode != self._last_applied_mode
        flow_changed = bool(
            self.config.flow_select_entities
            and target_flow is not None
            and (target_flow != self._last_applied_flow or mode_changed)
        )
        # In Self-Consumption (including pure solar-surplus capture), hardware tracks live
        # meter flows natively — forecast wattage changes alone should not trigger API calls.
        if (
            effective_action == ACTION_SELF_CONSUMPTION
            and not mode_changed
            and self._last_applied_w is not None
        ):
            watt_changed = False
        else:
            watt_changed = (
                self._last_applied_w is None
                or abs(signed_total_w - self._last_applied_w) >= self.config.wattage_deadband_w
            )
        reserve_pct = round(battery.min_soc_pct)
        reserve_changed = bool(
            self.config.reserve_soc_entities
            and reserve_pct != self._last_applied_reserve_soc
        )

        if (mode_changed or flow_changed) and self._last_mode_switch_at is not None:
            elapsed = (now - self._last_mode_switch_at).total_seconds()
            if elapsed < self.config.cooldown_seconds:
                cmd = ControlCommand(
                    timestamp=now,
                    action=action,
                    target_mode=target_mode,
                    total_target_w=signed_total_w,
                    per_unit_target_w=per_unit_w,
                    shadow_mode=False,
                    applied=False,
                    reason="cooldown_active",
                )
                self._last_command = cmd
                return cmd

        if not mode_changed and not flow_changed and not watt_changed and not reserve_changed:
            cmd = ControlCommand(
                timestamp=now,
                action=action,
                target_mode=target_mode,
                total_target_w=signed_total_w,
                per_unit_target_w=per_unit_w,
                shadow_mode=False,
                applied=False,
                reason="within_deadband",
            )
            self._last_command = cmd
            return cmd

        # Execute live commands in strict hardware-safe order:
        # 1) Operating Mode select -> 2) Grid Flow / Direction select -> 3) Power W -> 4) Reserve SoC
        try:
            if mode_changed and target_mode and self.config.mode_select_entities:
                for ent_id in self.config.mode_select_entities:
                    await call_service(
                        "select",
                        "select_option",
                        {"entity_id": ent_id, "option": target_mode},
                    )
                self._last_applied_mode = target_mode
                self._last_mode_switch_at = now
                if target_flow is None:
                    # Leaving external-control mode may make flow select unavailable/reset
                    self._last_applied_flow = None

                # Wait briefly if dependent flow/power entities are still transitioning out of
                # 'unavailable' after switching into external-control mode (returns immediately
                # as soon as all dependent entities are ready, up to mode_ready_timeout_seconds).
                dependent_entities: list[str] = []
                if flow_changed and target_flow:
                    dependent_entities.extend(self.config.flow_select_entities)
                if effective_action == ACTION_CHARGE:
                    dependent_entities.extend(self.config.charge_number_entities)
                elif effective_action == ACTION_DISCHARGE_EXPORT:
                    dependent_entities.extend(self.config.discharge_number_entities)
                elif effective_action == ACTION_IDLE:
                    dependent_entities.extend(self.config.discharge_number_entities)
                    dependent_entities.extend(self.config.charge_number_entities)

                if dependent_entities and read_state is not None:
                    sleeper = sleep_fn or asyncio.sleep
                    poll_interval = 0.5
                    max_polls = max(
                        1, int(round(self.config.mode_ready_timeout_seconds / poll_interval))
                    )
                    for _ in range(max_polls):
                        if all(
                            read_state(ent) not in (None, "unknown", "unavailable")
                            for ent in dependent_entities
                        ):
                            break
                        await sleeper(poll_interval)

            if flow_changed and target_flow and self.config.flow_select_entities:
                for ent_id in self.config.flow_select_entities:
                    await call_service(
                        "select",
                        "select_option",
                        {"entity_id": ent_id, "option": target_flow},
                    )
                self._last_applied_flow = target_flow
                self._last_mode_switch_at = now

            if mode_changed or flow_changed or watt_changed:
                if (
                    effective_action == ACTION_DISCHARGE_EXPORT
                    and self.config.discharge_number_entities
                ):
                    for idx, ent_id in enumerate(self.config.discharge_number_entities):
                        unit_w = per_unit_w[idx] if idx < len(per_unit_w) else per_unit_w[-1]
                        await call_service(
                            "number",
                            "set_value",
                            {"entity_id": ent_id, "value": round(unit_w)},
                        )
                elif effective_action == ACTION_IDLE:
                    idle_entities = list(
                        dict.fromkeys(
                            [
                                *self.config.discharge_number_entities,
                                *self.config.charge_number_entities,
                            ]
                        )
                    )
                    for ent_id in idle_entities:
                        await call_service(
                            "number",
                            "set_value",
                            {"entity_id": ent_id, "value": 0},
                        )
                elif effective_action == ACTION_CHARGE and self.config.charge_number_entities:
                    for idx, ent_id in enumerate(self.config.charge_number_entities):
                        unit_w = per_unit_w[idx] if idx < len(per_unit_w) else per_unit_w[-1]
                        await call_service(
                            "number",
                            "set_value",
                            {"entity_id": ent_id, "value": round(unit_w)},
                        )

            if reserve_changed:
                for ent_id in self.config.reserve_soc_entities:
                    await call_service(
                        "number",
                        "set_value",
                        {"entity_id": ent_id, "value": reserve_pct},
                    )
                self._last_applied_reserve_soc = reserve_pct
        except Exception:  # noqa: BLE001
            # Reset applied state (and switch cooldown timestamp) so the next cycle
            # or manual Re-optimize retries cleanly without getting blocked by cooldown.
            self._last_applied_mode = None
            self._last_applied_flow = None
            self._last_applied_w = None
            self._last_mode_switch_at = None
            cmd = ControlCommand(
                timestamp=now,
                action=action,
                target_mode=target_mode,
                total_target_w=signed_total_w,
                per_unit_target_w=per_unit_w,
                shadow_mode=False,
                applied=False,
                reason="service_error",
            )
            self._last_command = cmd
            return cmd

        self._last_applied_w = signed_total_w
        cmd = ControlCommand(
            timestamp=now,
            action=action,
            target_mode=target_mode,
            total_target_w=signed_total_w,
            per_unit_target_w=per_unit_w,
            shadow_mode=False,
            applied=True,
            reason="applied",
        )
        self._last_command = cmd
        return cmd
