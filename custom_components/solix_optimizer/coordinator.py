"""Home Assistant DataUpdateCoordinator for SolixFlow.

AGENT ARCHITECTURE & SD-CARD INVARIANTS (READ BEFORE MODIFYING):
1. Zero C/pip dependencies: Must run natively on Raspberry Pi 4 HA OS (Alpine/musl).
2. Flash write protection:
   - 60s telemetry (`_bucket_samples`) and UI navigation offsets stay STRICTLY in RAM.
   - `.storage/` persistence (`_habit_store`, `_savings_store`, `_history_store`) MUST use
     single-shot 3-hour `async_delay_save(..., STORAGE_SAVE_DELAY_SECONDS)` (without
     resetting the timer on every 15-min tick) + dirty-only shutdown flush.
   - `Reconstructed Household Load` state pushes are throttled (>= 25 W & >= 5 min).
3. Fast UI toggles: Keep `_cached_price_slots` & `_cached_solar_forecast_w` in RAM so
   user toggle/slider changes call `_async_fast_reoptimize()` (< 15 ms) without HTTP lag.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .backup import (
    create_backup_payload,
    read_backup_file,
    validate_and_restore_backup,
    write_backup_file,
)
from .const import (
    ACTION_IDLE,
    CHART_HISTORY_BACKFILL_VERSION,
    CHART_HISTORY_RETENTION_DAYS,
    CONF_ALLOW_GRID_EXPORT,
    CONF_APPLY_VAT_TO_SELL,
    CONF_AWAY_SCALE_FACTOR,
    CONF_BATTERY_CHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_MODE_SELECT_ENTITIES,
    CONF_BATTERY_POWER_ENTITIES,
    CONF_BATTERY_RESERVE_SOC_ENTITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_BATTERY_TEMPERATURE_ENTITY,
    CONF_BUY_FEE_EX_VAT,
    CONF_CAPACITY_KWH,
    CONF_COLD_CAPACITY_FACTOR_0C,
    CONF_COLD_CHARGE_FACTOR_0C,
    CONF_COLD_CHARGE_FACTOR_5C,
    CONF_COLD_DERATING_START_C,
    CONF_COLD_DISCHARGE_FACTOR_0C,
    CONF_CONNECTION_GROUPS,
    CONF_DEGRADATION_COST,
    CONF_ENERGY_TAX_EX_VAT,
    CONF_HABIT_WINDOW_WEEKS,
    CONF_HOME_ALL_DAY_SCALE_FACTOR,
    CONF_INVERT_BATTERY_POWER_SIGN,
    CONF_MAX_CHARGE_POWER_W,
    CONF_MAX_DISCHARGE_POWER_W,
    CONF_MAX_POWER_PER_UNIT_W,
    CONF_MAX_SOC_PCT,
    CONF_MIN_PROFIT_MARGIN,
    CONF_MIN_SOC_PCT,
    CONF_MIN_SWITCH_GAIN_EUR,
    CONF_MODE_CHARGE,
    CONF_MODE_DISCHARGE_EXPORT,
    CONF_MODE_IDLE,
    CONF_MODE_SELF_CONSUMPTION,
    CONF_NO_COOKING_END_HOUR,
    CONF_NO_COOKING_REDUCTION_W,
    CONF_NO_COOKING_START_HOUR,
    CONF_P1_EXPORT_POWER_ENTITY,
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICE_SELL_ENTITY,
    CONF_PRICING_MODE,
    CONF_PV_AZIMUTH_DEG,
    CONF_PV_COUPLING_MODE,
    CONF_PV_PEAK_KWP,
    CONF_PV_POWER_ENTITY,
    CONF_PV_TILT_DEG,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_SALDERING_ENABLED,
    CONF_SELL_FEE_EX_VAT,
    CONF_SELL_SENSOR_EXTRA_FEE,
    CONF_SELL_SENSOR_IS_EX_VAT,
    CONF_SHADOW_MODE,
    CONF_SOLAR_FORECAST_ENTITY,
    CONF_VACATION_BASELOAD_W,
    CONF_VACATION_MIN_DISCHARGE_W,
    CONF_VAT_RATE,
    CONF_WEATHER_FALLBACK_ENTITY,
    DEFAULT_APPLY_VAT_TO_SELL,
    DEFAULT_AWAY_SCALE_FACTOR,
    DEFAULT_BACKUP_FILENAME,
    DEFAULT_BOOTSTRAP_DAYS,
    DEFAULT_BUY_FEE_EX_VAT,
    DEFAULT_CAPACITY_KWH,
    DEFAULT_COLD_CAPACITY_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_0C,
    DEFAULT_COLD_CHARGE_FACTOR_5C,
    DEFAULT_COLD_DERATING_START_C,
    DEFAULT_COLD_DISCHARGE_FACTOR_0C,
    DEFAULT_CONNECTION_GROUPS,
    DEFAULT_DEGRADATION_COST_EUR_KWH,
    DEFAULT_ENERGY_TAX_EX_VAT,
    DEFAULT_HABIT_WINDOW_WEEKS,
    DEFAULT_HISTORY_FALLBACK_DAYS,
    DEFAULT_HOME_ALL_DAY_END_HOUR,
    DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
    DEFAULT_HOME_ALL_DAY_START_HOUR,
    DEFAULT_MAX_CHARGE_POWER_W,
    DEFAULT_MAX_DISCHARGE_POWER_W,
    DEFAULT_MAX_POWER_PER_UNIT_W,
    DEFAULT_MAX_SOC_PCT,
    DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
    DEFAULT_MIN_SOC_PCT,
    DEFAULT_MIN_SWITCH_GAIN_EUR,
    DEFAULT_NO_COOKING_END_HOUR,
    DEFAULT_NO_COOKING_REDUCTION_W,
    DEFAULT_NO_COOKING_START_HOUR,
    DEFAULT_PV_AZIMUTH_DEG,
    DEFAULT_PV_TILT_DEG,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SALDERING_ENABLED,
    DEFAULT_SELL_FEE_EX_VAT,
    DEFAULT_VACATION_BASELOAD_W,
    DEFAULT_VACATION_MIN_DISCHARGE_W,
    DEFAULT_VAT_RATE,
    DOMAIN,
    MIN_HABIT_BOOTSTRAP_OBSERVATIONS,
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
    PV_COUPLING_AC,
    RECONSTRUCTED_LOAD_PUBLISH_INTERVAL_SECONDS,
    RECONSTRUCTED_LOAD_PUBLISH_MIN_DELTA_W,
    STORAGE_KEY_CHART_HISTORY,
    STORAGE_KEY_HABITS,
    STORAGE_KEY_SAVINGS,
    STORAGE_SAVE_DELAY_SECONDS,
    STORAGE_VERSION,
    TELEMETRY_SAMPLE_INTERVAL_SECONDS,
)
from .controller import ControllerConfig, SolixController
from .forecaster import (
    BackfillSensorConfig,
    ChartHistoryBackfillConfig,
    HabitForecaster,
    backfill_forecaster_from_recorder_data,
    build_chart_history_slot,
    compute_home_all_day_until,
    entities_needing_state_history_fallback,
    merge_chart_history_slots,
    reconstruct_chart_history_slots,
    reconstruct_gross_load,
)
from .models import (
    BatteryConfig,
    ColdDeratingConfig,
    ControlCommand,
    LoadBreakdown,
    LoadModifier,
    OptimizationInput,
    OptimizationResult,
    apply_temperature_derating,
)
from .optimizer import optimize_schedule
from .price_adapter import (
    TariffConfig,
    build_price_slots,
    convert_nordpool_service_response,
)
from .savings import SavingsTracker
from .solar_adapter import align_solar_forecast, apply_live_solar_nowcast, build_solar_forecast

_LOGGER = logging.getLogger(__name__)


def build_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Shared Home Assistant DeviceInfo across all SolixFlow entity platforms."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="SolixFlow",
        manufacturer="SolixFlow",
        model="Deterministic LP Optimizer",
    )


def _to_watts(state_val: str, unit: str | None) -> float | None:
    """Parse HA sensor state into Watts (converting kW -> W automatically)."""
    try:
        val = float(state_val)
    except (TypeError, ValueError):
        return None
    if unit and unit.strip().lower() == "kw":
        return val * 1000.0
    return val


class SolixOptimizerCoordinator(DataUpdateCoordinator[OptimizationResult | None]):
    """Central coordinator managing forecasting, LP optimization, savings, and control."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=None,  # Driven by exact 15-min boundaries + state/event triggers
        )
        self.entry = entry
        self._cfg: dict[str, Any] = {**entry.data, **entry.options}

        # Core engines
        self.forecaster = HabitForecaster(
            habit_window_weeks=int(
                self._cfg.get(CONF_HABIT_WINDOW_WEEKS, DEFAULT_HABIT_WINDOW_WEEKS)
            ),
            no_cooking_start_hour=int(
                self._cfg.get(CONF_NO_COOKING_START_HOUR, DEFAULT_NO_COOKING_START_HOUR)
            ),
            no_cooking_end_hour=int(
                self._cfg.get(CONF_NO_COOKING_END_HOUR, DEFAULT_NO_COOKING_END_HOUR)
            ),
        )
        self.savings = SavingsTracker()
        self.battery = self._build_battery_config()
        self.controller = SolixController(self._build_controller_config())

        # HA deferred storage (3h delay protects Raspberry Pi SD card)
        self._habit_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_HABITS}_{entry.entry_id}"
        )
        self._savings_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_SAVINGS}_{entry.entry_id}"
        )
        self._history_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_CHART_HISTORY}_{entry.entry_id}"
        )
        # Track active 3-hour deferred save timers so 15-min ticks neither starve the
        # 3-hour flush (by resetting the debounce) nor clear is_dirty before disk write.
        self._habit_save_pending: bool = False
        self._savings_save_pending: bool = False
        self._history_save_pending: bool = False

        # Runtime one-shot daily event toggles (auto-reset at midnight)
        self.no_cooking_tonight: bool = False
        self.away_today: bool = False
        # Smart one-shot high-load toggle (resets at midnight, or tomorrow midnight if enabled >= 18:00)
        self.home_all_day: bool = False
        self.home_all_day_until: date | None = None
        # Persistent Vacation Mode (stays ON until manually cancelled; survives midnight & reboots)
        self.vacation_mode: bool = False
        # Dashboard UI chart day browser: +1 = Tomorrow, 0 = Today, -1..-7 = Past days
        self.show_tomorrow: bool = False
        self.chart_day_offset: int = 0
        # In-RAM Euro Savings browser state (never written to SD card)
        self.savings_browse_period: str = "day"  # day | week | month | year
        self.savings_browse_offset: int = 0  # 0 = current, 1 = previous, ...

        # In-RAM 15-min telemetry accumulator & 7-day persisted chart history
        self._bucket_start: datetime | None = None
        self._bucket_samples: list[LoadBreakdown] = []
        self._chart_history: dict[str, dict[str, dict[str, Any]]] = {}
        self._chart_day_flags: dict[str, dict[str, bool]] = {}
        self._chart_history_dirty: bool = False
        self._chart_history_backfilled: bool = False
        self._startup_backfill_scheduled: bool = False
        self._cached_price_slots: list[Any] = []
        self._cached_solar_forecast_w: list[float] = []
        self._latest_breakdown: LoadBreakdown | None = None
        self._last_published_load_w: float | None = None
        self._last_published_load_at: datetime | None = None
        self._last_solar_trigger_at: datetime | None = None
        self._last_full_refresh_at: datetime | None = None
        self._last_slot_planned_savings: float = 0.0
        self._last_slot_buy_price: float = 0.25
        self._last_slot_sell_price: float = 0.15

        self._unsubs: list[CALLBACK_TYPE] = []
        self._load_listeners: list[Callable[[], None]] = []
        self._savings_browser_listeners: list[Callable[[], None]] = []
        self._chart_day_listeners: list[Callable[[], None]] = []

    def _build_battery_config(self) -> BatteryConfig:
        return BatteryConfig(
            capacity_kwh=float(self._cfg.get(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH)),
            connection_groups=int(
                self._cfg.get(CONF_CONNECTION_GROUPS, DEFAULT_CONNECTION_GROUPS)
            ),
            max_power_per_unit_w=float(
                self._cfg.get(CONF_MAX_POWER_PER_UNIT_W, DEFAULT_MAX_POWER_PER_UNIT_W)
            ),
            max_charge_power_w=float(
                self._cfg.get(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W)
            ),
            max_discharge_power_w=float(
                self._cfg.get(CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W)
            ),
            round_trip_efficiency=float(
                self._cfg.get(CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY)
            ),
            min_soc_pct=float(self._cfg.get(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT)),
            max_soc_pct=float(self._cfg.get(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT)),
            degradation_cost_eur_kwh=float(
                self._cfg.get(CONF_DEGRADATION_COST, DEFAULT_DEGRADATION_COST_EUR_KWH)
            ),
            min_profit_margin_eur_kwh=float(
                self._cfg.get(CONF_MIN_PROFIT_MARGIN, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH)
            ),
            min_switch_gain_eur=float(
                self._cfg.get(CONF_MIN_SWITCH_GAIN_EUR, DEFAULT_MIN_SWITCH_GAIN_EUR)
            ),
            allow_grid_export=bool(self._cfg.get(CONF_ALLOW_GRID_EXPORT, True)),
        )

    def _build_cold_derating_config(self) -> ColdDeratingConfig:
        return ColdDeratingConfig(
            start_temp_c=float(
                self._cfg.get(CONF_COLD_DERATING_START_C, DEFAULT_COLD_DERATING_START_C)
            ),
            charge_factor_5c=float(
                self._cfg.get(CONF_COLD_CHARGE_FACTOR_5C, DEFAULT_COLD_CHARGE_FACTOR_5C)
            ),
            charge_factor_0c=float(
                self._cfg.get(CONF_COLD_CHARGE_FACTOR_0C, DEFAULT_COLD_CHARGE_FACTOR_0C)
            ),
            discharge_factor_0c=float(
                self._cfg.get(
                    CONF_COLD_DISCHARGE_FACTOR_0C, DEFAULT_COLD_DISCHARGE_FACTOR_0C
                )
            ),
            capacity_factor_0c=float(
                self._cfg.get(CONF_COLD_CAPACITY_FACTOR_0C, DEFAULT_COLD_CAPACITY_FACTOR_0C)
            ),
        )

    def _build_controller_config(self) -> ControllerConfig:
        return ControllerConfig(
            mode_select_entities=list(
                self._cfg.get(CONF_BATTERY_MODE_SELECT_ENTITIES, [])
            ),
            discharge_number_entities=list(
                self._cfg.get(CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES, [])
            ),
            charge_number_entities=list(
                self._cfg.get(CONF_BATTERY_CHARGE_NUMBER_ENTITIES, [])
            ),
            reserve_soc_entities=list(
                self._cfg.get(CONF_BATTERY_RESERVE_SOC_ENTITIES, [])
            ),
            mode_self_consumption=str(self._cfg.get(CONF_MODE_SELF_CONSUMPTION, "")),
            mode_idle=str(self._cfg.get(CONF_MODE_IDLE, "")),
            mode_charge=str(self._cfg.get(CONF_MODE_CHARGE, "")),
            mode_discharge_export=str(self._cfg.get(CONF_MODE_DISCHARGE_EXPORT, "")),
            shadow_mode=bool(self._cfg.get(CONF_SHADOW_MODE, True)),
        )

    def _build_tariff_config(self) -> TariffConfig:
        return TariffConfig(
            pricing_mode=str(
                self._cfg.get(CONF_PRICING_MODE, PRICING_MODE_BUY_ALL_IN_DERIVED_SELL)
            ),
            vat_rate=float(self._cfg.get(CONF_VAT_RATE, DEFAULT_VAT_RATE)),
            energy_tax_ex_vat=float(
                self._cfg.get(CONF_ENERGY_TAX_EX_VAT, DEFAULT_ENERGY_TAX_EX_VAT)
            ),
            buy_fee_ex_vat=float(self._cfg.get(CONF_BUY_FEE_EX_VAT, DEFAULT_BUY_FEE_EX_VAT)),
            sell_fee_ex_vat=float(self._cfg.get(CONF_SELL_FEE_EX_VAT, DEFAULT_SELL_FEE_EX_VAT)),
            apply_vat_to_sell=bool(
                self._cfg.get(CONF_APPLY_VAT_TO_SELL, DEFAULT_APPLY_VAT_TO_SELL)
            ),
            saldering_enabled=bool(
                self._cfg.get(CONF_SALDERING_ENABLED, DEFAULT_SALDERING_ENABLED)
            ),
            sell_sensor_is_ex_vat=bool(self._cfg.get(CONF_SELL_SENSOR_IS_EX_VAT, False)),
            sell_sensor_extra_fee=float(self._cfg.get(CONF_SELL_SENSOR_EXTRA_FEE, 0.0)),
        )

    @property
    def latest_breakdown(self) -> LoadBreakdown | None:
        return self._latest_breakdown

    @property
    def last_command(self) -> ControlCommand | None:
        return self.controller.last_command

    def active_modifiers(self) -> list[LoadModifier]:
        """Return currently active built-in event modifiers (Vacation overrides daily toggles)."""
        if self.vacation_mode:
            return [
                LoadModifier(
                    name="vacation_mode",
                    active=True,
                    start_hour=0,
                    end_hour=0,  # Full 24h
                    override_w=float(
                        self._cfg.get(CONF_VACATION_BASELOAD_W, DEFAULT_VACATION_BASELOAD_W)
                    ),
                    all_days=True,  # Applies to Today AND Tomorrow across entire horizon
                    pause_habit_learning=True,
                )
            ]

        baseload_w = float(
            self._cfg.get(CONF_VACATION_BASELOAD_W, DEFAULT_VACATION_BASELOAD_W)
        )
        mods: list[LoadModifier] = []
        if self.no_cooking_tonight:
            mods.append(
                LoadModifier(
                    name="no_cooking_tonight",
                    active=True,
                    start_hour=int(
                        self._cfg.get(CONF_NO_COOKING_START_HOUR, DEFAULT_NO_COOKING_START_HOUR)
                    ),
                    end_hour=int(
                        self._cfg.get(CONF_NO_COOKING_END_HOUR, DEFAULT_NO_COOKING_END_HOUR)
                    ),
                    delta_w=-abs(
                        float(
                            self._cfg.get(
                                CONF_NO_COOKING_REDUCTION_W, DEFAULT_NO_COOKING_REDUCTION_W
                            )
                        )
                    ),
                    scale_factor=1.0,
                    min_load_w=max(200.0, baseload_w),
                    pause_habit_learning=True,
                )
            )
        if self.away_today:
            mods.append(
                LoadModifier(
                    name="away_today",
                    active=True,
                    start_hour=0,
                    end_hour=0,  # Full 24h day
                    delta_w=0.0,
                    scale_factor=float(
                        self._cfg.get(CONF_AWAY_SCALE_FACTOR, DEFAULT_AWAY_SCALE_FACTOR)
                    ),
                    min_load_w=baseload_w,
                    pause_habit_learning=True,
                )
            )
        if self.home_all_day:
            mods.append(
                LoadModifier(
                    name="home_all_day",
                    active=True,
                    start_hour=DEFAULT_HOME_ALL_DAY_START_HOUR,
                    end_hour=DEFAULT_HOME_ALL_DAY_END_HOUR,
                    delta_w=0.0,
                    scale_factor=float(
                        self._cfg.get(
                            CONF_HOME_ALL_DAY_SCALE_FACTOR,
                            DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
                        )
                    ),
                    min_load_w=0.0,
                    active_until=self.home_all_day_until,
                    pause_habit_learning=True,
                )
            )
        return mods

    def register_load_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe sensor.reconstructed_load for throttled updates."""
        self._load_listeners.append(cb)

        def _unsub() -> None:
            if cb in self._load_listeners:
                self._load_listeners.remove(cb)

        return _unsub

    def register_savings_browser_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to instant in-RAM Euro Savings browser navigation updates."""
        self._savings_browser_listeners.append(cb)

        def _unsub() -> None:
            if cb in self._savings_browser_listeners:
                self._savings_browser_listeners.remove(cb)

        return _unsub

    def _notify_savings_browser(self) -> None:
        for cb in list(self._savings_browser_listeners):
            cb()

    def set_savings_browse_period(self, period: str) -> None:
        """Switch Euro Savings browser granularity (day/week/month/year) and reset to current."""
        if period in ("day", "week", "month", "year"):
            self.savings_browse_period = period
            self.savings_browse_offset = 0
            self._notify_savings_browser()

    def step_savings_browse_offset(self, delta: int) -> None:
        """Step Euro Savings browser backward (+1) or forward (-1) in RAM, clamped to recorded data."""
        max_off = self.savings.max_browse_offset(
            dt_util.as_local(dt_util.now()).date(), self.savings_browse_period
        )
        new_off = max(0, min(max_off, self.savings_browse_offset + int(delta)))
        if new_off != self.savings_browse_offset:
            self.savings_browse_offset = new_off
            self._notify_savings_browser()

    def reset_savings_browse_offset(self) -> None:
        """Jump Euro Savings browser back to Today / This Week / This Month / This Year."""
        if self.savings_browse_offset != 0:
            self.savings_browse_offset = 0
            self._notify_savings_browser()

    # ------------------------------------------------------------------
    # 7-Day Chart History Browser (RAM navigation + 3h deferred .storage)
    # ------------------------------------------------------------------
    @staticmethod
    def chart_day_label_for_offset(offset: int) -> str:
        """Convert integer day offset (+1..0..-7) to UI label."""
        if offset == 1:
            return "Tomorrow"
        if offset == 0:
            return "Today"
        if offset == -1:
            return "Yesterday"
        return f"{abs(offset)} days ago"

    @staticmethod
    def chart_day_offset_for_label(label: str) -> int:
        """Parse UI label ('Tomorrow', 'Today', 'Yesterday', '2 days ago') to day offset."""
        clean = label.strip().lower()
        if clean == "tomorrow":
            return 1
        if clean == "today":
            return 0
        if clean == "yesterday":
            return -1
        if clean.endswith(" days ago"):
            try:
                n = int(clean.split()[0])
                if 2 <= n <= CHART_HISTORY_RETENTION_DAYS:
                    return -n
            except ValueError:
                pass
        return 0

    def register_chart_day_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to instant in-RAM Chart Day navigation updates."""
        self._chart_day_listeners.append(cb)

        def _unsub() -> None:
            if cb in self._chart_day_listeners:
                self._chart_day_listeners.remove(cb)

        return _unsub

    def _notify_chart_day(self) -> None:
        for cb in list(self._chart_day_listeners):
            cb()

    def valid_chart_day_offsets(self, ref_date: date | None = None) -> list[int]:
        """Return valid chart day offsets in descending order (+1, 0, and past days with data)."""
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return [1, 0] + [
            -d
            for d in range(1, CHART_HISTORY_RETENTION_DAYS + 1)
            if self._chart_history.get((today - timedelta(days=d)).isoformat())
        ]

    def min_chart_day_offset(self, ref_date: date | None = None) -> int:
        """Earliest past day offset (-1..-7) that actually has recorded chart history, or 0."""
        return min(self.valid_chart_day_offsets(ref_date))

    def available_chart_day_options(self, ref_date: date | None = None) -> list[str]:
        """Return selectable chart days: Tomorrow, Today, plus past days with data (up to 7d)."""
        return [
            self.chart_day_label_for_offset(off)
            for off in self.valid_chart_day_offsets(ref_date)
        ]

    def set_chart_day_offset(self, offset: int) -> None:
        """Set active chart day (+1=Tomorrow, 0=Today, -1..-7=past days with data)."""
        valid_offsets = self.valid_chart_day_offsets()
        target = int(offset)
        if target in valid_offsets:
            clamped = target
        else:
            # Clamp to the closest valid offset so UI never lands on an empty date
            clamped = min(valid_offsets, key=lambda off: (abs(off - target), -off))
        if clamped != self.chart_day_offset:
            self.chart_day_offset = clamped
            self.show_tomorrow = clamped == 1
            self._notify_chart_day()

    def step_chart_day_offset(self, delta: int) -> None:
        """Step chart day backward (-1) or forward (+1), skipping empty past days."""
        valid_offsets = self.valid_chart_day_offsets()
        if self.chart_day_offset not in valid_offsets:
            self.set_chart_day_offset(0)
            return
        idx = valid_offsets.index(self.chart_day_offset)
        # valid_offsets is descending (+1, 0, -1, ...): delta < 0 means older (idx + 1)
        new_idx = max(0, min(len(valid_offsets) - 1, idx - int(delta)))
        self.set_chart_day_offset(valid_offsets[new_idx])

    def needs_chart_history_backfill(self, ref_date: date | None = None) -> bool:
        """Return True when past 7-day chart history should be backfilled from Recorder."""
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        if self.min_chart_day_offset(today) == 0:
            return True
        if not self._chart_history_backfilled:
            complete_past_days = sum(
                1
                for d_off in range(1, CHART_HISTORY_RETENTION_DAYS + 1)
                if len(
                    self._chart_history.get(
                        (today - timedelta(days=d_off)).isoformat(), {}
                    )
                )
                >= 90
            )
            if complete_past_days < CHART_HISTORY_RETENTION_DAYS:
                return True
        return False

    def _prune_chart_history(self, today: date) -> bool:
        """Keep only today and the last CHART_HISTORY_RETENTION_DAYS (7) days."""
        cutoff = today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)
        stale = []
        for day_str in self._chart_history:
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                stale.append(day_str)
                continue
            if d < cutoff or d > today:
                stale.append(day_str)
        for k in stale:
            del self._chart_history[k]

        stale_flags = []
        for day_str in self._chart_day_flags:
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                stale_flags.append(day_str)
                continue
            if d < cutoff or d > today:
                stale_flags.append(day_str)
        for k in stale_flags:
            del self._chart_day_flags[k]

        pruned_fc = self.forecaster.prune_recent_days(today)
        return bool(stale or stale_flags or pruned_fc)

    def _export_chart_history_dict(self) -> dict[str, Any]:
        return {
            "backfill_version": (
                CHART_HISTORY_BACKFILL_VERSION if self._chart_history_backfilled else 0
            ),
            "days": self._chart_history,
            "day_flags": self._chart_day_flags,
        }

    def _load_chart_history_dict(self, data: dict[str, Any], today: date) -> None:
        days_raw = data.get("days", {}) if isinstance(data, dict) else {}
        if not isinstance(days_raw, dict):
            return
        parsed: dict[str, dict[str, dict[str, Any]]] = {}
        for day_str, slots_map in days_raw.items():
            try:
                date.fromisoformat(str(day_str))
            except ValueError:
                continue
            if isinstance(slots_map, dict):
                parsed[str(day_str)] = {
                    str(k): v for k, v in slots_map.items() if isinstance(v, dict)
                }
        self._chart_history = parsed

        parsed_flags: dict[str, dict[str, bool]] = {}
        raw_flags = data.get("day_flags", {}) if isinstance(data, dict) else {}
        if isinstance(raw_flags, dict):
            for day_str, flag_map in raw_flags.items():
                try:
                    date.fromisoformat(str(day_str))
                except ValueError:
                    continue
                if isinstance(flag_map, dict):
                    away_v = bool(flag_map.get("away", False))
                    no_cook_v = bool(flag_map.get("no_cooking", False))
                    home_v = bool(flag_map.get("home_all_day", False))
                    if away_v or no_cook_v or home_v:
                        parsed_flags[str(day_str)] = {
                            "away": away_v,
                            "no_cooking": no_cook_v,
                            "home_all_day": home_v,
                        }
        self._chart_day_flags = parsed_flags

        self._prune_chart_history(today)
        try:
            stored_ver = int(data.get("backfill_version", 0))
        except (TypeError, ValueError):
            stored_ver = 0
        self._chart_history_backfilled = stored_ver >= CHART_HISTORY_BACKFILL_VERSION
        self._chart_history_dirty = False

    def _sync_day_flags_from_stores(self, today: date) -> None:
        """Reconcile persisted per-date flags between history storage and HabitForecaster."""
        cutoff = today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)
        merged: dict[str, dict[str, bool]] = {}
        for source in (self.forecaster.get_all_day_flags(), self._chart_day_flags):
            for day_str, flag_map in source.items():
                try:
                    d = date.fromisoformat(day_str)
                except ValueError:
                    continue
                if d < cutoff or d > today:
                    continue
                prev = merged.get(
                    day_str, {"away": False, "no_cooking": False, "home_all_day": False}
                )
                away_v = prev["away"] or bool(flag_map.get("away", False))
                no_cook_v = prev["no_cooking"] or bool(flag_map.get("no_cooking", False))
                home_v = prev["home_all_day"] or bool(flag_map.get("home_all_day", False))
                if away_v or no_cook_v or home_v:
                    merged[day_str] = {
                        "away": away_v,
                        "no_cooking": no_cook_v,
                        "home_all_day": home_v,
                    }

        self._chart_day_flags = merged
        for day_str, flag_map in merged.items():
            self.forecaster.set_day_flags(
                day_str,
                away=flag_map["away"],
                no_cooking=flag_map["no_cooking"],
                home_all_day=flag_map["home_all_day"],
            )
        self.forecaster.mark_saved()
        self._chart_history_dirty = False

    def selected_past_chart_date(self, ref_date: date | None = None) -> date | None:
        """Return the local calendar date currently viewed in the chart if date < today."""
        if self.chart_day_offset >= 0:
            return None
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return today + timedelta(days=self.chart_day_offset)

    def get_day_flags(self, target_date: date | str) -> dict[str, bool]:
        """Return persisted {'away': bool, 'no_cooking': bool, 'home_all_day': bool} flags."""
        key = target_date.isoformat() if isinstance(target_date, date) else str(target_date)
        raw = self._chart_day_flags.get(key)
        if raw is not None:
            return {
                "away": bool(raw.get("away", False)),
                "no_cooking": bool(raw.get("no_cooking", False)),
                "home_all_day": bool(raw.get("home_all_day", False)),
            }
        return self.forecaster.get_day_flags(key)

    def get_selected_past_day_flag(self, flag: str) -> bool:
        """Return whether the currently selected past chart day has `flag` enabled."""
        target = self.selected_past_chart_date()
        if target is None:
            return False
        return bool(self.get_day_flags(target).get(flag, False))

    async def async_set_past_day_flag(
        self,
        target_date: date | str,
        *,
        away: bool | None = None,
        no_cooking: bool | None = None,
        home_all_day: bool | None = None,
    ) -> bool:
        """Retroactively toggle 'away' / 'no_cooking' / 'home_all_day' for a past day and refresh."""
        day_obj = (
            target_date
            if isinstance(target_date, date)
            else date.fromisoformat(str(target_date))
        )
        today = dt_util.as_local(dt_util.now()).date()
        oldest_allowed = today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)
        if day_obj >= today or day_obj < oldest_allowed:
            _LOGGER.debug(
                "Ignoring retroactive day flag for %s (allowed range: %s .. %s)",
                day_obj.isoformat(),
                oldest_allowed.isoformat(),
                (today - timedelta(days=1)).isoformat(),
            )
            return False

        day_str = day_obj.isoformat()
        cur = self.get_day_flags(day_str)
        new_away = cur["away"] if away is None else bool(away)
        new_no_cooking = cur["no_cooking"] if no_cooking is None else bool(no_cooking)
        new_home_all_day = (
            cur["home_all_day"] if home_all_day is None else bool(home_all_day)
        )

        # Enforce mutual exclusivity (at most 1 active override per day, matching Today toggles)
        if away is True:
            new_no_cooking = False
            new_home_all_day = False
        elif no_cooking is True:
            new_away = False
            new_home_all_day = False
        elif home_all_day is True:
            new_away = False
            new_no_cooking = False

        if (
            new_away == cur["away"]
            and new_no_cooking == cur["no_cooking"]
            and new_home_all_day == cur["home_all_day"]
        ):
            return False

        if new_away or new_no_cooking or new_home_all_day:
            self._chart_day_flags[day_str] = {
                "away": new_away,
                "no_cooking": new_no_cooking,
                "home_all_day": new_home_all_day,
            }
        else:
            self._chart_day_flags.pop(day_str, None)

        self.forecaster.set_day_flags(
            day_str,
            away=new_away,
            no_cooking=new_no_cooking,
            home_all_day=new_home_all_day,
        )
        self._chart_history_dirty = True
        self._schedule_deferred_save()
        self._notify_chart_day()
        await self._async_fast_reoptimize()
        return True

    async def async_set_selected_past_day_flag(
        self,
        *,
        away: bool | None = None,
        no_cooking: bool | None = None,
        home_all_day: bool | None = None,
    ) -> bool:
        """Toggle 'away' / 'no_cooking' / 'home_all_day' on the past day selected in the chart."""
        target = self.selected_past_chart_date()
        if target is None:
            return False
        return await self.async_set_past_day_flag(
            target, away=away, no_cooking=no_cooking, home_all_day=home_all_day
        )

    def _sync_today_day_flags(self) -> None:
        """Mirror today's proactive override switches into persisted daily flags."""
        today_str = dt_util.as_local(dt_util.now()).date().isoformat()
        new_away = bool(self.away_today)
        new_no_cooking = bool(self.no_cooking_tonight)
        new_home_all_day = bool(self.home_all_day)
        if new_away or new_no_cooking or new_home_all_day:
            self._chart_day_flags[today_str] = {
                "away": new_away,
                "no_cooking": new_no_cooking,
                "home_all_day": new_home_all_day,
            }
        else:
            self._chart_day_flags.pop(today_str, None)
        if self.forecaster.set_day_flags(
            today_str,
            away=new_away,
            no_cooking=new_no_cooking,
            home_all_day=new_home_all_day,
        ):
            self._chart_history_dirty = True
            self._schedule_deferred_save()

    def _schedule_startup_backfill(self) -> None:
        """Schedule non-blocking habit and/or 7-day chart history backfill once HA is ready."""
        if self._startup_backfill_scheduled:
            return
        self._startup_backfill_scheduled = True
        if self.forecaster.needs_backfill(MIN_HABIT_BOOTSTRAP_OBSERVATIONS):
            self.hass.async_create_task(
                self._async_startup_bootstrap(days=DEFAULT_BOOTSTRAP_DAYS)
            )
        elif self.needs_chart_history_backfill():
            self.hass.async_create_task(
                self.async_backfill_chart_history(days=CHART_HISTORY_RETENTION_DAYS)
            )

    async def async_initialize(self) -> None:
        """Load persisted .storage/ data, bootstrap if cold start, and register timers."""
        habits_data = await self._habit_store.async_load()
        if isinstance(habits_data, dict):
            try:
                self.forecaster.load_dict(habits_data)
            except ValueError as err:
                _LOGGER.warning("Ignoring corrupt habit store: %s", err)

        savings_data = await self._savings_store.async_load()
        if isinstance(savings_data, dict):
            try:
                self.savings.load_dict(savings_data)
            except ValueError as err:
                _LOGGER.warning("Ignoring corrupt savings store: %s", err)

        today = dt_util.as_local(dt_util.now()).date()
        history_data = await self._history_store.async_load()
        if isinstance(history_data, dict):
            self._load_chart_history_dict(history_data, today)
        self._sync_day_flags_from_stores(today)

        # 60-second in-RAM telemetry sampler
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._handle_telemetry_sample,
                timedelta(seconds=TELEMETRY_SAMPLE_INTERVAL_SECONDS),
            )
        )

        # Exact 15-minute slot boundary optimization (:00, :15, :30, :45)
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._handle_quarter_hour,
                minute=[0, 15, 30, 45],
                second=5,
            )
        )

        # Midnight local-time auto-reset for one-shot daily toggles
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._handle_midnight_reset,
                hour=0,
                minute=0,
                second=2,
            )
        )

        # Re-optimize immediately when tomorrow's dynamic prices publish
        price_entities = [
            e
            for e in (
                self._cfg.get(CONF_PRICE_BUY_ENTITY),
                self._cfg.get(CONF_PRICE_SELL_ENTITY),
            )
            if e
        ]
        if price_entities:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass,
                    price_entities,
                    self._handle_price_state_change,
                )
            )

        # Flush RAM stores cleanly on HA shutdown (protects Raspberry Pi SD card)
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._handle_ha_stop)
        )

        # Re-run optimization & startup backfill once HA finishes booting all integrations
        if not self.hass.is_running:
            self._unsubs.append(
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._handle_ha_started
                )
            )

        # Take an initial telemetry sample & run initial optimization
        await self._handle_telemetry_sample(dt_util.now())
        await self.async_config_entry_first_refresh()

        # When HA is already running (UI install / reload), entity units & prices are loaded now
        if self.hass.is_running:
            self._schedule_startup_backfill()

    async def async_shutdown(self) -> None:
        """Unsubscribe listeners and flush dirty stores cleanly."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self._async_flush_stores_now()

    async def _handle_ha_stop(self, _event: Event) -> None:
        await self._async_flush_stores_now()

    async def _handle_ha_started(self, _event: Event) -> None:
        await self.async_request_refresh()
        self._schedule_startup_backfill()

    def _dump_habits_on_save(self) -> dict[str, Any]:
        self._habit_save_pending = False
        self.forecaster.mark_saved()
        return self.forecaster.to_dict()

    def _dump_savings_on_save(self) -> dict[str, Any]:
        self._savings_save_pending = False
        self.savings.mark_saved()
        return self.savings.to_dict()

    def _dump_history_on_save(self) -> dict[str, Any]:
        self._history_save_pending = False
        self._chart_history_dirty = False
        return self._export_chart_history_dict()

    def _schedule_deferred_save(self) -> None:
        """Schedule a single 3-hour deferred .storage/ write per dirty store (SD-card friendly).

        Does NOT call async_delay_save again while a timer is already pending, so 15-min
        updates do not indefinitely reset the 3-hour debounce timer, and keeps is_dirty=True
        until the write actually executes so shutdown/reload flushes never drop data.
        """
        if self.forecaster.is_dirty and not self._habit_save_pending:
            self._habit_save_pending = True
            self._habit_store.async_delay_save(
                self._dump_habits_on_save, STORAGE_SAVE_DELAY_SECONDS
            )
        if self.savings.is_dirty and not self._savings_save_pending:
            self._savings_save_pending = True
            self._savings_store.async_delay_save(
                self._dump_savings_on_save, STORAGE_SAVE_DELAY_SECONDS
            )
        if self._chart_history_dirty and not self._history_save_pending:
            self._history_save_pending = True
            self._history_store.async_delay_save(
                self._dump_history_on_save, STORAGE_SAVE_DELAY_SECONDS
            )

    async def _async_flush_stores_now(self, force: bool = False) -> None:
        if force or self.forecaster.is_dirty:
            self._habit_save_pending = False
            await self._habit_store.async_save(self.forecaster.to_dict())
            self.forecaster.mark_saved()
        if force or self.savings.is_dirty:
            self._savings_save_pending = False
            await self._savings_store.async_save(self.savings.to_dict())
            self.savings.mark_saved()
        if force or self._chart_history_dirty:
            self._history_save_pending = False
            await self._history_store.async_save(self._export_chart_history_dict())
            self._chart_history_dirty = False

    # ------------------------------------------------------------------
    # Telemetry reading & Gross Load Reconstruction
    # ------------------------------------------------------------------
    def _read_watts(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return _to_watts(state.state, state.attributes.get("unit_of_measurement"))

    def _sum_watts(self, entity_ids: list[str]) -> float | None:
        if not entity_ids:
            return None
        total = 0.0
        found = False
        for ent_id in entity_ids:
            val = self._read_watts(ent_id)
            if val is not None:
                total += val
                found = True
        return total if found else None

    def read_battery_temperature_c(self) -> float | None:
        """Read optional battery temperature sensor in °C (converts °F if needed)."""
        ent_id = self._cfg.get(CONF_BATTERY_TEMPERATURE_ENTITY)
        if not ent_id:
            return None
        st = self.hass.states.get(ent_id)
        if st is None or st.state in ("unknown", "unavailable"):
            return None
        try:
            val = float(st.state)
        except (TypeError, ValueError):
            return None
        unit = str(st.attributes.get("unit_of_measurement", "")).strip().upper()
        if "F" in unit:
            val = (val - 32.0) * 5.0 / 9.0
        return val

    def _read_current_soc_pct(self) -> float:
        soc_entities: list[str] = list(self._cfg.get(CONF_BATTERY_SOC_ENTITIES, []))
        vals: list[float] = []
        for ent_id in soc_entities:
            st = self.hass.states.get(ent_id)
            if st is None or st.state in ("unknown", "unavailable"):
                continue
            try:
                vals.append(max(0.0, min(100.0, float(st.state))))
            except (TypeError, ValueError):
                continue
        if vals:
            return sum(vals) / len(vals)
        return 50.0

    def _sample_load_breakdown(self) -> LoadBreakdown | None:
        # P1 net grid power (single signed entity OR import - export pair)
        p1_net = self._read_watts(self._cfg.get(CONF_P1_NET_POWER_ENTITY))
        if p1_net is None:
            p1_imp = self._read_watts(self._cfg.get(CONF_P1_IMPORT_POWER_ENTITY))
            p1_exp = self._read_watts(self._cfg.get(CONF_P1_EXPORT_POWER_ENTITY))
            if p1_imp is None and p1_exp is None:
                return None
            p1_net = (p1_imp or 0.0) - (p1_exp or 0.0)

        pv_w = self._read_watts(self._cfg.get(CONF_PV_POWER_ENTITY)) or 0.0

        # Battery AC power (signed list OR separate charge/discharge lists)
        batt_signed = self._sum_watts(list(self._cfg.get(CONF_BATTERY_POWER_ENTITIES, [])))
        batt_ch = (
            self._sum_watts(list(self._cfg.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []))) or 0.0
        )
        batt_dis = (
            self._sum_watts(list(self._cfg.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, [])))
            or 0.0
        )

        return reconstruct_gross_load(
            p1_net_w=p1_net,
            pv_w=pv_w,
            battery_signed_w=batt_signed,
            battery_charge_w=batt_ch,
            battery_discharge_w=batt_dis,
            invert_battery_sign=bool(self._cfg.get(CONF_INVERT_BATTERY_POWER_SIGN, False)),
            pv_coupling_mode=str(self._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC)),
        )

    async def _handle_telemetry_sample(self, now: datetime) -> None:
        """60s in-RAM sampler; throttles HA sensor publishing to protect SD card."""
        breakdown = self._sample_load_breakdown()
        if breakdown is None:
            return

        self._latest_breakdown = breakdown
        now_local = dt_util.as_local(now)
        if self._bucket_start is None:
            self._bucket_start = now_local.replace(
                minute=(now_local.minute // 15) * 15, second=0, microsecond=0
            )
        self._bucket_samples.append(breakdown)
        if len(self._bucket_samples) > 60:
            del self._bucket_samples[:-60]

        # Only push HA state update if load changed >= 25 W AND >= 5 min elapsed (or first sample)
        should_publish = self._last_published_load_w is None or (
            abs(breakdown.reconstructed_load_w - self._last_published_load_w)
            >= RECONSTRUCTED_LOAD_PUBLISH_MIN_DELTA_W
            and (
                self._last_published_load_at is None
                or (now - self._last_published_load_at).total_seconds()
                >= RECONSTRUCTED_LOAD_PUBLISH_INTERVAL_SECONDS
            )
        )
        if should_publish:
            self._last_published_load_w = breakdown.reconstructed_load_w
            self._last_published_load_at = now
            for cb in list(self._load_listeners):
                cb()

        # Reactive solar-surplus capture: if currently IDLE and P1 flips into >= 300 W export
        # while battery has headroom, trigger a debounced LP re-solve to capture free sunshine.
        if (
            self.data is not None
            and self.data.current_action == ACTION_IDLE
            and breakdown.p1_net_w <= -300.0
            and breakdown.battery_discharge_w < 50.0
            and self._read_current_soc_pct() < (self.battery.max_soc_pct - 2.0)
            and (
                self._last_solar_trigger_at is None
                or (now - self._last_solar_trigger_at).total_seconds() >= 300
            )
        ):
            self._last_solar_trigger_at = now
            self.hass.async_create_task(self.async_request_refresh())

    async def _handle_quarter_hour(self, now: datetime) -> None:
        """Finalize completed 15-min bucket (habits + realized savings) and re-optimize."""
        if self._bucket_samples and self._bucket_start is not None:
            n = len(self._bucket_samples)
            avg_load = sum(s.reconstructed_load_w for s in self._bucket_samples) / n
            avg_p1 = sum(s.p1_net_w for s in self._bucket_samples) / n
            avg_pv = sum(s.pv_w for s in self._bucket_samples) / n
            avg_ch = sum(s.battery_charge_w for s in self._bucket_samples) / n
            avg_dis = sum(s.battery_discharge_w for s in self._bucket_samples) / n

            bucket_local = dt_util.as_local(self._bucket_start)

            # Update 7-day habit model (automatically paused if No Cooking / Away active)
            self.forecaster.observe(
                slot_start=bucket_local,
                gross_load_w=avg_load,
                active_modifiers=self.active_modifiers(),
            )

            # Record realized & shadow-simulated euro savings for completed 15-min slot
            pv_ac_for_savings = (
                avg_pv
                if str(self._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC)) == PV_COUPLING_AC
                else 0.0
            )
            self.savings.record_interval(
                slot_start=bucket_local,
                duration_hours=0.25,
                p1_net_w=avg_p1,
                reconstructed_load_w=avg_load,
                pv_ac_w=pv_ac_for_savings,
                battery_charge_w=avg_ch,
                battery_discharge_w=avg_dis,
                buy_price=self._last_slot_buy_price,
                sell_price=self._last_slot_sell_price,
                degradation_cost_eur_kwh=self.battery.degradation_cost_eur_kwh,
                shadow_mode=self.controller.config.shadow_mode,
                shadow_planned_savings_eur=self._last_slot_planned_savings,
            )

            # Record completed slot in persisted 7-day chart history (left of Now line)
            pv_mode = str(self._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC))
            avg_bd = LoadBreakdown(
                p1_net_w=avg_p1,
                pv_w=avg_pv,
                battery_charge_w=avg_ch,
                battery_discharge_w=avg_dis,
                battery_net_w=avg_ch - avg_dis,
                reconstructed_load_w=avg_load,
                pv_included_in_balance=(pv_mode == PV_COUPLING_AC),
            )
            bucket_day = bucket_local.date().isoformat()
            bucket_key = bucket_local.isoformat()
            is_new_day = bucket_day not in self._chart_history
            day_map = self._chart_history.setdefault(bucket_day, {})
            live_slot = build_chart_history_slot(
                slot_start_iso=bucket_key,
                breakdown=avg_bd,
                soc_pct=self._read_current_soc_pct(),
                buy_price=self._last_slot_buy_price,
                sell_price=self._last_slot_sell_price,
            )
            live_slot["source"] = "live"
            day_map[bucket_key] = live_slot
            self._prune_chart_history(bucket_local.date())
            self._chart_history_dirty = True
            self._schedule_deferred_save()
            if is_new_day:
                self._notify_chart_day()

        self._bucket_samples.clear()
        self._bucket_start = dt_util.as_local(now).replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        await self.async_request_refresh()

    async def _handle_midnight_reset(self, now: datetime) -> None:
        """Auto-reset expired one-shot daily event toggles and prune >7-day chart history."""
        today = dt_util.as_local(now).date()
        home_all_day_expired = self.home_all_day and (
            self.home_all_day_until is None or today > self.home_all_day_until
        )
        changed = self.no_cooking_tonight or self.away_today or home_all_day_expired
        self.no_cooking_tonight = False
        self.away_today = False
        if home_all_day_expired:
            self.home_all_day = False
            self.home_all_day_until = None
        if self._prune_chart_history(today):
            self._chart_history_dirty = True
            self._schedule_deferred_save()
        self._notify_chart_day()
        self._notify_savings_browser()
        if changed:
            _LOGGER.info("Auto-reset daily event toggles at midnight")
            await self.async_request_refresh()

    def _seed_today_past_price_history(
        self,
        raw_buy_attrs: dict[str, Any],
        raw_sell_attrs: dict[str, Any] | None,
        tariff_cfg: TariffConfig,
        now: datetime,
    ) -> None:
        """Populate today's 00:00 -> Now slots with actual past prices (in local tz)."""
        all_slots = build_price_slots(
            buy_attributes=raw_buy_attrs,
            sell_attributes=raw_sell_attrs,
            tariff=tariff_cfg,
            now=None,  # Include past slots from earlier today
        )
        now_local = dt_util.as_local(now)
        today = now_local.date()
        today_str = today.isoformat()
        self._prune_chart_history(today)

        # Normalize today's existing keys to local tz
        day_map: dict[str, dict[str, Any]] = {}
        for k, v in self._chart_history.get(today_str, {}).items():
            try:
                dt_local = dt_util.as_local(datetime.fromisoformat(k))
            except ValueError:
                continue
            if dt_local.date() == today:
                lk = dt_local.isoformat()
                v["start"] = lk
                day_map[lk] = v
        self._chart_history[today_str] = day_map

        curr_soc = round(self._read_current_soc_pct(), 1)
        for s in all_slots:
            s_start = dt_util.as_local(s.start)
            s_end = dt_util.as_local(s.end)
            if s_start.date() != today or s_end > now_local:
                continue
            key = s_start.isoformat()
            if key not in day_map:
                day_map[key] = {
                    "start": key,
                    "action": "idle",
                    "solar_charge_w": 0,
                    "grid_charge_w": 0,
                    "self_consumption_w": 0,
                    "export_w": 0,
                    "grid_import_w": 0,
                    "target_w": 0,
                    "soc_start_pct": curr_soc,
                    "soc_pct": curr_soc,
                    "buy_price": round(s.buy_price, 5),
                    "sell_price": round(s.sell_price, 5),
                    "placeholder": True,
                }
            else:
                # Keep actual recorded battery telemetry, refresh exact prices
                day_map[key]["buy_price"] = round(s.buy_price, 5)
                day_map[key]["sell_price"] = round(s.sell_price, 5)

    def get_combined_chart_schedule(self) -> list[dict[str, Any]]:
        """Return chart slots for the active day (Today/Tomorrow OR selected past day -1..-7)."""
        today = dt_util.as_local(dt_util.now()).date()
        if self.chart_day_offset < 0:
            target_day = (today + timedelta(days=self.chart_day_offset)).isoformat()
            day_map = self._chart_history.get(target_day, {})
            by_ts_past: dict[float, dict[str, Any]] = {}
            for item in day_map.values():
                try:
                    ts = datetime.fromisoformat(item["start"]).timestamp()
                except (KeyError, ValueError):
                    continue
                by_ts_past[ts] = item
            return [by_ts_past[ts] for ts in sorted(by_ts_past.keys())]

        future = self.data.to_schedule_attributes() if self.data is not None else []
        by_ts: dict[float, dict[str, Any]] = {}

        first_future_ts: float | None = None
        for item in future:
            try:
                ts = datetime.fromisoformat(item["start"]).timestamp()
            except (KeyError, ValueError):
                continue
            if first_future_ts is None or ts < first_future_ts:
                first_future_ts = ts
            by_ts[ts] = item

        today_map = self._chart_history.get(today.isoformat(), {})
        for item in today_map.values():
            try:
                ts = datetime.fromisoformat(item["start"]).timestamp()
            except (KeyError, ValueError):
                continue
            if first_future_ts is not None and ts >= first_future_ts:
                continue
            by_ts[ts] = item

        return [by_ts[ts] for ts in sorted(by_ts.keys())]

    def build_status_note(self) -> str:
        """Generate a plain-English summary of the current battery, solar, and grid state."""
        res = self.data
        if res is None or res.current_slot is None:
            return "⏳ Waiting for Nord Pool prices and live meter telemetry to compute today's plan."

        s = res.current_slot
        soc = round(self._read_current_soc_pct(), 1)
        load_w = round(s.load_forecast_w)
        solar_w = round(s.solar_forecast_w)
        imp_w = round(s.grid_import_w)
        exp_w = round(s.grid_export_w)
        ch_w = round(s.charge_w)
        dis_w = round(s.discharge_w)
        home_dis_w = round(s.battery_to_home_w)
        grid_dis_w = round(s.battery_to_grid_w)
        buy_p = f"€{s.buy_price:.4f}/kWh"
        sell_p = f"€{s.sell_price:.4f}/kWh"

        pv_surplus_w = max(0, solar_w - load_w)
        solar_ch_w = min(ch_w, pv_surplus_w) if ch_w > 0 else 0
        grid_ch_w = max(0, ch_w - solar_ch_w) if ch_w > 0 else 0

        if s.action == "charge":
            if solar_ch_w > 0 and grid_ch_w == 0:
                msg = (
                    f"☀️ **Charging from free solar surplus** — storing **{solar_ch_w} W** into "
                    f"the battery (SoC **{soc}%**). Solar (**{solar_w} W**) is covering your "
                    f"**{load_w} W** home load (**0 W** from grid)."
                )
            elif solar_ch_w > 0 and grid_ch_w > 0:
                msg = (
                    f"🟢 **Charging from solar + cheap grid** — **{solar_ch_w} W** solar + "
                    f"**{grid_ch_w} W** grid = **{ch_w} W** into battery at {buy_p} (SoC **{soc}%**). "
                    f"Total grid import: **{imp_w} W**."
                )
            else:
                msg = (
                    f"🟢 **Charging from cheap grid power** — **{ch_w} W** into battery at {buy_p} "
                    f"(SoC **{soc}%**). Total grid import is **{imp_w} W** (battery + **{load_w} W** home load)."
                )
        elif s.action == "discharge_export":
            msg = (
                f"🟠 **Exporting to grid for profit** — battery discharging **{dis_w} W** "
                f"(**{home_dis_w} W** covering home + **{grid_dis_w} W** selling to grid at {sell_p}, "
                f"SoC **{soc}%**)."
            )
        elif s.action == "self_consumption":
            if imp_w <= 10:
                msg = (
                    f"🔵 **Self-Consumption active** — battery discharging **{home_dis_w} W** to "
                    f"cover your **{load_w} W** household demand (**0 W** from grid, avoiding {buy_p}, "
                    f"SoC **{soc}%**)."
                )
            else:
                msg = (
                    f"🔵 **Self-Consumption active** — battery discharging **{home_dis_w} W** "
                    f"toward your **{load_w} W** home demand, drawing **{imp_w} W** from the grid "
                    f"at {buy_p} (SoC **{soc}%**)."
                )
        else:
            # IDLE: distinguish solar-covered home vs holding SoC for peak vs at min reserve
            if solar_w >= load_w and solar_w > 20:
                msg = (
                    f"☀️ **Solar covering household demand** — **{solar_w} W** solar covers your "
                    f"**{load_w} W** home load (**0 W** from grid). Battery is **idle** holding "
                    f"**{soc}%** SoC (exporting the **{exp_w} W** surplus at {sell_p} beats cycling right now)."
                )
            elif soc <= self.battery.min_soc_pct + 1.5:
                msg = (
                    f"🪫 **Battery at minimum reserve ({soc}% SoC)** — home is drawing **{imp_w} W** "
                    f"from the grid at {buy_p}, waiting for the next cheap charging window or sunshine."
                )
            else:
                solar_note = f" (with **{solar_w} W** solar helping)" if solar_w > 20 else ""
                msg = (
                    f"⚪ **Battery idle (holding {soc}% SoC)** — home is drawing **{imp_w} W** "
                    f"from the grid at {buy_p}{solar_note}, preserving battery energy for higher peak prices later."
                )

        # Append active mode/override badges
        badges: list[str] = []
        if self.vacation_mode:
            badges.append("✈️ Vacation Mode (profit arbitrage, skipping low-W trickle)")
        elif self.no_cooking_tonight:
            badges.append("🥡 No Cooking Tonight (evening load reduced)")
        elif self.away_today:
            badges.append("🏠 Away Today (reduced load forecast)")
        elif self.home_all_day:
            scale = float(
                self._cfg.get(
                    CONF_HOME_ALL_DAY_SCALE_FACTOR, DEFAULT_HOME_ALL_DAY_SCALE_FACTOR
                )
            )
            until_note = ""
            if (
                self.home_all_day_until is not None
                and self.home_all_day_until > dt_util.as_local(dt_util.now()).date()
            ):
                until_note = " — active today & tomorrow"
            badges.append(
                f"⚡ Home All Day ({scale:.2g}× daytime load forecast{until_note})"
            )

        temp_c = self.read_battery_temperature_c()
        cold_cfg = self._build_cold_derating_config()
        if temp_c is not None and temp_c < cold_cfg.start_temp_c:
            derated = apply_temperature_derating(self.battery, temp_c, cold_cfg)
            badges.append(
                f"❄️ Cold-weather derating active ({temp_c:.1f}°C): "
                f"max charge throttled to {round(derated.max_charge_power_w)} W "
                f"(from {round(self.battery.max_charge_power_w)} W), "
                f"max discharge {round(derated.max_discharge_power_w)} W, "
                f"effective capacity {derated.capacity_kwh:.2f} kWh "
                f"(from {self.battery.capacity_kwh:.1f} kWh)"
            )

        if badges:
            msg += "\n\n*" + " · ".join(badges) + "*"
        return msg

    @callback
    def _handle_price_state_change(self, _event: Event) -> None:
        """Re-optimize when dynamic price sensor updates (coalesced within 30s of quarter-hour)."""
        now = dt_util.now()
        if (
            self._last_full_refresh_at is not None
            and (now - self._last_full_refresh_at).total_seconds() < 30.0
        ):
            return
        self.hass.async_create_task(self.async_request_refresh())

    # ------------------------------------------------------------------
    # Weather fallback helper + Core LP Optimization Update
    # ------------------------------------------------------------------
    async def _async_get_weather_forecasts(self) -> list[dict[str, Any]] | None:
        weather_ent = self._cfg.get(CONF_WEATHER_FALLBACK_ENTITY)
        if not weather_ent:
            return None
        try:
            resp = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_ent, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            if isinstance(resp, dict) and weather_ent in resp:
                return resp[weather_ent].get("forecast")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Weather fallback forecast unavailable: %s", err)
        return None

    async def _async_fetch_official_nordpool_attributes(
        self, entity_id: str, now: datetime
    ) -> dict[str, Any] | None:
        """Fetch today & tomorrow 15-min prices from official HA Core Nord Pool actions."""
        has_indices = self.hass.services.has_service("nordpool", "get_price_indices_for_date")
        has_prices = self.hass.services.has_service("nordpool", "get_prices_for_date")
        if not has_indices and not has_prices:
            return None
        from homeassistant.helpers import entity_registry as er

        reg_entry = er.async_get(self.hass).async_get(entity_id)
        if reg_entry is None or reg_entry.platform != "nordpool" or not reg_entry.config_entry_id:
            return None

        async def _call_date(date_str: str) -> dict[str, Any] | None:
            # Prefer 15-minute quarter-hour resolution via get_price_indices_for_date
            if has_indices:
                try:
                    resp = await self.hass.services.async_call(
                        "nordpool",
                        "get_price_indices_for_date",
                        {
                            "config_entry": reg_entry.config_entry_id,
                            "date": date_str,
                            "resolution": 15,
                        },
                        blocking=True,
                        return_response=True,
                    )
                    if isinstance(resp, dict) and any(resp.values()):
                        return resp
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "Nord Pool 15-min indices unavailable for %s (%s); trying get_prices_for_date",
                        date_str,
                        err,
                    )
            if has_prices:
                try:
                    return await self.hass.services.async_call(
                        "nordpool",
                        "get_prices_for_date",
                        {"config_entry": reg_entry.config_entry_id, "date": date_str},
                        blocking=True,
                        return_response=True,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Nord Pool prices unavailable for %s: %s", date_str, err)
            return None

        today_str = now.date().isoformat()
        tomorrow_str = (now.date() + timedelta(days=1)).isoformat()
        today_resp = await _call_date(today_str)
        tomorrow_resp = await _call_date(tomorrow_str)

        attrs = convert_nordpool_service_response(today_resp, tomorrow_resp)
        return attrs if attrs.get("prices") else None

    async def _async_update_data(self) -> OptimizationResult | None:
        """Fetch prices, solar forecast, habit load forecast, solve LP, and dispatch."""
        now = dt_util.now()
        self._last_full_refresh_at = now

        buy_ent = self._cfg.get(CONF_PRICE_BUY_ENTITY)
        buy_state = self.hass.states.get(buy_ent) if buy_ent else None
        if buy_state is None:
            _LOGGER.debug("Price buy entity %s unavailable", buy_ent)
            return self.data

        sell_ent = self._cfg.get(CONF_PRICE_SELL_ENTITY)
        sell_state = self.hass.states.get(sell_ent) if sell_ent else None

        tariff_cfg = self._build_tariff_config()
        used_buy_attrs = dict(buy_state.attributes)
        used_sell_attrs = dict(sell_state.attributes) if sell_state else None
        used_tariff = tariff_cfg

        price_slots = build_price_slots(
            buy_attributes=used_buy_attrs,
            sell_attributes=used_sell_attrs,
            tariff=used_tariff,
            now=now,
        )

        # Fallback for official HA Core Nord Pool integration (uses get_price_indices_for_date / get_prices_for_date)
        # Official Nord Pool always returns raw wholesale spot prices (ex EB, ex Energy Provider fees, ex VAT),
        # so automatically apply `spot_formula` to include taxes, Energy Provider fees, and VAT.
        if not price_slots and buy_ent:
            np_attrs = await self._async_fetch_official_nordpool_attributes(buy_ent, now)
            if np_attrs:
                from .const import PRICING_MODE_SPOT_FORMULA

                used_buy_attrs = np_attrs
                used_sell_attrs = None
                used_tariff = replace(tariff_cfg, pricing_mode=PRICING_MODE_SPOT_FORMULA)
                price_slots = build_price_slots(
                    buy_attributes=used_buy_attrs,
                    sell_attributes=used_sell_attrs,
                    tariff=used_tariff,
                    now=now,
                )

        if not price_slots:
            _LOGGER.warning("No future price slots parsed from %s", buy_ent)
            return self.data

        self._seed_today_past_price_history(used_buy_attrs, used_sell_attrs, used_tariff, now)

        intervals = [(s.start, s.end) for s in price_slots]

        # Solar PV forecast (primary Forecast.Solar / Solcast -> weather.* fallback)
        solar_ent = self._cfg.get(CONF_SOLAR_FORECAST_ENTITY)
        solar_state = self.hass.states.get(solar_ent) if solar_ent else None
        solar_attrs = (
            dict(solar_state.attributes)
            if (solar_state is not None and solar_state.state not in ("unknown", "unavailable"))
            else None
        )
        primary_solar = align_solar_forecast(intervals, solar_attrs)
        weather_forecasts = None
        if primary_solar is None and self._cfg.get(CONF_WEATHER_FALLBACK_ENTITY):
            weather_forecasts = await self._async_get_weather_forecasts()

        solar_forecast_w = (
            primary_solar
            if primary_solar is not None
            else build_solar_forecast(
                slot_intervals=intervals,
                solar_attributes=None,
                weather_forecasts=weather_forecasts,
                latitude=self.hass.config.latitude,
                longitude=self.hass.config.longitude,
                pv_peak_kwp=float(self._cfg.get(CONF_PV_PEAK_KWP, 0.0)),
                pv_tilt_deg=float(self._cfg.get(CONF_PV_TILT_DEG, DEFAULT_PV_TILT_DEG)),
                pv_azimuth_deg=float(self._cfg.get(CONF_PV_AZIMUTH_DEG, DEFAULT_PV_AZIMUTH_DEG)),
            )
        )
        if self._latest_breakdown is not None:
            # If P1 is actively exporting while battery isn't discharging, treat as live PV surplus
            unforecasted_exp = (
                max(0.0, -self._latest_breakdown.p1_net_w)
                if self._latest_breakdown.battery_discharge_w < 50.0
                else 0.0
            )
            solar_forecast_w = apply_live_solar_nowcast(
                solar_forecast_w=solar_forecast_w,
                slot_intervals=intervals,
                now=now,
                current_pv_w=self._latest_breakdown.pv_w,
                unforecasted_p1_export_w=unforecasted_exp,
            )

        # Cache fetched prices & solar in RAM so UI toggles re-solve in < 10 ms without HTTP lag
        self._cached_price_slots = price_slots
        self._cached_solar_forecast_w = solar_forecast_w

        return await self._async_solve_and_dispatch(price_slots, solar_forecast_w, now)

    async def _async_solve_and_dispatch(
        self,
        price_slots: list[Any],
        solar_forecast_w: list[float],
        now: datetime,
    ) -> OptimizationResult:
        """Run the fast pure-Python LP solver (~5 ms) and dispatch controller."""
        intervals = [(s.start, s.end) for s in price_slots]
        current_load_w = (
            self._latest_breakdown.reconstructed_load_w if self._latest_breakdown else None
        )
        load_forecast_w = self.forecaster.forecast_horizon(
            slot_intervals=intervals,
            now=now,
            current_load_w=current_load_w,
            active_modifiers=self.active_modifiers(),
        )

        # In Vacation Mode, focus on profit arbitrage & skip low-wattage trickle self-consumption
        opt_battery = self.battery
        if self.vacation_mode:
            opt_battery = replace(
                self.battery,
                allow_grid_export=True,
                min_useful_discharge_w=float(
                    self._cfg.get(
                        CONF_VACATION_MIN_DISCHARGE_W, DEFAULT_VACATION_MIN_DISCHARGE_W
                    )
                ),
            )

        # Keep un-derated base_battery for live hardware commands; apply cold-weather BMS
        # derating ONLY to the LP planner so timing/capacity estimates stay realistic while
        # the battery's own BMS controls safe live wattage in real time as cells warm up.
        base_battery = opt_battery
        opt_battery = apply_temperature_derating(
            base_battery, self.read_battery_temperature_c(), self._build_cold_derating_config()
        )

        opt_input = OptimizationInput(
            battery=opt_battery,
            initial_soc_pct=self._read_current_soc_pct(),
            slots=price_slots,
            load_forecast_w=load_forecast_w,
            solar_forecast_w=solar_forecast_w,
        )
        result = optimize_schedule(opt_input)

        # Remember current slot prices & planned savings for end-of-slot accounting
        if result.current_slot is not None:
            curr = result.current_slot
            self._last_slot_buy_price = curr.buy_price
            self._last_slot_sell_price = curr.sell_price
            self._last_slot_planned_savings = curr.baseline_cost_eur - curr.slot_cost_eur

            # During full-speed cold charge/discharge slots, send the un-derated configured
            # ceiling so the battery's own BMS can ramp smoothly as self-heating warms cells
            # without waiting 15 minutes for the next SolixFlow cycle.
            dispatch_slot = curr
            if (
                curr.action == "charge"
                and opt_battery.max_charge_power_w < base_battery.max_charge_power_w
                and opt_battery.max_charge_power_w > 0
                and curr.charge_w >= 0.95 * opt_battery.max_charge_power_w
            ):
                dispatch_slot = replace(curr, charge_w=base_battery.max_charge_power_w)
            elif (
                curr.action == "discharge_export"
                and opt_battery.max_discharge_power_w < base_battery.max_discharge_power_w
                and opt_battery.max_discharge_power_w > 0
                and curr.discharge_w >= 0.95 * opt_battery.max_discharge_power_w
            ):
                dispatch_slot = replace(curr, discharge_w=base_battery.max_discharge_power_w)

            # Dispatch 4-mode supervisory command (no-op in Shadow Mode)
            async def _call_svc(domain: str, service: str, data: dict[str, Any]) -> None:
                await self.hass.services.async_call(domain, service, data, blocking=False)

            def _read_st(ent_id: str) -> str | None:
                st = self.hass.states.get(ent_id)
                return st.state if st else None

            await self.controller.apply_slot(
                slot=dispatch_slot,
                battery=base_battery,
                now=now,
                call_service=_call_svc,
                read_state=_read_st,
            )

        return result

    async def _async_fast_reoptimize(self) -> None:
        """Instant (< 15 ms) re-solve using cached Nord Pool & solar data for UI toggles."""
        now = dt_util.now()
        if self._cached_price_slots and len(self._cached_solar_forecast_w) == len(
            self._cached_price_slots
        ):
            live_pairs = [
                (slot, solar_w)
                for slot, solar_w in zip(
                    self._cached_price_slots, self._cached_solar_forecast_w, strict=False
                )
                if slot.end > now
            ]
            if live_pairs:
                slots_live = [p[0] for p in live_pairs]
                solar_live = [p[1] for p in live_pairs]
                result = await self._async_solve_and_dispatch(slots_live, solar_live, now)
                self.async_set_updated_data(result)
                return
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Cold-Start Battery-Aware Recorder Bootstrap
    # ------------------------------------------------------------------
    async def _async_startup_bootstrap(self, days: int = DEFAULT_BOOTSTRAP_DAYS) -> None:
        """Run non-blocking startup backfill and refresh forecasts immediately once seeded."""
        inserted = await self.async_bootstrap_habits(days=days)
        if inserted > 0 and self.data is not None:
            await self._async_fast_reoptimize()

    def _build_backfill_sensor_config(self) -> BackfillSensorConfig:
        p1_net_ent = self._cfg.get(CONF_P1_NET_POWER_ENTITY)
        p1_imp_ent = self._cfg.get(CONF_P1_IMPORT_POWER_ENTITY)
        p1_exp_ent = self._cfg.get(CONF_P1_EXPORT_POWER_ENTITY)
        pv_ent = self._cfg.get(CONF_PV_POWER_ENTITY)
        batt_signed_ents = tuple(self._cfg.get(CONF_BATTERY_POWER_ENTITIES, []))
        batt_ch_ents = tuple(self._cfg.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []))
        batt_dis_ents = tuple(self._cfg.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, []))

        all_ids = {
            e
            for e in (
                p1_net_ent,
                p1_imp_ent,
                p1_exp_ent,
                pv_ent,
                *batt_signed_ents,
                *batt_ch_ents,
                *batt_dis_ents,
            )
            if e
        }
        entity_units: dict[str, str | None] = {}
        for ent_id in all_ids:
            st_obj = self.hass.states.get(ent_id)
            entity_units[ent_id] = (
                st_obj.attributes.get("unit_of_measurement") if st_obj is not None else None
            )

        return BackfillSensorConfig(
            p1_net_entity=p1_net_ent,
            p1_import_entity=p1_imp_ent,
            p1_export_entity=p1_exp_ent,
            pv_entity=pv_ent,
            battery_power_entities=batt_signed_ents,
            battery_charge_entities=batt_ch_ents,
            battery_discharge_entities=batt_dis_ents,
            invert_battery_sign=bool(self._cfg.get(CONF_INVERT_BATTERY_POWER_SIGN, False)),
            pv_coupling_mode=str(self._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC)),
            entity_units=entity_units,
        )

    async def async_bootstrap_habits(self, days: int = DEFAULT_BOOTSTRAP_DAYS) -> int:
        """Bootstrap 7-day habit curves from HA Recorder statistics/history (battery & PV aware).

        Queries Long-Term Statistics first (fast, low SD-card overhead). If any configured
        sensor has no Long-Term Statistics (e.g. missing `state_class: measurement`), falls
        back to bounded Recorder state history (`get_significant_states`) for those sensors
        only. Seeding is idempotent and never overwrites newer live SolixFlow observations.
        """
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period
        except ImportError:
            _LOGGER.debug("Recorder statistics unavailable; skipping bootstrap")
            return 0

        sensor_cfg = self._build_backfill_sensor_config()
        stat_ids = sensor_cfg.entity_ids
        if not stat_ids:
            return 0

        try:
            recorder = get_instance(self.hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Recorder instance unavailable; skipping bootstrap: %s", err)
            return 0

        end_time = dt_util.now()
        lookback_days = max(1, min(90, int(days)))
        start_time = end_time - timedelta(days=lookback_days)

        stats: dict[str, list[dict[str, Any]]] = {}
        try:
            stats = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                start_time,
                end_time,
                stat_ids,
                "hour",
                None,
                {"mean"},
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Recorder statistics bootstrap query failed: %s", err)

        # Fall back to bounded state history for sensors with missing or partial LTS coverage
        hist_days = min(lookback_days, DEFAULT_HISTORY_FALLBACK_DAYS)
        hist_start = end_time - timedelta(days=hist_days)
        missing_ids = entities_needing_state_history_fallback(
            stat_ids, stats, hist_start
        )
        state_history: dict[str, list[Any]] = {}
        if missing_ids:
            try:
                from homeassistant.components.recorder.history import get_significant_states

                state_history = await recorder.async_add_executor_job(
                    partial(
                        get_significant_states,
                        self.hass,
                        hist_start,
                        end_time,
                        missing_ids,
                        include_start_time_state=True,
                        significant_changes_only=True,
                        minimal_response=True,
                        no_attributes=True,
                    )
                )
            except ImportError:
                _LOGGER.debug("Recorder state history unavailable; skipping fallback")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Recorder state history fallback query failed: %s", err)

        inserted = backfill_forecaster_from_recorder_data(
            forecaster=self.forecaster,
            sensor_config=sensor_cfg,
            start_time=start_time,
            end_time=end_time,
            statistics=stats,
            state_history=state_history,
            local_tz=end_time.tzinfo,
        )

        if inserted > 0:
            self._schedule_deferred_save()
            _LOGGER.info("Bootstrapped %d 15-min habit slots from Recorder", inserted)
        else:
            _LOGGER.debug(
                "Recorder habit backfill found no new slots to seed (existing=%d)",
                self.forecaster.total_observations,
            )

        await self.async_backfill_chart_history(days=CHART_HISTORY_RETENTION_DAYS)
        return inserted

    def _build_chart_backfill_config(self) -> ChartHistoryBackfillConfig:
        sensors = self._build_backfill_sensor_config()
        soc_ents = tuple(self._cfg.get(CONF_BATTERY_SOC_ENTITIES, []))
        price_buy_ent = self._cfg.get(CONF_PRICE_BUY_ENTITY)
        price_sell_ent = self._cfg.get(CONF_PRICE_SELL_ENTITY)

        extra_units: dict[str, str | None] = {}
        for ent_id in (*soc_ents, price_buy_ent, price_sell_ent):
            if not ent_id:
                continue
            st_obj = self.hass.states.get(ent_id)
            unit = st_obj.attributes.get("unit_of_measurement") if st_obj else None
            extra_units[ent_id] = str(unit) if unit is not None else None

        # Check if price_buy_ent is official HA Core Nord Pool (raw wholesale spot)
        is_nordpool = False
        if price_buy_ent:
            from homeassistant.helpers import entity_registry as er

            reg_ent = er.async_get(self.hass).async_get(price_buy_ent)
            is_nordpool = reg_ent is not None and reg_ent.platform == "nordpool"

        tariff_cfg = self._build_tariff_config()
        if is_nordpool:
            from .const import PRICING_MODE_SPOT_FORMULA

            tariff_cfg = replace(tariff_cfg, pricing_mode=PRICING_MODE_SPOT_FORMULA)

        return ChartHistoryBackfillConfig(
            sensors=sensors,
            battery_soc_entities=soc_ents,
            price_buy_entity=price_buy_ent,
            price_sell_entity=price_sell_ent,
            tariff=tariff_cfg,
            fallback_soc_pct=self._read_current_soc_pct(),
            fallback_buy_price=self._last_slot_buy_price,
            fallback_sell_price=self._last_slot_sell_price,
            extra_entity_units=extra_units,
        )

    async def async_backfill_chart_history(
        self, days: int = CHART_HISTORY_RETENTION_DAYS
    ) -> int:
        """Backfill missing past 7-day + Today chart history from HA Recorder.

        Queries Long-Term Statistics first (fast, low SD-card overhead), then falls back
        to bounded Recorder state history (`get_significant_states`) for any configured
        P1, battery SoC/power, PV, or price sensor with missing or incomplete LTS coverage.
        Read-only and idempotent: never overwrites live 15-minute slots recorded by SolixFlow.
        """
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period
        except ImportError:
            _LOGGER.debug("Recorder unavailable; skipping chart history backfill")
            return 0

        chart_cfg = self._build_chart_backfill_config()
        stat_ids = chart_cfg.entity_ids
        if not stat_ids:
            return 0

        try:
            recorder = get_instance(self.hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Recorder instance unavailable; skipping chart backfill: %s", err)
            return 0

        now_local = dt_util.as_local(dt_util.now())
        today = now_local.date()
        lookback = max(1, min(CHART_HISTORY_RETENTION_DAYS, int(days)))
        start_time = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=lookback
        )

        stats: dict[str, list[dict[str, Any]]] = {}
        try:
            stats = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                start_time,
                now_local,
                stat_ids,
                "hour",
                None,
                {"mean"},
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Recorder chart statistics backfill query failed: %s", err)

        # Fall back to bounded Recorder state history for any sensor lacking full 7-day LTS
        missing_ids = entities_needing_state_history_fallback(
            stat_ids, stats, start_time
        )
        state_history: dict[str, list[Any]] = {}
        history_ok = not missing_ids
        if missing_ids:
            try:
                from homeassistant.components.recorder.history import get_significant_states

                state_history = await recorder.async_add_executor_job(
                    partial(
                        get_significant_states,
                        self.hass,
                        start_time,
                        now_local,
                        missing_ids,
                        include_start_time_state=True,
                        significant_changes_only=True,
                        minimal_response=True,
                        no_attributes=True,
                    )
                )
                history_ok = True
            except ImportError:
                _LOGGER.debug("Recorder state history unavailable; skipping chart fallback")
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Recorder chart state history fallback failed: %s", err)

        backfilled_slots = reconstruct_chart_history_slots(
            config=chart_cfg,
            start_time=start_time,
            end_time=now_local,
            statistics=stats,
            state_history=state_history,
            local_tz=now_local.tzinfo,
        )
        backfilled = merge_chart_history_slots(self._chart_history, backfilled_slots)

        marked_backfilled = False
        if history_ok and not self._chart_history_backfilled:
            self._chart_history_backfilled = True
            marked_backfilled = True

        if backfilled > 0:
            self._prune_chart_history(today)
            self._chart_history_dirty = True
            self._schedule_deferred_save()
            self._notify_chart_day()
            _LOGGER.info("Backfilled %d 15-min chart history slots from Recorder", backfilled)
        elif marked_backfilled:
            # Persist backfill_version so subsequent restarts don't re-query Recorder state history
            self._chart_history_dirty = True
            self._schedule_deferred_save()
        return backfilled

    # ------------------------------------------------------------------
    # Backup & Restore
    # ------------------------------------------------------------------
    def build_backup_dict(self) -> dict[str, Any]:
        return create_backup_payload(
            self.forecaster,
            self.savings,
            metadata={
                "entry_id": self.entry.entry_id,
                "capacity_kwh": self.battery.capacity_kwh,
                "connection_groups": self.battery.connection_groups,
            },
        )

    async def async_export_backup(self, filename: str | None = None) -> tuple[str, dict[str, Any]]:
        payload = self.build_backup_dict()
        target_name = filename or DEFAULT_BACKUP_FILENAME
        cfg_root = Path(self.hass.config.config_dir).resolve()
        target_path = Path(self.hass.config.path(target_name)).resolve()
        if not target_path.is_relative_to(cfg_root):
            raise ValueError("Export backup path must stay inside the Home Assistant /config/ directory")
        await self.hass.async_add_executor_job(write_backup_file, target_path, payload)
        return str(target_path), payload

    async def async_restore_backup(
        self,
        file_path: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        if payload is None:
            cfg_root = Path(self.hass.config.config_dir).resolve()
            path_obj = Path(
                file_path if file_path else self.hass.config.path(DEFAULT_BACKUP_FILENAME)
            ).resolve()
            if not path_obj.is_relative_to(cfg_root):
                raise ValueError(
                    "Restore backup path must stay inside the Home Assistant /config/ directory"
                )
            payload = await self.hass.async_add_executor_job(read_backup_file, path_obj)

        stats = validate_and_restore_backup(payload, self.forecaster, self.savings)
        today = dt_util.as_local(dt_util.now()).date()
        self._chart_day_flags = self.forecaster.get_all_day_flags()
        self._prune_chart_history(today)
        self._chart_history_dirty = True
        self._notify_chart_day()
        await self._async_flush_stores_now(force=True)
        await self.async_request_refresh()
        return stats

    # ------------------------------------------------------------------
    # Runtime Mutable Controls (Switches / Numbers)
    # ------------------------------------------------------------------
    async def async_set_shadow_mode(self, enabled: bool) -> None:
        self.controller.config.shadow_mode = bool(enabled)
        if not enabled:
            self.controller.clear_manual_override()
        await self._async_fast_reoptimize()

    async def async_set_allow_grid_export(self, enabled: bool) -> None:
        self.battery.allow_grid_export = bool(enabled)
        await self._async_fast_reoptimize()

    async def async_set_no_cooking_tonight(self, enabled: bool) -> None:
        self.no_cooking_tonight = bool(enabled)
        if self.no_cooking_tonight:
            self.away_today = False
            self.home_all_day = False
            self.home_all_day_until = None
            self.vacation_mode = False
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_set_away_today(self, enabled: bool) -> None:
        self.away_today = bool(enabled)
        if self.away_today:
            self.no_cooking_tonight = False
            self.home_all_day = False
            self.home_all_day_until = None
            self.vacation_mode = False
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_set_home_all_day(self, enabled: bool) -> None:
        self.home_all_day = bool(enabled)
        if self.home_all_day:
            self.home_all_day_until = compute_home_all_day_until(dt_util.as_local(dt_util.now()))
            self.no_cooking_tonight = False
            self.away_today = False
            self.vacation_mode = False
        else:
            self.home_all_day_until = None
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_restore_home_all_day(self, active_until: date | None) -> None:
        """Restore non-expired Home All Day toggle after HA restart and re-solve immediately."""
        today = dt_util.as_local(dt_util.now()).date()
        if active_until is None or active_until < today:
            return
        if not self.home_all_day and not self.vacation_mode:
            self.home_all_day = True
            self.home_all_day_until = active_until
            self.no_cooking_tonight = False
            self.away_today = False
            await self._async_fast_reoptimize()

    async def async_set_vacation_mode(self, enabled: bool) -> None:
        self.vacation_mode = bool(enabled)
        if self.vacation_mode:
            self.no_cooking_tonight = False
            self.away_today = False
            self.home_all_day = False
            self.home_all_day_until = None
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_restore_vacation_mode(self) -> None:
        """Restore persisted Vacation Mode after HA restart and re-solve immediately."""
        if not self.vacation_mode:
            self.vacation_mode = True
            self.no_cooking_tonight = False
            self.away_today = False
            self.home_all_day = False
            self.home_all_day_until = None
            self._sync_today_day_flags()
            await self._async_fast_reoptimize()

    def set_show_tomorrow(self, enabled: bool) -> None:
        self.set_chart_day_offset(1 if enabled else 0)

    async def async_set_battery_param(self, **kwargs: Any) -> None:
        """Update runtime battery parameters (clamped to connection-group guardrails)."""
        if "max_charge_power_w" in kwargs:
            self.battery.max_charge_power_w = max(
                0.0, min(float(kwargs["max_charge_power_w"]), self.battery.hard_max_power_w)
            )
        if "max_discharge_power_w" in kwargs:
            self.battery.max_discharge_power_w = max(
                0.0,
                min(float(kwargs["max_discharge_power_w"]), self.battery.hard_max_power_w),
            )
        if "min_soc_pct" in kwargs:
            self.battery.min_soc_pct = max(
                0.0, min(float(kwargs["min_soc_pct"]), self.battery.max_soc_pct - 5.0)
            )
        if "degradation_cost_eur_kwh" in kwargs:
            self.battery.degradation_cost_eur_kwh = max(
                0.0, float(kwargs["degradation_cost_eur_kwh"])
            )
        if "min_profit_margin_eur_kwh" in kwargs:
            self.battery.min_profit_margin_eur_kwh = max(
                0.0, float(kwargs["min_profit_margin_eur_kwh"])
            )
        await self._async_fast_reoptimize()
