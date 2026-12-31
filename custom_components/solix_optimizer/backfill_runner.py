"""Async Recorder backfill orchestration for habits, 7-day chart history, and outage gaps."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import chart_history as ch
from .backfill import (
    backfill_forecaster_from_recorder_data,
    interpolate_short_chart_history_gaps,
    merge_chart_history_slots,
    reconstruct_chart_history_slots,
)
from .config_factory import build_tariff_config
from .const import (
    CHART_HISTORY_RETENTION_DAYS,
    DEFAULT_BOOTSTRAP_DAYS,
    DEFAULT_HISTORY_FALLBACK_DAYS,
    MAX_GAP_INTERPOLATION_SLOTS,
)
from .recorder_bridge import (
    async_fetch_recorder_backfill_data,
    async_fetch_recorder_gap_data,
    build_backfill_sensor_config,
    build_chart_backfill_config,
)

if TYPE_CHECKING:
    from .coordinator import SolixOptimizerCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_run_habit_bootstrap(
    coord: SolixOptimizerCoordinator,
    *,
    days: int = DEFAULT_BOOTSTRAP_DAYS,
    fetch_backfill_fn: Callable[..., Awaitable[Any]] = async_fetch_recorder_backfill_data,
) -> int:
    """Bootstrap 7-day habit curves from HA Recorder statistics/history (battery & PV aware)."""
    sensor_cfg = build_backfill_sensor_config(coord.hass, coord._cfg)
    end_time = dt_util.now()
    lookback_days = max(1, min(90, int(days)))
    start_time = end_time - timedelta(days=lookback_days)
    hist_start = end_time - timedelta(days=min(lookback_days, DEFAULT_HISTORY_FALLBACK_DAYS))

    fetched = await fetch_backfill_fn(
        coord.hass,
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
        forecaster=coord.forecaster,
        sensor_config=sensor_cfg,
        start_time=start_time,
        end_time=end_time,
        statistics=stats,
        state_history=state_history,
        local_tz=end_time.tzinfo,
    )
    if inserted > 0:
        coord._schedule_deferred_save()
        _LOGGER.info("Bootstrapped %d 15-min habit slots from Recorder", inserted)
    else:
        _LOGGER.debug(
            "Recorder habit backfill found no new slots to seed (existing=%d)",
            coord.forecaster.total_observations,
        )

    await coord.async_backfill_chart_history(days=CHART_HISTORY_RETENTION_DAYS)
    return inserted


async def async_run_chart_history_backfill(
    coord: SolixOptimizerCoordinator,
    *,
    days: int = CHART_HISTORY_RETENTION_DAYS,
    fetch_backfill_fn: Callable[..., Awaitable[Any]] = async_fetch_recorder_backfill_data,
) -> int:
    """Backfill missing past 7-day + Today chart history from HA Recorder (read-only)."""
    chart_cfg = build_chart_backfill_config(
        coord.hass,
        coord._cfg,
        tariff_cfg=build_tariff_config(coord._cfg),
        fallback_soc_pct=coord._read_current_soc_pct(),
        fallback_buy_price=coord._last_slot_buy_price,
        fallback_sell_price=coord._last_slot_sell_price,
    )
    now_local = dt_util.as_local(dt_util.now())
    today = now_local.date()
    lookback = max(1, min(CHART_HISTORY_RETENTION_DAYS, int(days)))
    start_time = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=lookback
    )

    fetched = await fetch_backfill_fn(
        coord.hass,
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
    backfilled = merge_chart_history_slots(coord._chart_history, backfilled_slots)
    interpolated = interpolate_short_chart_history_gaps(
        coord._chart_history,
        max_gap_slots=MAX_GAP_INTERPOLATION_SLOTS,
        local_tz=now_local.tzinfo,
    )
    total_changed = backfilled + interpolated

    marked_backfilled = False
    if history_ok and not coord._chart_history_backfilled:
        coord._chart_history_backfilled = True
        marked_backfilled = True

    if total_changed > 0:
        coord._prune_chart_history(today)
        coord._chart_history_dirty = True
        coord._schedule_deferred_save()
        coord._notify_chart_day()
        _LOGGER.info(
            "Backfilled %d 15-min chart history slots from Recorder (%d interpolated)",
            backfilled,
            interpolated,
        )
    elif marked_backfilled:
        coord._chart_history_dirty = True
        coord._schedule_deferred_save()
    return total_changed


async def async_run_chart_gap_backfill(
    coord: SolixOptimizerCoordinator,
    *,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    allow_interpolation: bool = True,
    fetch_gap_fn: Callable[..., Awaitable[Any]] = async_fetch_recorder_gap_data,
) -> int:
    """Backfill missing/offline 15-min chart gaps from high-res Recorder history.

    Queries Recorder state history and 5-minute statistics strictly bounded to
    the detected gap window. If Recorder also lacks samples for a brief outage
    (<= MAX_GAP_INTERPOLATION_SLOTS), interpolates SoC/power between adjacent
    real slots and tags slots as backfilled without touching 7-day habit baselines.
    """
    if coord._gap_backfill_running:
        return 0
    coord._gap_backfill_running = True
    try:
        now_local = dt_util.as_local(dt_util.now())
        today = now_local.date()
        gap_keys: list[str] = []
        if start_time is None or end_time is None:
            found = coord._find_pending_chart_gap()
            if found is None:
                return 0
            gap_start, gap_end, gap_keys = found
        else:
            gap_start, gap_end = start_time, end_time

        chart_cfg = build_chart_backfill_config(
            coord.hass,
            coord._cfg,
            tariff_cfg=build_tariff_config(coord._cfg),
            fallback_soc_pct=coord._read_current_soc_pct(),
            fallback_buy_price=coord._last_slot_buy_price,
            fallback_sell_price=coord._last_slot_sell_price,
        )

        backfilled = 0
        fetched = await fetch_gap_fn(
            coord.hass,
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
            backfilled = merge_chart_history_slots(coord._chart_history, reconstructed)

        interpolated = (
            interpolate_short_chart_history_gaps(
                coord._chart_history,
                max_gap_slots=MAX_GAP_INTERPOLATION_SLOTS,
                local_tz=now_local.tzinfo,
            )
            if allow_interpolation
            else 0
        )

        # Mark unresolved gap keys as checked so unrecoverable outages don't re-query every tick
        for g_key in gap_keys:
            g_day = g_key[:10]
            slot = coord._chart_history.get(g_day, {}).get(g_key)
            if ch.is_missing_chart_slot(slot):
                coord._gap_backfill_checked_keys.add(g_key)
            else:
                coord._gap_backfill_checked_keys.discard(g_key)

        total_changed = backfilled + interpolated
        if total_changed > 0:
            coord._prune_chart_history(today)
            coord._chart_history_dirty = True
            coord._schedule_deferred_save()
            coord._notify_chart_day()
            _LOGGER.info(
                "Repaired %d chart gap slots (%d from Recorder, %d interpolated)",
                total_changed,
                backfilled,
                interpolated,
            )
        return total_changed
    finally:
        coord._gap_backfill_running = False
