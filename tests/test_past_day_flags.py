"""Unit tests for coordinator past-day Away / No Cooking flag persistence and refresh."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest


def _install_ha_stubs(monkeypatch: pytest.MonkeyPatch, fixed_now: datetime) -> None:
    """Register minimal Home Assistant module stubs scoped to a single test."""

    class _FakeDataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, hass: Any, logger: Any, *, name: str, update_interval: Any = None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data: Any = None

    class _FakeStore:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, hass: Any, version: int, key: str) -> None:
            self.hass = hass
            self.version = version
            self.key = key
            self.delayed_calls: int = 0
            self.saved: Any = None

        async def async_load(self) -> Any:
            return self.saved

        async def async_save(self, data: Any) -> None:
            self.saved = data

        def async_delay_save(self, data_func: Any, delay: float) -> None:
            self.delayed_calls += 1

    class _FakeSwitchEntity:
        def async_write_ha_state(self) -> None:
            pass

        def async_on_remove(self, unsub: Any) -> None:
            pass

        async def async_added_to_hass(self) -> None:
            pass

    class _FakeCoordinatorEntity:
        def __class_getitem__(cls, _item: Any) -> type:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

        async def async_added_to_hass(self) -> None:
            pass

    class _FakeRestoreEntity:
        async def async_get_last_state(self) -> Any:
            return None

    def _make_mod(name: str, attrs: dict[str, Any] | None = None) -> types.ModuleType:
        mod = types.ModuleType(name)
        for k, v in (attrs or {}).items():
            setattr(mod, k, v)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    dt_mod = _make_mod(
        "homeassistant.util.dt",
        {
            "now": lambda: fixed_now,
            "as_local": lambda dt: dt,
        },
    )
    _make_mod("homeassistant", {})
    _make_mod("homeassistant.util", {"dt": dt_mod})
    _make_mod("homeassistant.config_entries", {"ConfigEntry": object})
    _make_mod(
        "homeassistant.const",
        {
            "EVENT_HOMEASSISTANT_STARTED": "ha_started",
            "EVENT_HOMEASSISTANT_STOP": "ha_stop",
            "STATE_ON": "on",
        },
    )
    _make_mod(
        "homeassistant.core",
        {
            "CALLBACK_TYPE": Any,
            "Event": object,
            "HomeAssistant": object,
            "callback": lambda fn: fn,
        },
    )
    _make_mod("homeassistant.helpers", {})
    _make_mod("homeassistant.helpers.device_registry", {"DeviceInfo": dict})
    _make_mod("homeassistant.helpers.entity_platform", {"AddEntitiesCallback": Any})
    _make_mod(
        "homeassistant.helpers.event",
        {
            "async_track_state_change_event": lambda *a, **kw: (lambda: None),
            "async_track_time_change": lambda *a, **kw: (lambda: None),
            "async_track_time_interval": lambda *a, **kw: (lambda: None),
        },
    )
    _make_mod("homeassistant.helpers.restore_state", {"RestoreEntity": _FakeRestoreEntity})
    _make_mod("homeassistant.helpers.storage", {"Store": _FakeStore})
    _make_mod(
        "homeassistant.helpers.update_coordinator",
        {
            "CoordinatorEntity": _FakeCoordinatorEntity,
            "DataUpdateCoordinator": _FakeDataUpdateCoordinator,
        },
    )
    _make_mod("homeassistant.components", {})
    _make_mod("homeassistant.components.switch", {"SwitchEntity": _FakeSwitchEntity})

    # Ensure coordinator and switch modules reload cleanly against these stubs
    monkeypatch.delitem(sys.modules, "custom_components.solix_optimizer.coordinator", raising=False)
    monkeypatch.delitem(sys.modules, "custom_components.solix_optimizer.switch", raising=False)


class _DummyEntry:
    def __init__(self, entry_id: str = "test_entry", data: dict[str, Any] | None = None) -> None:
        self.entry_id = entry_id
        self.data = data or {}
        self.options: dict[str, Any] = {}


async def test_coordinator_retroactive_past_day_flags_persist_and_trigger_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling past-day Away/No Cooking persists flags, updates forecaster, and refreshes optimizer."""
    now = datetime(2026, 6, 29, 12, 0, tzinfo=UTC)  # Monday
    _install_ha_stubs(monkeypatch, now)

    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")
    switch_mod = importlib.import_module("custom_components.solix_optimizer.switch")

    entry = _DummyEntry()
    coord = coord_mod.SolixOptimizerCoordinator(hass=object(), entry=entry)

    # Track immediate fast re-optimize calls triggered by flag toggles
    reopt_calls: list[int] = []

    async def _fake_fast_reoptimize() -> None:
        reopt_calls.append(1)

    monkeypatch.setattr(coord, "_async_fast_reoptimize", _fake_fast_reoptimize)

    # Seed 4 normal Sundays at 18:00 (2000 W) and 10:00 (800 W), then yesterday (Sunday) as an outlier (150 W)
    yesterday_dt = now - timedelta(days=1)  # 2026-06-28 (Sunday)
    for w in range(4, 0, -1):
        d = yesterday_dt - timedelta(days=7 * w)
        coord.forecaster.observe(d.replace(hour=10, minute=0), 800.0)
        coord.forecaster.observe(d.replace(hour=18, minute=0), 2000.0)

    baseline_10 = coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0))
    baseline_18 = coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=18, minute=0))

    # Yesterday: low 150 W all day + record chart history so Yesterday is selectable
    coord.forecaster.observe(yesterday_dt.replace(hour=10, minute=0), 150.0)
    coord.forecaster.observe(yesterday_dt.replace(hour=18, minute=0), 150.0)
    coord._chart_history[yesterday_dt.date().isoformat()] = {
        yesterday_dt.replace(hour=18, minute=0).isoformat(): {"start": yesterday_dt.isoformat()}
    }

    assert coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=18, minute=0)) < baseline_18 - 150.0

    # Viewing Today (offset 0): switches report False and toggling is a safe no-op
    away_sw = switch_mod.SolixChartDayAwaySwitch(coord, entry)
    no_cook_sw = switch_mod.SolixChartDayNoCookingSwitch(coord, entry)
    assert away_sw.is_on is False
    assert away_sw.extra_state_attributes == {"date": None}
    await away_sw.async_turn_on()
    assert reopt_calls == []

    # Navigate chart to Yesterday (offset -1)
    coord.set_chart_day_offset(-1)
    assert away_sw.extra_state_attributes == {"date": yesterday_dt.date().isoformat()}

    # Toggle No Cooking ON via chart switch -> evening restored, morning still affected, refresh triggered
    await no_cook_sw.async_turn_on()
    assert no_cook_sw.is_on is True
    assert away_sw.is_on is False
    assert len(reopt_calls) == 1
    assert coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=18, minute=0)) == pytest.approx(
        baseline_18
    )
    assert coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0)) < baseline_10 - 50.0

    # Toggle Away ON via chart switch -> full day restored, refresh triggered immediately
    await away_sw.async_turn_on()
    assert away_sw.is_on is True
    assert len(reopt_calls) == 2
    assert coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0)) == pytest.approx(
        baseline_10
    )

    # Verify flags persisted alongside daily chart history and round-trip into a fresh coordinator
    exported_history = coord._export_chart_history_dict()
    assert exported_history["day_flags"] == {
        yesterday_dt.date().isoformat(): {"away": True, "no_cooking": True}
    }
    exported_habits = coord.forecaster.to_dict()

    coord2 = coord_mod.SolixOptimizerCoordinator(hass=object(), entry=entry)
    coord2.forecaster.load_dict(exported_habits)
    coord2._load_chart_history_dict(exported_history, now.date())
    coord2._sync_day_flags_from_stores(now.date())

    assert coord2.get_day_flags(yesterday_dt.date()) == {"away": True, "no_cooking": True}
    assert coord2.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0)) == pytest.approx(
        baseline_10
    )
    assert coord2.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=18, minute=0)) == pytest.approx(
        baseline_18
    )

    # Rejects dates outside [today - 7d, today - 1d]
    assert await coord.async_set_past_day_flag(now.date(), away=True) is False
    assert await coord.async_set_past_day_flag(now.date() - timedelta(days=8), away=True) is False
