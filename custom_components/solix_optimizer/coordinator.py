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
import math
from collections.abc import Callable
from datetime import date, datetime, timedelta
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

from . import chart_history as ch
from . import telemetry as tel
from .backfill import (
    backfill_forecaster_from_recorder_data,
    interpolate_short_chart_history_gaps,
    merge_chart_history_slots,
    reconstruct_chart_history_slots,
)
from .backup import (
    create_backup_payload,
    read_backup_file,
    validate_and_restore_backup,
    write_backup_file,
)
from .config_factory import (
    build_active_modifiers,
    build_battery_config,
    build_cold_derating_config,
    build_controller_config,
    build_smart_feed_in_config,
    build_tariff_config,
)
from .const import (
    CHART_HISTORY_RETENTION_DAYS,
    CONF_HABIT_WINDOW_WEEKS,
    CONF_HOME_ALL_DAY_SCALE_FACTOR,
    CONF_NO_COOKING_END_HOUR,
    CONF_NO_COOKING_START_HOUR,
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICE_SELL_ENTITY,
    CONF_PV_COUPLING_MODE,
    CONF_PV_POWER_ENTITY,
    DEFAULT_BACKUP_FILENAME,
    DEFAULT_BOOTSTRAP_DAYS,
    DEFAULT_HABIT_WINDOW_WEEKS,
    DEFAULT_HISTORY_FALLBACK_DAYS,
    DEFAULT_HOME_ALL_DAY_SCALE_FACTOR,
    DEFAULT_NO_COOKING_END_HOUR,
    DEFAULT_NO_COOKING_START_HOUR,
    DOMAIN,
    MAX_GAP_INTERPOLATION_SLOTS,
    MIN_HABIT_BOOTSTRAP_OBSERVATIONS,
    PV_COUPLING_AC,
    STORAGE_KEY_CHART_HISTORY,
    STORAGE_KEY_HABITS,
    STORAGE_KEY_SAVINGS,
    STORAGE_SAVE_DELAY_SECONDS,
    STORAGE_VERSION,
    TELEMETRY_SAMPLE_INTERVAL_SECONDS,
)
from .controller import SolixController
from .dashboard import DASHBOARD_URL_PATH
from .forecaster import HabitForecaster, compute_home_all_day_until
from .models import ControlCommand, LoadBreakdown, LoadModifier, OptimizationResult
from .optimization_pipeline import async_fetch_market_inputs, solve_battery_schedule
from .price_adapter import TariffConfig, is_market_price_non_positive
from .recorder_bridge import (
    async_fetch_recorder_backfill_data,
    async_fetch_recorder_gap_data,
    build_backfill_sensor_config,
    build_chart_backfill_config,
    find_latest_legacy_store_data,
)
from .savings import SavingsTracker
from .solar_adapter import detect_solar_curtailment
from .status_presenter import build_status_note as format_status_note

_LOGGER = logging.getLogger(__name__)


