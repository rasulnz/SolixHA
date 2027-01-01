"""Chart-day view, past-day flags, and quarter-hour bucket accounting helpers for SolixFlow.

Extracted from ``coordinator.py`` so both humans and AI agents can edit chart-day
schedules, daily totals, tomorrow-price availability, retroactive day flags, or
15-minute bucket recording without loading the full coordinator lifecycle file.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import chart_history as ch
from . import telemetry as tel
from .const import (
    CHART_HISTORY_RETENTION_DAYS,
    CONF_PV_COUPLING_MODE,
    CONF_PV_POWER_ENTITY,
    MAX_GAP_INTERPOLATION_SLOTS,
    PV_COUPLING_AC,
)
from .dashboard import DASHBOARD_URL_PATH
from .models import OptimizationResult
from .price_adapter import is_market_price_non_positive
from .solar_adapter import detect_solar_curtailment

if TYPE_CHECKING:
    from .coordinator import SolixOptimizerCoordinator

_LOGGER = logging.getLogger(__name__)


def _dt() -> Any:
    """Resolve homeassistant.util.dt dynamically (safe under test module stubbing)."""
    from homeassistant.util import dt as dt_util

    return dt_util


def prune_chart_history(coord: SolixOptimizerCoordinator, today: date) -> bool:
    """Prune >7-day chart history, day flags, gap cache keys, and forecaster recent days."""
    pruned_hist = ch.prune_chart_history_dicts(
        coord._chart_history, coord._chart_day_flags, today
    )
    cutoff_str = (today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)).isoformat()
    if coord._gap_backfill_checked_keys:
        coord._gap_backfill_checked_keys = {
            k for k in coord._gap_backfill_checked_keys if k[:10] >= cutoff_str
        }
    return bool(pruned_hist or coord.forecaster.prune_recent_days(today))


def sync_day_flags_from_stores(coord: SolixOptimizerCoordinator, today: date) -> None:
    """Reconcile persisted per-date flags between history storage and HabitForecaster."""
    merged = ch.merge_persisted_day_flags(
        (coord.forecaster.get_all_day_flags(), coord._chart_day_flags), today
    )
    coord._chart_day_flags = merged
    for day_str, flag_map in merged.items():
        coord.forecaster.set_day_flags(
            day_str,
            away=flag_map["away"],
            no_cooking=flag_map["no_cooking"],
            home_all_day=flag_map["home_all_day"],
        )
    coord.forecaster.mark_saved()
    coord._chart_history_dirty = False


def get_day_flags(coord: SolixOptimizerCoordinator, target_date: date | str) -> dict[str, bool]:
    """Return away/no_cooking/home_all_day flags for a given date."""
    key = target_date.isoformat() if isinstance(target_date, date) else str(target_date)
    raw = coord._chart_day_flags.get(key)
    if raw is not None:
        return {
            "away": bool(raw.get("away", False)),
            "no_cooking": bool(raw.get("no_cooking", False)),
            "home_all_day": bool(raw.get("home_all_day", False)),
        }
    return coord.forecaster.get_day_flags(key)


async def async_set_past_day_flag(
    coord: SolixOptimizerCoordinator,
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
    dt_util = _dt()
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
        get_day_flags(coord, day_str),
        away=away,
        no_cooking=no_cooking,
        home_all_day=home_all_day,
    )
    if not changed:
        return False

    if any(new_flags.values()):
        coord._chart_day_flags[day_str] = new_flags
    else:
        coord._chart_day_flags.pop(day_str, None)

    coord.forecaster.set_day_flags(
        day_str,
        away=new_flags["away"],
        no_cooking=new_flags["no_cooking"],
        home_all_day=new_flags["home_all_day"],
    )
    coord._chart_history_dirty = True
    coord._schedule_deferred_save()
    coord._notify_chart_day()
    await coord._async_fast_reoptimize()
    return True


def sync_today_day_flags(coord: SolixOptimizerCoordinator) -> None:
    """Mirror today's proactive override switches into persisted daily flags."""
    dt_util = _dt()
    today_str = dt_util.as_local(dt_util.now()).date().isoformat()
    flags = {
        "away": bool(coord.away_today),
        "no_cooking": bool(coord.no_cooking_tonight),
        "home_all_day": bool(coord.home_all_day),
    }
    if any(flags.values()):
        coord._chart_day_flags[today_str] = flags
    else:
        coord._chart_day_flags.pop(today_str, None)
    if coord.forecaster.set_day_flags(
        today_str,
        away=flags["away"],
        no_cooking=flags["no_cooking"],
        home_all_day=flags["home_all_day"],
    ):
        coord._chart_history_dirty = True
        coord._schedule_deferred_save()


