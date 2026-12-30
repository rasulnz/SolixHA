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
    class _FakeSelectEntity:
        _attr_options: list[str] = []

        @property
        def options(self) -> list[str]:
            return self._attr_options

        def async_write_ha_state(self) -> None:
            pass

    _make_mod("homeassistant.components", {})
    _make_mod("homeassistant.components.switch", {"SwitchEntity": _FakeSwitchEntity})
    _make_mod("homeassistant.components.select", {"SelectEntity": _FakeSelectEntity})

    # Ensure coordinator, switch, and select modules reload cleanly against these stubs
    monkeypatch.delitem(sys.modules, "custom_components.solix_optimizer.coordinator", raising=False)
    monkeypatch.delitem(sys.modules, "custom_components.solix_optimizer.switch", raising=False)
    monkeypatch.delitem(sys.modules, "custom_components.solix_optimizer.select", raising=False)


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

    # Toggle Away ON via chart switch -> mutually exclusive (auto-clears No Cooking), full day restored
    await away_sw.async_turn_on()
    assert away_sw.is_on is True
    assert no_cook_sw.is_on is False
    assert len(reopt_calls) == 2
    assert coord.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0)) == pytest.approx(
        baseline_10
    )

    # Verify flags persisted alongside daily chart history and round-trip into a fresh coordinator
    exported_history = coord._export_chart_history_dict()
    assert exported_history["day_flags"] == {
        yesterday_dt.date().isoformat(): {
            "away": True,
            "no_cooking": False,
            "home_all_day": False,
        }
    }
    exported_habits = coord.forecaster.to_dict()

    coord2 = coord_mod.SolixOptimizerCoordinator(hass=object(), entry=entry)
    coord2.forecaster.load_dict(exported_habits)
    coord2._load_chart_history_dict(exported_history, now.date())
    coord2._sync_day_flags_from_stores(now.date())

    assert coord2.get_day_flags(yesterday_dt.date()) == {
        "away": True,
        "no_cooking": False,
        "home_all_day": False,
    }
    assert coord2.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=10, minute=0)) == pytest.approx(
        baseline_10
    )
    assert coord2.forecaster.predict_slot_baseline(yesterday_dt.replace(hour=18, minute=0)) == pytest.approx(
        baseline_18
    )

    # Rejects dates outside [today - 7d, today - 1d]
    assert await coord.async_set_past_day_flag(now.date(), away=True) is False
    assert await coord.async_set_past_day_flag(now.date() - timedelta(days=8), away=True) is False