def build_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Shared Home Assistant DeviceInfo across all SolixFlow entity platforms."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="SolixFlow",
        manufacturer="SolixFlow",
        model="Deterministic LP Optimizer",
    )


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
        self.battery = build_battery_config(self._cfg)
        self.smart_feed_in = build_smart_feed_in_config(self._cfg)
        self.controller = SolixController(build_controller_config(self._cfg))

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
        self._habit_save_pending: bool = False
        self._savings_save_pending: bool = False
        self._history_save_pending: bool = False

        # Runtime override toggles & RAM-only UI browser state
        self.no_cooking_tonight: bool = False
        self.away_today: bool = False
        self.home_all_day: bool = False
        self.home_all_day_until: date | None = None
        self.vacation_mode: bool = False
        self.show_tomorrow: bool = False
        self.chart_day_offset: int = 0
        self.savings_browse_period: str = "month"  # month | year | years
        self.savings_browse_offset: int = 0  # 0 = current, 1 = previous, ...

        # In-RAM 15-min telemetry accumulator & 7-day persisted chart history
        self._bucket_start: datetime | None = None
        self._bucket_samples: list[LoadBreakdown] = []
        self._bucket_missed_samples: int = 0
        self._bucket_pv_available: bool = False
        self._chart_history: dict[str, dict[str, dict[str, Any]]] = {}
        self._chart_day_flags: dict[str, dict[str, bool]] = {}
        self._chart_history_dirty: bool = False
        self._chart_history_backfilled: bool = False
        self._startup_backfill_scheduled: bool = False
        self._gap_backfill_checked_keys: set[str] = set()
        self._gap_backfill_running: bool = False
        self._last_has_tomorrow_prices: bool | None = None
        self._cached_price_slots: list[Any] = []
        self._cached_solar_forecast_w: list[float] = []
        self._cached_raw_solar_forecast_w: list[float] = []
        self._latest_breakdown: LoadBreakdown | None = None
        self._last_published_load_w: float | None = None
        self._last_published_load_at: datetime | None = None
        self._last_solar_trigger_at: datetime | None = None
        self._last_full_refresh_at: datetime | None = None
        self._last_slot_planned_savings: float = 0.0
        self._last_slot_buy_price: float = 0.25
        self._last_slot_sell_price: float = 0.15
        self._last_slot_spot_price: float | None = None
        self._last_slot_tariff: TariffConfig = build_tariff_config(self._cfg)
        self._last_slot_expected_solar_w: float = 0.0

        self._unsubs: list[CALLBACK_TYPE] = []
        self._load_listeners: list[Callable[[], None]] = []
        self._savings_browser_listeners: list[Callable[[], None]] = []
        self._chart_day_listeners: list[Callable[[], None]] = []

    @property
    def latest_breakdown(self) -> LoadBreakdown | None:
        return self._latest_breakdown

    @property
    def last_command(self) -> ControlCommand | None:
        return self.controller.last_command

    def active_modifiers(self) -> list[LoadModifier]:
        """Return currently active built-in event modifiers (Vacation overrides daily toggles)."""
        return build_active_modifiers(
            self._cfg,
            vacation_mode=self.vacation_mode,
            no_cooking_tonight=self.no_cooking_tonight,
            away_today=self.away_today,
            home_all_day=self.home_all_day,
            home_all_day_until=self.home_all_day_until,
        )

    # ------------------------------------------------------------------
    # Targeted O(1) UI Listeners & Euro Savings Browser (strictly in RAM)
    # ------------------------------------------------------------------
    @staticmethod
    def _register_listener(
        bucket: list[Callable[[], None]], cb: Callable[[], None]
    ) -> CALLBACK_TYPE:
        bucket.append(cb)

        def _unsub() -> None:
            if cb in bucket:
                bucket.remove(cb)

        return _unsub

    def register_load_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        return self._register_listener(self._load_listeners, cb)

    def register_savings_browser_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        return self._register_listener(self._savings_browser_listeners, cb)

    def register_chart_day_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        return self._register_listener(self._chart_day_listeners, cb)

    def _notify_savings_browser(self) -> None:
        for cb in list(self._savings_browser_listeners):
            cb()

    def _notify_chart_day(self) -> None:
        for cb in list(self._chart_day_listeners):
            cb()

    def set_savings_browse_period(self, period: str) -> None:
        """Switch Euro Savings browser granularity (month/year/years) and reset to current."""
        clean_period = str(period).strip().lower()
        if clean_period in ("month", "year", "years"):
            self.savings_browse_period = clean_period
            self.savings_browse_offset = 0
            self._notify_savings_browser()

    def step_savings_browse_offset(self, delta: int) -> None:
        """Step Euro Savings browser backward (+1) or forward (-1) in RAM, clamped to data."""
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
    # 7-Day Chart History Browser & Retroactive Past-Day Flags
    # ------------------------------------------------------------------
    @staticmethod
    def chart_day_label_for_offset(offset: int) -> str:
        return ch.chart_day_label_for_offset(offset)

    @staticmethod
    def chart_day_offset_for_label(label: str) -> int:
        return ch.chart_day_offset_for_label(label)

    def valid_chart_day_offsets(self, ref_date: date | None = None) -> list[int]:
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return ch.valid_chart_day_offsets(self._chart_history, today)

    def min_chart_day_offset(self, ref_date: date | None = None) -> int:
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return ch.min_chart_day_offset(self._chart_history, today)

    def available_chart_day_options(self, ref_date: date | None = None) -> list[str]:
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return ch.available_chart_day_options(self._chart_history, today)

    def set_chart_day_offset(self, offset: int) -> None:
        """Set active chart day (+1=Tomorrow, 0=Today, -1..-7=past days with data)."""
        clamped = ch.clamp_chart_day_offset(offset, self.valid_chart_day_offsets())
        if clamped != self.chart_day_offset:
            self.chart_day_offset = clamped
            self.show_tomorrow = clamped == 1
            self._notify_chart_day()

    def step_chart_day_offset(self, delta: int) -> None:
        """Step chart day backward (-1) or forward (+1), skipping empty past days."""
        target = ch.step_chart_day_offset_value(
            self.chart_day_offset, delta, self.valid_chart_day_offsets()
        )
        self.set_chart_day_offset(target)

    def needs_chart_history_backfill(self, ref_date: date | None = None) -> bool:
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return ch.needs_chart_history_backfill(
            self._chart_history, self._chart_history_backfilled, today
        )

    def _prune_chart_history(self, today: date) -> bool:
        pruned_hist = ch.prune_chart_history_dicts(
            self._chart_history, self._chart_day_flags, today
        )
        cutoff_str = (today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)).isoformat()
        if self._gap_backfill_checked_keys:
            self._gap_backfill_checked_keys = {
                k for k in self._gap_backfill_checked_keys if k[:10] >= cutoff_str
            }
        return bool(pruned_hist or self.forecaster.prune_recent_days(today))

    def _export_chart_history_dict(self) -> dict[str, Any]:
        return ch.export_chart_history_dict(
            self._chart_history, self._chart_day_flags, self._chart_history_backfilled
        )

    def _load_chart_history_dict(self, data: dict[str, Any], today: date) -> None:
        parsed = ch.parse_chart_history_dict(data)
        if parsed is None:
            return
        self._chart_history, self._chart_day_flags, self._chart_history_backfilled = parsed
        self._prune_chart_history(today)
        self._chart_history_dirty = False

    def _sync_day_flags_from_stores(self, today: date) -> None:
        """Reconcile persisted per-date flags between history storage and HabitForecaster."""
        merged = ch.merge_persisted_day_flags(
            (self.forecaster.get_all_day_flags(), self._chart_day_flags), today
        )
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
        if self.chart_day_offset >= 0:
            return None
        today = ref_date or dt_util.as_local(dt_util.now()).date()
        return today + timedelta(days=self.chart_day_offset)

    def get_day_flags(self, target_date: date | str) -> dict[str, bool]:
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
        target = self.selected_past_chart_date()
        return bool(self.get_day_flags(target).get(flag, False)) if target else False

    async def async_set_past_day_flag(
        self,
        target_date: date | str,
        *,
        away: bool | None = None,
        no_cooking: bool | None = None,
        home_all_day: bool | None = None,
    ) -> bool:
        """Retroactively toggle 'away' / 'no_cooking' / 'home_all_day' for a past day."""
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
        new_flags, changed = ch.apply_exclusive_day_flag_update(
            self.get_day_flags(day_str),
            away=away,
            no_cooking=no_cooking,
            home_all_day=home_all_day,
        )
        if not changed:
            return False

        if any(new_flags.values()):
            self._chart_day_flags[day_str] = new_flags
        else:
            self._chart_day_flags.pop(day_str, None)

        self.forecaster.set_day_flags(
            day_str,
            away=new_flags["away"],
            no_cooking=new_flags["no_cooking"],
            home_all_day=new_flags["home_all_day"],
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
        target = self.selected_past_chart_date()
        if target is None:
            return False
        return await self.async_set_past_day_flag(
            target, away=away, no_cooking=no_cooking, home_all_day=home_all_day
        )

    def _sync_today_day_flags(self) -> None:
        """Mirror today's proactive override switches into persisted daily flags."""
        today_str = dt_util.as_local(dt_util.now()).date().isoformat()
        flags = {
            "away": bool(self.away_today),
            "no_cooking": bool(self.no_cooking_tonight),
            "home_all_day": bool(self.home_all_day),
        }
        if any(flags.values()):
            self._chart_day_flags[today_str] = flags
        else:
            self._chart_day_flags.pop(today_str, None)
        if self.forecaster.set_day_flags(
            today_str,
            away=flags["away"],
            no_cooking=flags["no_cooking"],
            home_all_day=flags["home_all_day"],
        ):
            self._chart_history_dirty = True
            self._schedule_deferred_save()

    # ------------------------------------------------------------------
    # Lifecycle, Reinstall Recovery & Single-Shot 3-Hour Deferred Storage
    # ------------------------------------------------------------------
    def _find_pending_chart_gap(self) -> tuple[datetime, datetime, list[str]] | None:
        return ch.find_chart_history_gaps(
            self._chart_history,
            dt_util.as_local(dt_util.now()),
            ignore_keys=self._gap_backfill_checked_keys,
        )

    def _schedule_gap_backfill(self) -> None:
        if self._gap_backfill_running or not hasattr(self.hass, "async_create_task"):
            return
        self.hass.async_create_task(self.async_backfill_chart_gaps())

    def _schedule_startup_backfill(self) -> None:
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
        elif self._find_pending_chart_gap() is not None:
            self._schedule_gap_backfill()

    def _find_latest_legacy_store_data(self, key_prefix: str) -> dict[str, Any] | None:
        return find_latest_legacy_store_data(self.hass, key_prefix, self.entry.entry_id)

    async def _async_load_store_or_recover(
        self, store: Store[dict[str, Any]], key_prefix: str
    ) -> tuple[dict[str, Any] | None, bool]:
        """Load current store, or auto-recover newest prior install's store if empty."""
        data = await store.async_load()
        if isinstance(data, dict):
            return data, False
        if hasattr(self.hass, "async_add_executor_job"):
            recovered = await self.hass.async_add_executor_job(
                self._find_latest_legacy_store_data, key_prefix
            )
            if isinstance(recovered, dict):
                return recovered, True
        return None, False

    async def async_initialize(self) -> None:
        """Load persisted .storage/ data (auto-recovering on reinstall), bootstrap, and start timers."""
        recovered_any = False

        habits_data, habits_recovered = await self._async_load_store_or_recover(
            self._habit_store, STORAGE_KEY_HABITS
        )
        if isinstance(habits_data, dict):
            try:
                self.forecaster.load_dict(habits_data)
                if habits_recovered:
                    self.forecaster._dirty = True
                    recovered_any = True
            except ValueError as err:
                _LOGGER.warning("Ignoring corrupt habit store: %s", err)

        savings_data, savings_recovered = await self._async_load_store_or_recover(
            self._savings_store, STORAGE_KEY_SAVINGS
        )
        if isinstance(savings_data, dict):
            try:
                self.savings.load_dict(savings_data)
                if savings_recovered:
                    self.savings._dirty = True
                    recovered_any = True
            except ValueError as err:
                _LOGGER.warning("Ignoring corrupt savings store: %s", err)

        today = dt_util.as_local(dt_util.now()).date()
        history_data, history_recovered = await self._async_load_store_or_recover(
            self._history_store, STORAGE_KEY_CHART_HISTORY
        )
        if isinstance(history_data, dict):
            self._load_chart_history_dict(history_data, today)
            if history_recovered:
                self._chart_history_dirty = True
                recovered_any = True
        self._sync_day_flags_from_stores(today)
        if recovered_any:
            if habits_recovered:
                self.forecaster._dirty = True
            if history_recovered:
                self._chart_history_dirty = True
            self._schedule_deferred_save()

        self._register_timers_and_listeners()
        await self._handle_telemetry_sample(dt_util.now())
        await self.async_config_entry_first_refresh()
        if self.hass.is_running:
            self._schedule_startup_backfill()

    def _register_timers_and_listeners(self) -> None:
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._handle_telemetry_sample,
                timedelta(seconds=TELEMETRY_SAMPLE_INTERVAL_SECONDS),
            )
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._handle_quarter_hour, minute=[0, 15, 30, 45], second=5
            )
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._handle_midnight_reset, hour=0, minute=0, second=2
            )
        )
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
                    self.hass, price_entities, self._handle_price_state_change
                )
            )
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._handle_ha_stop)
        )
        if not self.hass.is_running:
            self._unsubs.append(
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._handle_ha_started
                )
            )

    async def async_shutdown(self) -> None:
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
        """Schedule a single 3-hour deferred .storage/ write per dirty store (SD-card friendly)."""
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
    # Telemetry Sampling, Quarter-Hour Accounting & Midnight Reset
    # ------------------------------------------------------------------
    def read_battery_temperature_c(self) -> float | None:
        return tel.read_battery_temperature_c(self.hass, self._cfg)

    def _read_current_soc_pct(self) -> float:
        return tel.read_current_soc_pct(self.hass, self._cfg)

    def _sample_load_breakdown(self) -> LoadBreakdown | None:
        return tel.sample_load_breakdown(self.hass, self._cfg)

    async def _handle_telemetry_sample(self, now: datetime) -> None:
        """60s in-RAM sampler; throttles HA sensor publishing to protect SD card."""
        now_local = dt_util.as_local(now)
        if self._bucket_start is None:
            self._bucket_start = now_local.replace(
                minute=(now_local.minute // 15) * 15, second=0, microsecond=0
            )
        breakdown = self._sample_load_breakdown()
        if breakdown is None:
            self._bucket_missed_samples += 1
            return

        self._latest_breakdown = breakdown
        pv_ent = self._cfg.get(CONF_PV_POWER_ENTITY)
        if pv_ent and tel.read_watts(self.hass, pv_ent) is not None:
            self._bucket_pv_available = True
        self._bucket_samples.append(breakdown)
        if len(self._bucket_samples) > 60:
            del self._bucket_samples[:-60]

        if tel.should_publish_reconstructed_load(
            breakdown.reconstructed_load_w,
            self._last_published_load_w,
            self._last_published_load_at,
            now,
        ):
            self._last_published_load_w = breakdown.reconstructed_load_w
            self._last_published_load_at = now
            for cb in list(self._load_listeners):
                cb()

        if tel.should_trigger_solar_surplus_capture(
            current_action=self.data.current_action if self.data is not None else None,
            breakdown=breakdown,
            soc_pct=self._read_current_soc_pct(),
            max_soc_pct=self.battery.max_soc_pct,
            last_trigger_at=self._last_solar_trigger_at,
            now=now,
        ):
            self._last_solar_trigger_at = now
            self.hass.async_create_task(self.async_request_refresh())

    async def _handle_quarter_hour(self, now: datetime) -> None:
        """Finalize completed 15-min bucket (habits + realized savings) and re-optimize."""
        has_valid_bucket = (
            self._bucket_start is not None
            and bool(self._bucket_samples)
            and len(self._bucket_samples) >= self._bucket_missed_samples
        )
        if has_valid_bucket and self._bucket_start is not None:
            pv_mode = str(self._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC))
            avg_bd = tel.average_load_breakdowns(self._bucket_samples, pv_mode)
            bucket_local = dt_util.as_local(self._bucket_start)

            self.forecaster.observe(
                slot_start=bucket_local,
                gross_load_w=avg_bd.reconstructed_load_w,
                active_modifiers=self.active_modifiers(),
                slot_source="live",
            )
            self.savings.record_interval(
                slot_start=bucket_local,
                duration_hours=0.25,
                p1_net_w=avg_bd.p1_net_w,
                reconstructed_load_w=avg_bd.reconstructed_load_w,
                pv_ac_w=avg_bd.pv_w if pv_mode == PV_COUPLING_AC else 0.0,
                battery_charge_w=avg_bd.battery_charge_w,
                battery_discharge_w=avg_bd.battery_discharge_w,
                buy_price=self._last_slot_buy_price,
                sell_price=self._last_slot_sell_price,
                degradation_cost_eur_kwh=self.battery.degradation_cost_eur_kwh,
                shadow_mode=self.controller.config.shadow_mode,
                shadow_planned_savings_eur=self._last_slot_planned_savings,
            )

            bucket_day = bucket_local.date().isoformat()
            bucket_key = bucket_local.isoformat()
            is_new_day = bucket_day not in self._chart_history

            slot_buy = self._last_slot_buy_price
            slot_sell = self._last_slot_sell_price
            slot_spot = self._last_slot_spot_price
            expected_solar_w = self._last_slot_expected_solar_w
            for idx, cached_slot in enumerate(self._cached_price_slots):
                if cached_slot.start <= bucket_local < cached_slot.end:
                    slot_buy = cached_slot.buy_price
                    slot_sell = cached_slot.sell_price
                    slot_spot = cached_slot.spot_price
                    if idx < len(self._cached_raw_solar_forecast_w):
                        expected_solar_w = self._cached_raw_solar_forecast_w[idx]
                    break

            slot_mid = bucket_local + timedelta(minutes=7, seconds=30)
            solar_curtailed = detect_solar_curtailment(
                smart_feed_in_enabled=self.smart_feed_in.enabled,
                slot_time=slot_mid,
                latitude=self.hass.config.latitude,
                longitude=self.hass.config.longitude,
                expected_solar_w=expected_solar_w,
                actual_pv_w=avg_bd.pv_w if self._bucket_pv_available else None,
                has_pv_sensor=bool(self._cfg.get(CONF_PV_POWER_ENTITY)),
                market_price_non_positive=is_market_price_non_positive(
                    slot_buy,
                    slot_sell,
                    self._last_slot_tariff,
                    spot_price=slot_spot,
                ),
            )

            live_slot = ch.build_chart_history_slot(
                slot_start_iso=bucket_key,
                breakdown=avg_bd,
                soc_pct=self._read_current_soc_pct(),
                buy_price=self._last_slot_buy_price,
                sell_price=self._last_slot_sell_price,
                solar_curtailed=solar_curtailed,
            )
            live_slot["source"] = "live"
            self._chart_history.setdefault(bucket_day, {})[bucket_key] = live_slot
            # Re-open immediately preceding missing slots now that a live right-hand anchor exists
            for back_step in range(1, MAX_GAP_INTERPOLATION_SLOTS + 1):
                prev_key = (bucket_local - timedelta(minutes=15 * back_step)).isoformat()
                self._gap_backfill_checked_keys.discard(prev_key)
            self._prune_chart_history(bucket_local.date())
            self._chart_history_dirty = True
            self._schedule_deferred_save()
            if is_new_day:
                self._notify_chart_day()
        elif self._bucket_start is not None:
            # Sensors were unavailable for the interval: mark explicitly missing (never verified 0 W
            # and never fed into 7-day habit baselines) so Recorder backfill can repair it.
            bucket_local = dt_util.as_local(self._bucket_start)
            bucket_day = bucket_local.date().isoformat()
            bucket_key = bucket_local.isoformat()
            existing = self._chart_history.get(bucket_day, {}).get(bucket_key)
            if existing is None or ch.is_missing_chart_slot(existing):
                slot_buy = self._last_slot_buy_price
                slot_sell = self._last_slot_sell_price
                for cached_slot in self._cached_price_slots:
                    if cached_slot.start <= bucket_local < cached_slot.end:
                        slot_buy = cached_slot.buy_price
                        slot_sell = cached_slot.sell_price
                        break
                self._chart_history.setdefault(bucket_day, {})[bucket_key] = (
                    ch.build_missing_chart_history_slot(
                        bucket_key, buy_price=slot_buy, sell_price=slot_sell
                    )
                )
                self._gap_backfill_checked_keys.discard(bucket_key)
                self._prune_chart_history(bucket_local.date())
                self._chart_history_dirty = True
                self._schedule_deferred_save()

        self._bucket_samples.clear()
        self._bucket_missed_samples = 0
        self._bucket_pv_available = False
        self._bucket_start = dt_util.as_local(now).replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )
        await self.async_request_refresh()
        if self._find_pending_chart_gap() is not None:
            self._schedule_gap_backfill()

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
        now_local = dt_util.as_local(now)
        self._prune_chart_history(now_local.date())
        ch.seed_today_past_price_history(
            self._chart_history,
            raw_buy_attrs=raw_buy_attrs,
            raw_sell_attrs=raw_sell_attrs,
            tariff_cfg=tariff_cfg,
            now_local=now_local,
            current_soc_pct=self._read_current_soc_pct(),
            as_local_fn=dt_util.as_local,
        )

    def get_combined_chart_schedule(self) -> list[dict[str, Any]]:
        """Return chart slots for the active day (Today/Tomorrow OR selected past day -1..-7)."""
        today = dt_util.as_local(dt_util.now()).date()
        future = self.data.to_schedule_attributes() if self.data is not None else []
        return ch.combine_chart_schedule(
            self._chart_history, future, self.chart_day_offset, today
        )

    def get_active_chart_daily_totals(
        self, schedule: list[dict[str, Any]] | None = None
    ) -> dict[str, float]:
        """Compute daily energy totals (kWh) for the 5 power flows on the active chart day."""
        today = dt_util.as_local(dt_util.now()).date()
        target_date = today + timedelta(days=self.chart_day_offset)
        slots = schedule if schedule is not None else self.get_combined_chart_schedule()
        return ch.compute_chart_day_totals(
            slots, target_date, as_local_fn=dt_util.as_local
        )

    def get_active_chart_average_prices(
        self, schedule: list[dict[str, Any]] | None = None
    ) -> tuple[float | None, float | None]:
        """Compute duration-weighted average (buy, sell) €/kWh for the active chart day."""
        today = dt_util.as_local(dt_util.now()).date()
        target_date = today + timedelta(days=self.chart_day_offset)
        slots = schedule if schedule is not None else self.get_combined_chart_schedule()
        return ch.compute_chart_day_average_prices(
            slots, target_date, as_local_fn=dt_util.as_local
        )

    def has_tomorrow_prices(self, result: OptimizationResult | None = None) -> bool:
        """Return True if valid buy/sell price slots exist for tomorrow (independent of chart day)."""
        res = result if result is not None else self.data
        if res is None or not res.slots:
            return False
        tomorrow_date = dt_util.as_local(dt_util.now()).date() + timedelta(days=1)
        for slot in res.slots:
            if dt_util.as_local(slot.start).date() != tomorrow_date:
                continue
            if math.isfinite(slot.buy_price) and math.isfinite(slot.sell_price):
                return True
        return False

    def _notify_dashboard_if_tomorrow_availability_changed(
        self, result: OptimizationResult | None = None
    ) -> None:
        """Fire `lovelace_updated` on the rare False<->True tomorrow-price transition (<=2x/day)."""
        now_has_tmr = self.has_tomorrow_prices(result)
        prev = self._last_has_tomorrow_prices
        self._last_has_tomorrow_prices = now_has_tmr
        if prev is not None and prev != now_has_tmr and hasattr(self.hass, "bus"):
            self.hass.bus.async_fire(
                "lovelace_updated", {"url_path": DASHBOARD_URL_PATH}
            )

    def build_status_note(self) -> str:
        """Generate a plain-English summary of the current battery, solar, and grid state."""
        return format_status_note(
            self.data,
            soc_pct=self._read_current_soc_pct(),
            battery=self.battery,
            cold_cfg=build_cold_derating_config(self._cfg),
            temp_c=self.read_battery_temperature_c(),
            vacation_mode=self.vacation_mode,
            no_cooking_tonight=self.no_cooking_tonight,
            away_today=self.away_today,
            home_all_day=self.home_all_day,
            home_all_day_until=self.home_all_day_until,
            home_all_day_scale=float(
                self._cfg.get(
                    CONF_HOME_ALL_DAY_SCALE_FACTOR, DEFAULT_HOME_ALL_DAY_SCALE_FACTOR
                )
            ),
            today=dt_util.as_local(dt_util.now()).date(),
        )

    @callback
    def _handle_price_state_change(self, event: Event) -> None:
        new_state = event.data.get("new_state") if hasattr(event, "data") else None
        if new_state is not None and new_state.state in ("unknown", "unavailable"):
            return
        now = dt_util.now()
        # Never debounce when self.data is None so startup/outage recovery
        # runs immediately the moment Nord Pool / price sensor comes online.
        if (
            self.data is not None
            and self._last_full_refresh_at is not None
            and (now - self._last_full_refresh_at).total_seconds() < 30.0
        ):
            return
        self.hass.async_create_task(self.async_request_refresh())

    # ------------------------------------------------------------------
    # Core LP Optimization Update & Fast Toggle Re-Solve
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> OptimizationResult | None:
        """Fetch prices & solar forecast, solve LP, and dispatch battery control."""
        now = dt_util.now()
        self._last_full_refresh_at = now
        fetched = await async_fetch_market_inputs(
            self.hass, self._cfg, latest_breakdown=self._latest_breakdown, now=now
        )
        if fetched is None:
            return self.data

        self._seed_today_past_price_history(
            fetched.used_buy_attrs, fetched.used_sell_attrs, fetched.used_tariff, now
        )
        if self._startup_backfill_scheduled and self._find_pending_chart_gap() is not None:
            self._schedule_gap_backfill()
        self._cached_price_slots = fetched.price_slots
        self._cached_solar_forecast_w = fetched.solar_forecast_w
        self._cached_raw_solar_forecast_w = fetched.raw_solar_forecast_w
        self._last_slot_tariff = fetched.used_tariff
        if fetched.price_slots:
            self._last_slot_spot_price = fetched.price_slots[0].spot_price
        if fetched.raw_solar_forecast_w:
            self._last_slot_expected_solar_w = fetched.raw_solar_forecast_w[0]
        result = await self._async_solve_and_dispatch(
            fetched.price_slots, fetched.solar_forecast_w, now
        )
        self._notify_dashboard_if_tomorrow_availability_changed(result)
        return result

    async def _async_solve_and_dispatch(
        self,
        price_slots: list[Any],
        solar_forecast_w: list[float],
        now: datetime,
    ) -> OptimizationResult:
        """Run the fast pure-Python LP solver (~5 ms) and dispatch controller."""
        solved = solve_battery_schedule(
            self.battery,
            self._cfg,
            forecaster=self.forecaster,
            price_slots=price_slots,
            solar_forecast_w=solar_forecast_w,
            latest_breakdown=self._latest_breakdown,
            active_modifiers=self.active_modifiers(),
            soc_pct=self._read_current_soc_pct(),
            temp_c=self.read_battery_temperature_c(),
            vacation_mode=self.vacation_mode,
            now=now,
        )
        result = solved.result
        if result.current_slot is not None and solved.dispatch_slot is not None:
            curr = result.current_slot
            self._last_slot_buy_price = curr.buy_price
            self._last_slot_sell_price = curr.sell_price
            self._last_slot_planned_savings = curr.baseline_cost_eur - curr.slot_cost_eur

            async def _call_svc(domain: str, service: str, data: dict[str, Any]) -> None:
                # blocking=True ensures strict sequential execution:
                # Operating Mode -> Grid Flow -> Power Control -> Reserve SoC
                await self.hass.services.async_call(domain, service, data, blocking=True)

            def _read_st(ent_id: str) -> str | None:
                st = self.hass.states.get(ent_id)
                return st.state if st else None

            cmd = await self.controller.apply_slot(
                slot=solved.dispatch_slot,
                battery=solved.dispatch_battery,
                now=now,
                call_service=_call_svc,
                read_state=_read_st,
            )
            if cmd.reason == "service_error":
                _LOGGER.warning(
                    "Live battery control dispatch failed for action '%s' (will retry next cycle)",
                    cmd.action,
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
                result = await self._async_solve_and_dispatch(
                    [p[0] for p in live_pairs], [p[1] for p in live_pairs], now
                )
                self.async_set_updated_data(result)
                return
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Cold-Start Battery-Aware Recorder Backfills (2-Tier Read-Only)
    # ------------------------------------------------------------------
    async def _async_startup_bootstrap(self, days: int = DEFAULT_BOOTSTRAP_DAYS) -> None:
        inserted = await self.async_bootstrap_habits(days=days)
        if inserted > 0 and self.data is not None:
            await self._async_fast_reoptimize()

    async def async_bootstrap_habits(self, days: int = DEFAULT_BOOTSTRAP_DAYS) -> int:
        """Bootstrap 7-day habit curves from HA Recorder statistics/history (battery & PV aware)."""
        sensor_cfg = build_backfill_sensor_config(self.hass, self._cfg)
        end_time = dt_util.now()
        lookback_days = max(1, min(90, int(days)))
        start_time = end_time - timedelta(days=lookback_days)
        hist_start = end_time - timedelta(days=min(lookback_days, DEFAULT_HISTORY_FALLBACK_DAYS))

        fetched = await async_fetch_recorder_backfill_data(
            self.hass,
            stat_ids=sensor_cfg.entity_ids,
            stats_start=start_time,
            hist_start=hist_start,
            end_time=end_time,
            context_label="habit bootstrap",
        )
        if fetched is None:
            return 0
        stats, state_history, _ = fetched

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

    async def async_backfill_chart_history(
        self, days: int = CHART_HISTORY_RETENTION_DAYS
    ) -> int:
        """Backfill missing past 7-day + Today chart history from HA Recorder (read-only)."""
        chart_cfg = build_chart_backfill_config(
            self.hass,
            self._cfg,
            tariff_cfg=build_tariff_config(self._cfg),
            fallback_soc_pct=self._read_current_soc_pct(),
            fallback_buy_price=self._last_slot_buy_price,
            fallback_sell_price=self._last_slot_sell_price,
        )
        now_local = dt_util.as_local(dt_util.now())
        today = now_local.date()
        lookback = max(1, min(CHART_HISTORY_RETENTION_DAYS, int(days)))
        start_time = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=lookback
        )

        fetched = await async_fetch_recorder_backfill_data(
            self.hass,
            stat_ids=chart_cfg.entity_ids,
            stats_start=start_time,
            hist_start=start_time,
            end_time=now_local,
            context_label="chart history backfill",
        )
        if fetched is None:
            return 0
        stats, state_history, history_ok = fetched

        backfilled_slots = reconstruct_chart_history_slots(
            config=chart_cfg,
            start_time=start_time,
            end_time=now_local,
            statistics=stats,
            state_history=state_history,
            local_tz=now_local.tzinfo,
        )
        backfilled = merge_chart_history_slots(self._chart_history, backfilled_slots)
        interpolated = interpolate_short_chart_history_gaps(
            self._chart_history,
            max_gap_slots=MAX_GAP_INTERPOLATION_SLOTS,
            local_tz=now_local.tzinfo,
        )
        total_changed = backfilled + interpolated

        marked_backfilled = False
        if history_ok and not self._chart_history_backfilled:
            self._chart_history_backfilled = True
            marked_backfilled = True

        if total_changed > 0:
            self._prune_chart_history(today)
            self._chart_history_dirty = True
            self._schedule_deferred_save()
            self._notify_chart_day()
            _LOGGER.info(
                "Backfilled %d 15-min chart history slots from Recorder (%d interpolated)",
                backfilled,
                interpolated,
            )
        elif marked_backfilled:
            self._chart_history_dirty = True
            self._schedule_deferred_save()
        return total_changed

    async def async_backfill_chart_gaps(
        self,
        *,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        allow_interpolation: bool = True,
    ) -> int:
        """Backfill missing/offline 15-min chart gaps from high-res Recorder history.

        Queries Recorder state history and 5-minute statistics strictly bounded to
        the detected gap window. If Recorder also lacks samples for a brief outage
        (<= MAX_GAP_INTERPOLATION_SLOTS), interpolates SoC/power between adjacent
        real slots and tags slots as backfilled without touching 7-day habit baselines.
        """
        if self._gap_backfill_running:
            return 0
        self._gap_backfill_running = True
        try:
            now_local = dt_util.as_local(dt_util.now())
            today = now_local.date()
            gap_keys: list[str] = []
            if start_time is None or end_time is None:
                found = self._find_pending_chart_gap()
                if found is None:
                    return 0
                gap_start, gap_end, gap_keys = found
            else:
                gap_start, gap_end = start_time, end_time

            chart_cfg = build_chart_backfill_config(
                self.hass,
                self._cfg,
                tariff_cfg=build_tariff_config(self._cfg),
                fallback_soc_pct=self._read_current_soc_pct(),
                fallback_buy_price=self._last_slot_buy_price,
                fallback_sell_price=self._last_slot_sell_price,
            )

            backfilled = 0
            fetched = await async_fetch_recorder_gap_data(
                self.hass,
                entity_ids=chart_cfg.entity_ids,
                start_time=gap_start,
                end_time=gap_end,
                context_label="chart gap backfill",
            )
            if fetched is not None:
                stats, state_history, _ = fetched
                reconstructed = reconstruct_chart_history_slots(
                    config=chart_cfg,
                    start_time=gap_start,
                    end_time=gap_end,
                    statistics=stats,
                    state_history=state_history,
                    local_tz=now_local.tzinfo,
                    strict_sensors=True,
                    require_in_slot_activity=True,
                )
                backfilled = merge_chart_history_slots(self._chart_history, reconstructed)

            interpolated = (
                interpolate_short_chart_history_gaps(
                    self._chart_history,
                    max_gap_slots=MAX_GAP_INTERPOLATION_SLOTS,
                    local_tz=now_local.tzinfo,
                )
                if allow_interpolation
                else 0
            )

            # Mark unresolved gap keys as checked so unrecoverable outages don't re-query every tick
            for g_key in gap_keys:
                g_day = g_key[:10]
                slot = self._chart_history.get(g_day, {}).get(g_key)
                if ch.is_missing_chart_slot(slot):
                    self._gap_backfill_checked_keys.add(g_key)
                else:
                    self._gap_backfill_checked_keys.discard(g_key)

            total_changed = backfilled + interpolated
            if total_changed > 0:
                self._prune_chart_history(today)
                self._chart_history_dirty = True
                self._schedule_deferred_save()
                self._notify_chart_day()
                _LOGGER.info(
                    "Repaired %d chart gap slots (%d from Recorder, %d interpolated)",
                    total_changed,
                    backfilled,
                    interpolated,
                )
            return total_changed
        finally:
            self._gap_backfill_running = False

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

    def _resolve_config_backup_path(self, raw_path: str | None, action: str) -> Path:
        cfg_root = Path(self.hass.config.config_dir).resolve()
        resolved = Path(
            raw_path if raw_path else self.hass.config.path(DEFAULT_BACKUP_FILENAME)
        ).resolve()
        if not resolved.is_relative_to(cfg_root):
            raise ValueError(
                f"{action} backup path must stay inside the Home Assistant /config/ directory"
            )
        return resolved

    async def async_export_backup(self, filename: str | None = None) -> tuple[str, dict[str, Any]]:
        payload = self.build_backup_dict()
        target_path = self._resolve_config_backup_path(
            self.hass.config.path(filename or DEFAULT_BACKUP_FILENAME), "Export"
        )
        await self.hass.async_add_executor_job(write_backup_file, target_path, payload)
        return str(target_path), payload

    async def async_restore_backup(
        self,
        file_path: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        if payload is None:
            path_obj = self._resolve_config_backup_path(file_path, "Restore")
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
    def _clear_override_toggles(self) -> None:
        self.no_cooking_tonight = False
        self.away_today = False
        self.home_all_day = False
        self.home_all_day_until = None
        self.vacation_mode = False

    async def async_set_shadow_mode(self, enabled: bool) -> None:
        self.controller.config.shadow_mode = bool(enabled)
        if not enabled:
            self.controller.clear_manual_override()
        await self._async_fast_reoptimize()

    async def async_set_allow_grid_export(self, enabled: bool) -> None:
        self.battery.allow_grid_export = bool(enabled)
        await self._async_fast_reoptimize()

    async def async_set_no_cooking_tonight(self, enabled: bool) -> None:
        if enabled:
            self._clear_override_toggles()
        self.no_cooking_tonight = bool(enabled)
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_set_away_today(self, enabled: bool) -> None:
        if enabled:
            self._clear_override_toggles()
        self.away_today = bool(enabled)
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_set_home_all_day(self, enabled: bool) -> None:
        if enabled:
            self._clear_override_toggles()
            self.home_all_day = True
            self.home_all_day_until = compute_home_all_day_until(dt_util.as_local(dt_util.now()))
        else:
            self.home_all_day = False
            self.home_all_day_until = None
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_restore_home_all_day(self, active_until: date | None) -> None:
        """Restore non-expired Home All Day toggle after HA restart and re-solve immediately."""
        today = dt_util.as_local(dt_util.now()).date()
        if active_until is None or active_until < today:
            return
        if not self.home_all_day and not self.vacation_mode:
            self._clear_override_toggles()
            self.home_all_day = True
            self.home_all_day_until = active_until
            await self._async_fast_reoptimize()

    async def async_set_vacation_mode(self, enabled: bool) -> None:
        if enabled:
            self._clear_override_toggles()
        self.vacation_mode = bool(enabled)
        self._sync_today_day_flags()
        await self._async_fast_reoptimize()

    async def async_restore_vacation_mode(self) -> None:
        """Restore persisted Vacation Mode after HA restart and re-solve immediately."""
        if not self.vacation_mode:
            self._clear_override_toggles()
            self.vacation_mode = True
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