def get_combined_chart_schedule(coord: SolixOptimizerCoordinator) -> list[dict[str, Any]]:
    """Return chart slots for the active day (Today/Tomorrow OR selected past day -1..-7)."""
    dt_util = _dt()
    today = dt_util.as_local(dt_util.now()).date()
    future = coord.data.to_schedule_attributes() if coord.data is not None else []
    return ch.combine_chart_schedule(
        coord._chart_history, future, coord.chart_day_offset, today
    )


def get_active_chart_daily_totals(
    coord: SolixOptimizerCoordinator,
    schedule: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute daily energy totals (kWh) for the 5 power flows on the active chart day.

    On Today (`chart_day_offset == 0`), also includes `actual_so_far` covering only
    completed intervals before the current 15-minute bucket boundary.
    """
    dt_util = _dt()
    now_local = dt_util.as_local(dt_util.now())
    today = now_local.date()
    target_date = today + timedelta(days=coord.chart_day_offset)
    slots = schedule if schedule is not None else get_combined_chart_schedule(coord)
    totals: dict[str, Any] = ch.compute_chart_day_totals(
        slots, target_date, as_local_fn=dt_util.as_local
    )
    if coord.chart_day_offset == 0:
        cutoff = now_local.replace(
            minute=(now_local.minute // 15) * 15, second=0, microsecond=0
        )
        totals["actual_so_far"] = ch.compute_chart_day_totals(
            slots, target_date, as_local_fn=dt_util.as_local, before_dt=cutoff
        )
    return totals


def get_active_chart_average_prices(
    coord: SolixOptimizerCoordinator,
    schedule: list[dict[str, Any]] | None = None,
) -> tuple[float | None, float | None]:
    """Compute duration-weighted average (buy, sell) €/kWh for the active chart day."""
    dt_util = _dt()
    today = dt_util.as_local(dt_util.now()).date()
    target_date = today + timedelta(days=coord.chart_day_offset)
    slots = schedule if schedule is not None else get_combined_chart_schedule(coord)
    return ch.compute_chart_day_average_prices(
        slots, target_date, as_local_fn=dt_util.as_local
    )


def has_tomorrow_prices(
    coord: SolixOptimizerCoordinator,
    result: OptimizationResult | None = None,
) -> bool:
    """Return True if valid buy/sell price slots exist for tomorrow (independent of chart day)."""
    res = result if result is not None else coord.data
    if res is None or not res.slots:
        return False
    dt_util = _dt()
    tomorrow_date = dt_util.as_local(dt_util.now()).date() + timedelta(days=1)
    for slot in res.slots:
        if dt_util.as_local(slot.start).date() != tomorrow_date:
            continue
        if math.isfinite(slot.buy_price) and math.isfinite(slot.sell_price):
            return True
    return False


def notify_dashboard_if_tomorrow_availability_changed(
    coord: SolixOptimizerCoordinator,
    result: OptimizationResult | None = None,
) -> None:
    """Fire `lovelace_updated` on the rare False<->True tomorrow-price transition (<=2x/day)."""
    now_has_tmr = has_tomorrow_prices(coord, result)
    prev = coord._last_has_tomorrow_prices
    coord._last_has_tomorrow_prices = now_has_tmr
    if prev is not None and prev != now_has_tmr and hasattr(coord.hass, "bus"):
        coord.hass.bus.async_fire("lovelace_updated", {"url_path": DASHBOARD_URL_PATH})


def record_completed_quarter_hour_bucket(
    coord: SolixOptimizerCoordinator,
    now: datetime,
) -> None:
    """Finalize the completed 15-min telemetry bucket into habits, savings, and chart history."""
    dt_util = _dt()
    has_valid_bucket = (
        coord._bucket_start is not None
        and bool(coord._bucket_samples)
        and len(coord._bucket_samples) >= coord._bucket_missed_samples
    )
    if has_valid_bucket and coord._bucket_start is not None:
        pv_mode = str(coord._cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC))
        avg_bd = tel.average_load_breakdowns(coord._bucket_samples, pv_mode)
        bucket_local = dt_util.as_local(coord._bucket_start)

        bucket_day = bucket_local.date().isoformat()
        bucket_key = bucket_local.isoformat()
        is_new_day = bucket_day not in coord._chart_history

        # Resolve exact completed-slot buy/sell/spot prices before recording savings & chart
        # so a price refresh at :15:00 never attributes the next slot's price to this bucket.
        slot_buy = coord._last_slot_buy_price
        slot_sell = coord._last_slot_sell_price
        slot_spot = coord._last_slot_spot_price
        expected_solar_w = coord._last_slot_expected_solar_w
        for idx, cached_slot in enumerate(coord._cached_price_slots):
            if cached_slot.start <= bucket_local < cached_slot.end:
                slot_buy = cached_slot.buy_price
                slot_sell = cached_slot.sell_price
                slot_spot = cached_slot.spot_price
                if idx < len(coord._cached_raw_solar_forecast_w):
                    expected_solar_w = coord._cached_raw_solar_forecast_w[idx]
                break

        coord.forecaster.observe(
            slot_start=bucket_local,
            gross_load_w=avg_bd.reconstructed_load_w,
            active_modifiers=coord.active_modifiers(),
            slot_source="live",
        )
        coord.savings.record_interval(
            slot_start=bucket_local,
            duration_hours=0.25,
            p1_net_w=avg_bd.p1_net_w,
            reconstructed_load_w=avg_bd.reconstructed_load_w,
            pv_ac_w=avg_bd.pv_w if pv_mode == PV_COUPLING_AC else 0.0,
            battery_charge_w=avg_bd.battery_charge_w,
            battery_discharge_w=avg_bd.battery_discharge_w,
            buy_price=slot_buy,
            sell_price=slot_sell,
            degradation_cost_eur_kwh=coord.battery.degradation_cost_eur_kwh,
            shadow_mode=coord.controller.config.shadow_mode,
            shadow_planned_savings_eur=coord._last_slot_planned_savings,
        )

        slot_mid = bucket_local + timedelta(minutes=7, seconds=30)
        solar_curtailed = detect_solar_curtailment(
            smart_feed_in_enabled=coord.smart_feed_in.enabled,
            slot_time=slot_mid,
            latitude=coord.hass.config.latitude,
            longitude=coord.hass.config.longitude,
            expected_solar_w=expected_solar_w,
            actual_pv_w=avg_bd.pv_w if coord._bucket_pv_available else None,
            has_pv_sensor=bool(coord._cfg.get(CONF_PV_POWER_ENTITY)),
            market_price_non_positive=is_market_price_non_positive(
                slot_buy,
                slot_sell,
                coord._last_slot_tariff,
                spot_price=slot_spot,
            ),
        )

        live_slot = ch.build_chart_history_slot(
            slot_start_iso=bucket_key,
            breakdown=avg_bd,
            soc_pct=coord._read_current_soc_pct(),
            buy_price=slot_buy,
            sell_price=slot_sell,
            solar_curtailed=solar_curtailed,
        )
        live_slot["source"] = "live"
        coord._chart_history.setdefault(bucket_day, {})[bucket_key] = live_slot
        # Re-open immediately preceding missing slots now that a live right-hand anchor exists
        for back_step in range(1, MAX_GAP_INTERPOLATION_SLOTS + 1):
            prev_key = (bucket_local - timedelta(minutes=15 * back_step)).isoformat()
            coord._gap_backfill_checked_keys.discard(prev_key)
        coord._prune_chart_history(bucket_local.date())
        coord._chart_history_dirty = True
        coord._schedule_deferred_save()
        if is_new_day:
            coord._notify_chart_day()
    elif coord._bucket_start is not None:
        # Sensors were unavailable for the interval: mark explicitly missing (never verified 0 W
        # and never fed into 7-day habit baselines) so Recorder backfill can repair it.
        bucket_local = dt_util.as_local(coord._bucket_start)
        bucket_day = bucket_local.date().isoformat()
        bucket_key = bucket_local.isoformat()
        existing = coord._chart_history.get(bucket_day, {}).get(bucket_key)
        if existing is None or ch.is_missing_chart_slot(existing):
            slot_buy = coord._last_slot_buy_price
            slot_sell = coord._last_slot_sell_price
            for cached_slot in coord._cached_price_slots:
                if cached_slot.start <= bucket_local < cached_slot.end:
                    slot_buy = cached_slot.buy_price
                    slot_sell = cached_slot.sell_price
                    break
            coord._chart_history.setdefault(bucket_day, {})[bucket_key] = (
                ch.build_missing_chart_history_slot(
                    bucket_key, buy_price=slot_buy, sell_price=slot_sell
                )
            )
            coord._gap_backfill_checked_keys.discard(bucket_key)
            coord._prune_chart_history(bucket_local.date())
            coord._chart_history_dirty = True
            coord._schedule_deferred_save()

    coord._bucket_samples.clear()
    coord._bucket_missed_samples = 0
    coord._bucket_pv_available = False
    coord._bucket_start = dt_util.as_local(now).replace(
        minute=(now.minute // 15) * 15, second=0, microsecond=0
    )
