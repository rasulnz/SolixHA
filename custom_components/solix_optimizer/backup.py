"""Versioned JSON backup and restore for SolixFlow habits and euro savings history."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .const import BACKUP_SCHEMA_VERSION, DOMAIN
from .forecaster import HabitForecaster
from .savings import SavingsTracker


def create_backup_payload(
    forecaster: HabitForecaster,
    savings: SavingsTracker,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bundle learned 7-day habit profiles and euro savings history into a portable dict."""
    return {
        "domain": DOMAIN,
        "schema_version": BACKUP_SCHEMA_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "metadata": metadata or {},
        "habits": forecaster.to_dict(),
        "savings": savings.to_dict(),
    }


def validate_and_restore_backup(
    payload: dict[str, Any],
    forecaster: HabitForecaster,
    savings: SavingsTracker,
) -> dict[str, int]:
    """Validate a backup payload and atomically restore habits and savings.

    Also supports Home Assistant Diagnostics downloads where the backup sits under
    payload["data"]["backup"].
    """
    if not isinstance(payload, dict):
        raise ValueError("Backup payload must be a JSON object")

    # Unwrap HA Diagnostics wrapper if user uploads a Diagnostics download directly
    if "data" in payload and isinstance(payload["data"], dict) and "backup" in payload["data"]:
        payload = payload["data"]["backup"]

    version = payload.get("schema_version")
    if version != BACKUP_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported backup schema_version={version!r} (expected {BACKUP_SCHEMA_VERSION})"
        )

    habits_data = payload.get("habits")
    savings_data = payload.get("savings")
    if not isinstance(habits_data, dict) or not isinstance(savings_data, dict):
        raise ValueError("Backup payload must contain 'habits' and 'savings' objects")

    # Validate into temporary instances first so restore is atomic on error
    tmp_forecaster = HabitForecaster(habit_window_weeks=forecaster.habit_window_weeks)
    tmp_forecaster.load_dict(habits_data)

    tmp_savings = SavingsTracker()
    tmp_savings.load_dict(savings_data)

    # Commit validated state
    forecaster.load_dict(habits_data)
    savings.load_dict(savings_data)

    return {
        "habit_observations": forecaster.total_observations,
        "savings_days": len(savings.to_dict().get("daily", {})),
    }


def write_backup_file(path: Path, payload: dict[str, Any]) -> Path:
    """Write formatted JSON backup to disk atomically (called via HA executor)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    return path


def read_backup_file(path: Path) -> dict[str, Any]:
    """Read and parse JSON backup file from disk (called via HA executor)."""
    if not path.exists():
        raise FileNotFoundError(f"Backup file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Backup file must contain a JSON object")
    return data