async def test_vacation_mode_clears_today_stale_flags_and_utc_bucket_uses_local_tz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching Away -> Vacation clears stale today flags, and UTC telemetry buckets normalize to local tz."""
    from datetime import timezone

    cet = timezone(timedelta(hours=1))
    now_local = datetime(2026, 6, 29, 0, 20, tzinfo=cet)  # 00:20 local = 23:20 UTC previous day!
    _install_ha_stubs(monkeypatch, now_local)
    # Override as_local stub so UTC datetimes genuinely convert to CET (+01:00)
    dt_mod = sys.modules["homeassistant.util.dt"]
    monkeypatch.setattr(dt_mod, "as_local", lambda dt: dt.astimezone(cet))

    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")
    entry = _DummyEntry()
    coord = coord_mod.SolixOptimizerCoordinator(hass=object(), entry=entry)

    async def _fake_fast_reoptimize() -> None:
        return None

    monkeypatch.setattr(coord, "_async_fast_reoptimize", _fake_fast_reoptimize)

    # 1. Turn Away Today ON -> flags today; switch to Vacation Mode -> clears stale Away flag;
    #    Home All Day ON -> sets home_all_day flag
    await coord.async_set_away_today(True)
    assert coord.get_day_flags(now_local.date()) == {
        "away": True,
        "no_cooking": False,
        "home_all_day": False,
    }
    await coord.async_set_vacation_mode(True)
    assert coord.get_day_flags(now_local.date()) == {
        "away": False,
        "no_cooking": False,
        "home_all_day": False,
    }
    await coord.async_set_home_all_day(True)
    assert coord.get_day_flags(now_local.date()) == {
        "away": False,
        "no_cooking": False,
        "home_all_day": True,
    }

    # 2. Simulate HA async_track_time_interval passing a UTC timestamp (2026-06-28 23:20 UTC == 2026-06-29 00:20 CET)
    from custom_components.solix_optimizer.models import LoadBreakdown

    monkeypatch.setattr(
        coord,
        "_sample_load_breakdown",
        lambda: LoadBreakdown(
            p1_net_w=400.0,
            pv_w=0.0,
            battery_charge_w=0.0,
            battery_discharge_w=0.0,
            battery_net_w=0.0,
            reconstructed_load_w=400.0,
            pv_included_in_balance=True,
        ),
    )
    utc_now = now_local.astimezone(UTC)
    await coord._handle_telemetry_sample(utc_now)
    assert coord._bucket_start is not None
    assert coord._bucket_start.date() == now_local.date()
    assert coord._bucket_start.hour == 0
    assert coord._bucket_start.minute == 15


def test_reinstall_auto_recovers_prior_storage_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Reinstalling with a new entry_id automatically finds the newest prior .storage/ file."""
    import json

    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    _install_ha_stubs(monkeypatch, now)
    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")

    storage_dir = tmp_path / ".storage"
    storage_dir.mkdir()
    old_savings = storage_dir / "solix_optimizer_savings_OLD_ENTRY_ID"
    old_savings.write_text(
        json.dumps(
            {
                "version": 1,
                "key": "solix_optimizer_savings_OLD_ENTRY_ID",
                "data": {"daily": {"2026-12-26": {"net": 1.45, "gross": 1.60, "deg": 0.15, "n": 96}}},
            }
        ),
        encoding="utf-8",
    )

    class _FakeConfig:
        def path(self, *parts: str) -> str:
            return str(tmp_path.joinpath(*parts))

    class _FakeHass:
        config = _FakeConfig()

    coord = coord_mod.SolixOptimizerCoordinator(
        hass=_FakeHass(), entry=_DummyEntry(entry_id="NEW_ENTRY_ID")
    )
    recovered = coord._find_latest_legacy_store_data("solix_optimizer_savings")
    assert recovered is not None
    assert recovered["daily"]["2026-12-26"]["net"] == 1.45


async def test_savings_browse_period_select_and_coordinator_stepping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies Month/Year/Years select entity and RAM-only stepping in coordinator."""
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    _install_ha_stubs(monkeypatch, now)
    coord_mod = importlib.import_module("custom_components.solix_optimizer.coordinator")
    select_mod = importlib.import_module("custom_components.solix_optimizer.select")

    assert select_mod._PERIOD_OPTIONS == ["Month", "Year", "Years"]

    class _FakeHass:
        config = object()

    coord = coord_mod.SolixOptimizerCoordinator(hass=_FakeHass(), entry=_DummyEntry())
    assert coord.savings_browse_period == "month"
    assert coord.savings_browse_offset == 0

    sel = select_mod.SolixSavingsPeriodSelect(coord, _DummyEntry())
    assert sel.options == ["Month", "Year", "Years"]
    assert sel.current_option == "Month"

    # Selecting option updates coordinator
    await sel.async_select_option("Year")
    assert coord.savings_browse_period == "year"
    assert sel.current_option == "Year"

    await sel.async_select_option("Years")
    assert coord.savings_browse_period == "years"
    assert sel.current_option == "Years"

    # Invalid / legacy options fall back to current or Month
    await sel.async_select_option("invalid_option")
    assert coord.savings_browse_period == "years"
    coord.savings_browse_period = "unknown"
    assert sel.current_option == "Month"

    # Step and reset in RAM
    coord.savings_browse_period = "years"
    coord.step_savings_browse_offset(1)
    # Years has max_browse_offset 0 -> remains 0
    assert coord.savings_browse_offset == 0

    coord.set_savings_browse_period("month")
    assert coord.savings_browse_period == "month"
    coord.reset_savings_browse_offset()
    assert coord.savings_browse_offset == 0
