"""SD-card-safe deferred `.storage/` persistence, reinstall recovery, and backup/restore.

Why this module exists:
- SolixFlow runs primarily on Raspberry Pi 4 / Home Assistant OS (SD card).
- Habit curves, Euro Savings, and 7-day chart history are kept in RAM and flushed
  to `/config/.storage/` ONLY via single-shot 3-hour `Store.async_delay_save`
  (`STORAGE_SAVE_DELAY_SECONDS = 10800`) plus a dirty-only flush on HA shutdown.
- If a user deletes and reinstalls SolixFlow (generating a new `entry_id`), startup
  automatically scans `/config/.storage/` for the newest prior SolixFlow store file
  and recovers habits, savings, and chart history seamlessly.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .backup import (
    create_backup_payload,
    read_backup_file,
    validate_and_restore_backup,
    write_backup_file,
)
from .const import (
    DEFAULT_BACKUP_FILENAME,
    STORAGE_KEY_CHART_HISTORY,
    STORAGE_KEY_HABITS,
    STORAGE_KEY_SAVINGS,
    STORAGE_SAVE_DELAY_SECONDS,
)
from .recorder_bridge import find_latest_legacy_store_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import SolixOptimizerCoordinator

_LOGGER = logging.getLogger(__name__)


async def _async_load_store_or_recover(
    coord: SolixOptimizerCoordinator,
    store: Store[dict[str, Any]],
    key_prefix: str,
) -> tuple[dict[str, Any] | None, bool]:
    """Load current entry's store, or auto-recover newest prior install's store if empty."""
    data = await store.async_load()
    if isinstance(data, dict):
        return data, False
    if hasattr(coord.hass, "async_add_executor_job"):
        recovered = await coord.hass.async_add_executor_job(
            find_latest_legacy_store_data, coord.hass, key_prefix, coord.entry.entry_id
        )
        if isinstance(recovered, dict):
            return recovered, True
    return None, False


async def async_load_all_stores(coord: SolixOptimizerCoordinator) -> None:
    """Load persisted habits, savings, and 7-day chart history (recovering on reinstall)."""
    recovered_any = False

    habits_data, habits_recovered = await _async_load_store_or_recover(
        coord, coord._habit_store, STORAGE_KEY_HABITS
    )
    if isinstance(habits_data, dict):
        try:
            coord.forecaster.load_dict(habits_data)
            if habits_recovered:
                coord.forecaster._dirty = True
                recovered_any = True
        except ValueError as err:
            _LOGGER.warning("Ignoring corrupt habit store: %s", err)

    savings_data, savings_recovered = await _async_load_store_or_recover(
        coord, coord._savings_store, STORAGE_KEY_SAVINGS
    )
    if isinstance(savings_data, dict):
        try:
            coord.savings.load_dict(savings_data)
            if savings_recovered:
                coord.savings._dirty = True
                recovered_any = True
        except ValueError as err:
            _LOGGER.warning("Ignoring corrupt savings store: %s", err)

    today = dt_util.as_local(dt_util.now()).date()
    history_data, history_recovered = await _async_load_store_or_recover(
        coord, coord._history_store, STORAGE_KEY_CHART_HISTORY
    )
    if isinstance(history_data, dict):
        coord._load_chart_history_dict(history_data, today)
        if history_recovered:
            coord._chart_history_dirty = True
            recovered_any = True

    coord._sync_day_flags_from_stores(today)
    if recovered_any:
        if habits_recovered:
            coord.forecaster._dirty = True
        if history_recovered:
            coord._chart_history_dirty = True
        schedule_deferred_save(coord)


def schedule_deferred_save(coord: SolixOptimizerCoordinator) -> None:
    """Schedule a single 3-hour deferred `.storage/` write per dirty store (SD-card friendly)."""
    if coord.forecaster.is_dirty and not coord._habit_save_pending:
        coord._habit_save_pending = True

        def _dump_habits() -> dict[str, Any]:
            coord._habit_save_pending = False
            coord.forecaster.mark_saved()
            return coord.forecaster.to_dict()

        coord._habit_store.async_delay_save(_dump_habits, STORAGE_SAVE_DELAY_SECONDS)

    if coord.savings.is_dirty and not coord._savings_save_pending:
        coord._savings_save_pending = True

        def _dump_savings() -> dict[str, Any]:
            coord._savings_save_pending = False
            coord.savings.mark_saved()
            return coord.savings.to_dict()

        coord._savings_store.async_delay_save(_dump_savings, STORAGE_SAVE_DELAY_SECONDS)

    if coord._chart_history_dirty and not coord._history_save_pending:
        coord._history_save_pending = True

        def _dump_history() -> dict[str, Any]:
            coord._history_save_pending = False
            coord._chart_history_dirty = False
            return coord._export_chart_history_dict()

        coord._history_store.async_delay_save(_dump_history, STORAGE_SAVE_DELAY_SECONDS)


async def async_flush_stores_now(
    coord: SolixOptimizerCoordinator, *, force: bool = False
) -> None:
    """Flush dirty stores immediately (used ONLY on HA shutdown or explicit backup restore)."""
    if force or coord.forecaster.is_dirty:
        coord._habit_save_pending = False
        await coord._habit_store.async_save(coord.forecaster.to_dict())
        coord.forecaster.mark_saved()
    if force or coord.savings.is_dirty:
        coord._savings_save_pending = False
        await coord._savings_store.async_save(coord.savings.to_dict())
        coord.savings.mark_saved()
    if force or coord._chart_history_dirty:
        coord._history_save_pending = False
        await coord._history_store.async_save(coord._export_chart_history_dict())
        coord._chart_history_dirty = False


def build_backup_dict(coord: SolixOptimizerCoordinator) -> dict[str, Any]:
    """Create a portable JSON-serializable backup of habits and multi-period euro savings."""
    return create_backup_payload(
        coord.forecaster,
        coord.savings,
        metadata={
            "entry_id": coord.entry.entry_id,
            "capacity_kwh": coord.battery.capacity_kwh,
            "connection_groups": coord.battery.connection_groups,
        },
    )


def resolve_config_backup_path(
    hass: HomeAssistant, raw_path: str | None, action: str
) -> Path:
    """Resolve and jail a backup path strictly inside Home Assistant's `/config/` directory."""
    cfg_root = Path(hass.config.config_dir).resolve()
    resolved = Path(
        raw_path if raw_path else hass.config.path(DEFAULT_BACKUP_FILENAME)
    ).resolve()
    if not resolved.is_relative_to(cfg_root):
        raise ValueError(
            f"{action} backup path must stay inside the Home Assistant /config/ directory"
        )
    return resolved


async def async_export_backup(
    coord: SolixOptimizerCoordinator, filename: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Write a portable JSON backup file inside `/config/` and return `(path, payload)`."""
    payload = build_backup_dict(coord)
    target_path = resolve_config_backup_path(
        coord.hass,
        coord.hass.config.path(filename or DEFAULT_BACKUP_FILENAME),
        "Export",
    )
    await coord.hass.async_add_executor_job(write_backup_file, target_path, payload)
    return str(target_path), payload


async def async_restore_backup(
    coord: SolixOptimizerCoordinator,
    *,
    file_path: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Validate and restore habits + euro savings from an uploaded payload or `/config/` file."""
    if payload is None:
        path_obj = resolve_config_backup_path(coord.hass, file_path, "Restore")
        payload = await coord.hass.async_add_executor_job(read_backup_file, path_obj)

    stats = validate_and_restore_backup(payload, coord.forecaster, coord.savings)
    today = dt_util.as_local(dt_util.now()).date()
    coord._chart_day_flags = coord.forecaster.get_all_day_flags()
    coord._prune_chart_history(today)
    coord._chart_history_dirty = True
    coord._notify_chart_day()
    await async_flush_stores_now(coord, force=True)
    await coord.async_request_refresh()
    return stats
