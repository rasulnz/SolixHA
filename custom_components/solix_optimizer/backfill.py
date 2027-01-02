"""Pure-Python Home Assistant Recorder history & statistics backfill helpers.

Reconstructs historical 15-minute gross household loads (for 28-day habit seeding)
and 7-day chart history slots from Home Assistant Long-Term Statistics (Tier 1) and
bounded Recorder state history (Tier 2 fallback for sensors lacking LTS coverage).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any

from .chart_history import build_chart_history_slot, is_missing_chart_slot
from .const import MAX_GAP_INTERPOLATION_SLOTS, PV_COUPLING_AC
from .forecaster import reconstruct_gross_load
from .price_adapter import TariffConfig, compute_effective_prices

if TYPE_CHECKING:
    from .forecaster import HabitForecaster

_SLOT_SECONDS = 900
_DEFAULT_P1_MAX_HOLD_SECONDS = 6 * 3600.0  # Don't stretch a single P1 reading across multi-day HA outages
_INVALID_STATE_VALUES = frozenset({"", "unknown", "unavailable", "none"})


@dataclass(frozen=True, slots=True)
class BackfillSensorConfig:
    """Sensor entity mapping and physics flags for Recorder load reconstruction."""

    p1_net_entity: str | None = None
    p1_import_entity: str | None = None
    p1_export_entity: str | None = None
    pv_entity: str | None = None
    battery_power_entities: tuple[str, ...] = ()
    battery_charge_entities: tuple[str, ...] = ()
    battery_discharge_entities: tuple[str, ...] = ()
    invert_battery_sign: bool = False
    pv_coupling_mode: str = PV_COUPLING_AC
    entity_units: dict[str, str | None] = field(default_factory=dict)

    @property
    def entity_ids(self) -> set[str]:
        return {
            e
            for e in (
                self.p1_net_entity,
                self.p1_import_entity,
                self.p1_export_entity,
                self.pv_entity,
                *self.battery_power_entities,
                *self.battery_charge_entities,
                *self.battery_discharge_entities,
            )
            if e
        }


def _unit_multiplier(unit: str | None) -> float:
    clean = str(unit).strip().lower() if unit else ""
    if clean == "kw":
        return 1000.0
    if clean == "mw":
        return 1_000_000.0
    return 1.0


def _parse_timestamp(raw: Any) -> float | None:
    if isinstance(raw, datetime):
        return raw.timestamp()
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.timestamp()
    return None


def _parse_sensor_value(
    raw_val: Any, unit: str | None, kind: str = "power"
) -> float | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, str) and raw_val.strip().lower() in _INVALID_STATE_VALUES:
        return None
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None

    if kind == "soc":
        return max(0.0, min(100.0, val))
    if kind == "price":
        clean_unit = str(unit).strip().lower() if unit else ""
        if "mwh" in clean_unit:
            return val / 1000.0
        if "ct" in clean_unit or "cent" in clean_unit or clean_unit.startswith("c/"):
            return val / 100.0
        if abs(val) > 5.0:
            return val / 1000.0
        return val
    return val * _unit_multiplier(unit)


def _parse_watts(raw_val: Any, unit: str | None) -> float | None:
    return _parse_sensor_value(raw_val, unit, kind="power")


def entities_needing_state_history_fallback(
    stat_ids: Iterable[str],
    statistics: Mapping[str, Sequence[Mapping[str, Any]]],
    coverage_start: datetime,
    tolerance_seconds: float = 7200.0,
) -> list[str]:
    """Return entities with missing or incomplete Long-Term Statistics coverage.

    Triggers bounded state-history fallback if an entity has no LTS rows at all
    or if its earliest LTS timestamp starts more than `tolerance_seconds` after
    `coverage_start` (e.g., LTS only started yesterday evening while raw Recorder
    state history covers earlier days).
    """
    threshold = coverage_start.timestamp() + float(tolerance_seconds)
    missing: list[str] = []
    for ent_id in sorted(set(stat_ids)):
        rows = statistics.get(ent_id)
        if not rows:
            missing.append(ent_id)
            continue
        earliest: float | None = None
        for row in rows:
            ts = _parse_timestamp(row.get("start"))
            if ts is not None and (earliest is None or ts < earliest):
                earliest = ts
        if earliest is None or earliest > threshold:
            missing.append(ent_id)
    return missing


def _accumulate_segment(
    weighted: dict[int, dict[str, list[float]]],
    ent_id: str,
    val_w: float,
    seg_start: float,
    seg_end: float,
    window_start: float,
    window_end: float,
) -> None:
    """Accumulate time-weighted sensor watts into completed 15-minute UTC slots."""
    clamped_start = max(seg_start, window_start)
    clamped_end = min(seg_end, window_end)
    if clamped_end <= clamped_start:
        return

    slot_epoch = (int(clamped_start) // _SLOT_SECONDS) * _SLOT_SECONDS
    while slot_epoch < clamped_end:
        slot_end = float(slot_epoch + _SLOT_SECONDS)
        if slot_end <= window_end:
            overlap = min(clamped_end, slot_end) - max(clamped_start, float(slot_epoch))
            if overlap > 0.0:
                slot_bucket = weighted.setdefault(slot_epoch, {})
                acc = slot_bucket.get(ent_id)
                if acc is None:
                    slot_bucket[ent_id] = [val_w * overlap, overlap]
                else:
                    acc[0] += val_w * overlap
                    acc[1] += overlap
        slot_epoch += _SLOT_SECONDS


def _finalize_weighted_buckets(
    weighted: dict[int, dict[str, list[float]]],
) -> dict[int, dict[str, float]]:
    result: dict[int, dict[str, float]] = {}
    for slot_epoch, ent_map in weighted.items():
        slot_means = {
            ent_id: acc[0] / acc[1]
            for ent_id, acc in ent_map.items()
            if acc[1] > 0.0
        }
        if slot_means:
            result[slot_epoch] = slot_means
    return result


def bucket_statistics_to_15m(
    statistics: Mapping[str, Sequence[Mapping[str, Any]]],
    entity_units: Mapping[str, str | None],
    start_time: datetime,
    end_time: datetime,
    *,
    entity_kinds: Mapping[str, str] | None = None,
) -> dict[int, dict[str, float]]:
    """Convert HA Recorder statistics rows (hourly or 5-min) into 15-minute slot means."""
    window_start = start_time.timestamp()
    window_end = end_time.timestamp()
    if window_end <= window_start:
        return {}

    weighted: dict[int, dict[str, list[float]]] = {}
    for ent_id, rows in statistics.items():
        unit = entity_units.get(ent_id)
        kind = entity_kinds.get(ent_id, "power") if entity_kinds else "power"
        for row in rows:
            val = _parse_sensor_value(row.get("mean"), unit, kind=kind)
            start_ts = _parse_timestamp(row.get("start"))
            if val is None or start_ts is None:
                continue
            end_ts = _parse_timestamp(row.get("end"))
            if end_ts is None or end_ts <= start_ts:
                end_ts = start_ts + 3600.0
            _accumulate_segment(
                weighted,
                ent_id,
                val,
                start_ts,
                end_ts,
                window_start,
                window_end,
            )

    return _finalize_weighted_buckets(weighted)


def _extract_state_event(
    item: Any, fallback_unit: str | None, kind: str = "power"
) -> tuple[float, float | None] | None:
    """Extract (timestamp, value_or_None) from an HA State/LazyState object or dict."""
    if isinstance(item, Mapping):
        raw_state = item.get("state") if "state" in item else item.get("s")
        raw_ts = (
            item.get("last_updated")
            or item.get("last_changed")
            or item.get("lu")
            or item.get("lc")
        )
        attrs = item.get("attributes") or item.get("a")
        unit = (
            attrs.get("unit_of_measurement")
            if isinstance(attrs, Mapping) and attrs.get("unit_of_measurement")
            else fallback_unit
        )
    else:
        raw_state = getattr(item, "state", None)
        raw_ts = getattr(item, "last_updated", None) or getattr(item, "last_changed", None)
        attrs = getattr(item, "attributes", None)
        unit = (
            attrs.get("unit_of_measurement")
            if isinstance(attrs, Mapping) and attrs.get("unit_of_measurement")
            else fallback_unit
        )

    ts = _parse_timestamp(raw_ts)
    if ts is None:
        return None
    return ts, _parse_sensor_value(raw_state, unit, kind=kind)


def bucket_state_history_to_15m(
    state_history: Mapping[str, Sequence[Any]],
    entity_units: Mapping[str, str | None],
    start_time: datetime,
    end_time: datetime,
    *,
    entity_kinds: Mapping[str, str] | None = None,
    entity_max_hold_seconds: Mapping[str, float] | None = None,
) -> dict[int, dict[str, float]]:
    """Convert HA Recorder state history events into time-weighted 15-minute slot means.

    When `entity_max_hold_seconds` specifies a cap for an entity (e.g., 6h for P1 meters),
    a single stale state is never stretched across multi-day Home Assistant outages.
    """
    window_start = start_time.timestamp()
    window_end = end_time.timestamp()
    if window_end <= window_start:
        return {}

    weighted: dict[int, dict[str, list[float]]] = {}
    for ent_id, states in state_history.items():
        fallback_unit = entity_units.get(ent_id)
        kind = entity_kinds.get(ent_id, "power") if entity_kinds else "power"
        max_hold = entity_max_hold_seconds.get(ent_id) if entity_max_hold_seconds else None
        events: list[tuple[float, float | None]] = []
        for item in states:
            parsed = _extract_state_event(item, fallback_unit, kind=kind)
            if parsed is not None:
                events.append(parsed)
        if not events:
            continue

        events.sort(key=lambda ev: ev[0])
        for idx, (ev_ts, val) in enumerate(events):
            if val is None:
                continue
            next_ts = events[idx + 1][0] if idx + 1 < len(events) else window_end
            if max_hold is not None and max_hold > 0.0:
                next_ts = min(next_ts, ev_ts + max_hold)
            if next_ts <= ev_ts:
                continue
            _accumulate_segment(
                weighted,
                ent_id,
                val,
                ev_ts,
                next_ts,
                window_start,
                window_end,
            )

    return _finalize_weighted_buckets(weighted)


def _merge_bucketed_sources(
    *,
    sensors: BackfillSensorConfig,
    units: Mapping[str, str | None],
    start_time: datetime,
    end_time: datetime,
    statistics: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    state_history: Mapping[str, Sequence[Any]] | None,
    entity_kinds: Mapping[str, str] | None = None,
) -> dict[int, dict[str, float]]:
    """Merge Tier 1 LTS buckets with Tier 2 state-history buckets (with P1 hold caps)."""
    merged: dict[int, dict[str, float]] = {}
    if statistics:
        merged = bucket_statistics_to_15m(
            statistics, units, start_time, end_time, entity_kinds=entity_kinds
        )
    if state_history:
        p1_hold_caps = {
            e: _DEFAULT_P1_MAX_HOLD_SECONDS
            for e in (
                sensors.p1_net_entity,
                sensors.p1_import_entity,
                sensors.p1_export_entity,
            )
            if e
        }
        hist_slots = bucket_state_history_to_15m(
            state_history,
            units,
            start_time,
            end_time,
            entity_kinds=entity_kinds,
            entity_max_hold_seconds=p1_hold_caps,
        )
        for slot_epoch, ent_map in hist_slots.items():
            merged.setdefault(slot_epoch, {}).update(ent_map)
    return merged


def _slots_with_recorder_activity(
    *,
    sensors: BackfillSensorConfig,
    units: Mapping[str, str | None],
    start_time: datetime,
    end_time: datetime,
    statistics: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    state_history: Mapping[str, Sequence[Any]] | None,
    entity_kinds: Mapping[str, str] | None = None,
) -> set[int]:
    """Return 15-min UTC slot epochs with actual Recorder samples for P1 or battery sensors.

    Prevents stale pre-outage state-history readings (e.g. from ``include_start_time_state``)
    from being stretched across intervals where Home Assistant itself was offline.
    """
    activity_entities = {
        e
        for e in (
            sensors.p1_net_entity,
            sensors.p1_import_entity,
            sensors.p1_export_entity,
            *sensors.battery_power_entities,
            *sensors.battery_charge_entities,
            *sensors.battery_discharge_entities,
        )
        if e
    }
    if not activity_entities:
        return set()

    window_start = start_time.timestamp()
    window_end = end_time.timestamp()
    active_epochs: set[int] = set()

    if statistics:
        for ent_id in activity_entities:
            rows = statistics.get(ent_id)
            if not rows:
                continue
            unit = units.get(ent_id)
            kind = entity_kinds.get(ent_id, "power") if entity_kinds else "power"
            for row in rows:
                val = _parse_sensor_value(row.get("mean"), unit, kind=kind)
                start_ts = _parse_timestamp(row.get("start"))
                if val is None or start_ts is None:
                    continue
                end_ts = _parse_timestamp(row.get("end"))
                if end_ts is None or end_ts <= start_ts:
                    end_ts = start_ts + 3600.0
                clamped_start = max(start_ts, window_start)
                clamped_end = min(end_ts, window_end)
                if clamped_end <= clamped_start:
                    continue
                slot_epoch = (int(clamped_start) // _SLOT_SECONDS) * _SLOT_SECONDS
                while slot_epoch < clamped_end:
                    if float(slot_epoch + _SLOT_SECONDS) <= window_end:
                        active_epochs.add(slot_epoch)
                    slot_epoch += _SLOT_SECONDS

    if state_history:
        for ent_id in activity_entities:
            states = state_history.get(ent_id)
            if not states:
                continue
            unit = units.get(ent_id)
            kind = entity_kinds.get(ent_id, "power") if entity_kinds else "power"
            for item in states:
                parsed = _extract_state_event(item, unit, kind=kind)
                if parsed is None:
                    continue
                ev_ts, val = parsed
                if val is None:
                    continue
                if window_start <= ev_ts < window_end:
                    slot_epoch = (int(ev_ts) // _SLOT_SECONDS) * _SLOT_SECONDS
                    if float(slot_epoch + _SLOT_SECONDS) <= window_end:
                        active_epochs.add(slot_epoch)

    return active_epochs


def _reconstruct_row_breakdown(
    row_map: Mapping[str, float],
    sensors: BackfillSensorConfig,
    *,
    strict_sensors: bool = False,
):
    """Extract P1/PV/battery values from a bucketed row and reconstruct gross household load.

    When ``strict_sensors`` is True, configured P1 split sensors and battery power
    sensors must be present in ``row_map`` instead of defaulting missing sensors to 0 W.
    """
    p1_net_ent = sensors.p1_net_entity
    p1_imp_ent = sensors.p1_import_entity
    p1_exp_ent = sensors.p1_export_entity

    if p1_net_ent and p1_net_ent in row_map:
        p1_net = row_map[p1_net_ent]
    elif (p1_imp_ent and p1_imp_ent in row_map) or (
        p1_exp_ent and p1_exp_ent in row_map
    ):
        if strict_sensors and (
            (p1_imp_ent and p1_imp_ent not in row_map)
            or (p1_exp_ent and p1_exp_ent not in row_map)
        ):
            return None
        p1_net = row_map.get(p1_imp_ent or "", 0.0) - row_map.get(p1_exp_ent or "", 0.0)
    else:
        return None

    if strict_sensors:
        if sensors.battery_power_entities:
            if any(e not in row_map for e in sensors.battery_power_entities):
                return None
        else:
            if sensors.battery_charge_entities and any(
                e not in row_map for e in sensors.battery_charge_entities
            ):
                return None
            if sensors.battery_discharge_entities and any(
                e not in row_map for e in sensors.battery_discharge_entities
            ):
                return None

    pv_w = row_map.get(sensors.pv_entity, 0.0) if sensors.pv_entity else 0.0
    batt_signed = (
        sum(row_map.get(e, 0.0) for e in sensors.battery_power_entities)
        if sensors.battery_power_entities
        else None
    )
    batt_ch = sum(row_map.get(e, 0.0) for e in sensors.battery_charge_entities)
    batt_dis = sum(row_map.get(e, 0.0) for e in sensors.battery_discharge_entities)

    return reconstruct_gross_load(
        p1_net_w=p1_net,
        pv_w=pv_w,
        battery_signed_w=batt_signed,
        battery_charge_w=batt_ch,
        battery_discharge_w=batt_dis,
        invert_battery_sign=sensors.invert_battery_sign,
        pv_coupling_mode=sensors.pv_coupling_mode,
    )


def reconstruct_backfill_samples(
    sensor_config: BackfillSensorConfig,
    start_time: datetime,
    end_time: datetime,
    *,
    statistics: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    state_history: Mapping[str, Sequence[Any]] | None = None,
    local_tz: tzinfo | None = None,
) -> list[tuple[datetime, float]]:
    """Reconstruct chronological (local_slot_dt, gross_load_w) samples from Recorder data."""
    merged = _merge_bucketed_sources(
        sensors=sensor_config,
        units=sensor_config.entity_units,
        start_time=start_time,
        end_time=end_time,
        statistics=statistics,
        state_history=state_history,
    )
    if not merged:
        return []

    tz = local_tz or end_time.tzinfo or UTC
    samples: list[tuple[datetime, float]] = []
    for slot_epoch in sorted(merged.keys()):
        bd = _reconstruct_row_breakdown(merged[slot_epoch], sensor_config)
        if bd is None:
            continue
        slot_dt = datetime.fromtimestamp(slot_epoch, tz=UTC).astimezone(tz)
        samples.append((slot_dt, bd.reconstructed_load_w))

    return samples


def backfill_forecaster_from_recorder_data(
    forecaster: HabitForecaster,
    sensor_config: BackfillSensorConfig,
    start_time: datetime,
    end_time: datetime,
    *,
    statistics: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    state_history: Mapping[str, Sequence[Any]] | None = None,
    local_tz: tzinfo | None = None,
) -> int:
    """Reconstruct historical gross household loads and idempotently seed `forecaster`."""
    samples = reconstruct_backfill_samples(
        sensor_config=sensor_config,
        start_time=start_time,
        end_time=end_time,
        statistics=statistics,
        state_history=state_history,
        local_tz=local_tz,
    )
    if not samples:
        return 0
    return forecaster.seed_from_backfill(samples)


@dataclass(frozen=True, slots=True)
class ChartHistoryBackfillConfig:
    """Sensor mapping, tariff rules, and fallbacks for 7-day chart history backfill."""

    sensors: BackfillSensorConfig
    battery_soc_entities: tuple[str, ...] = ()
    price_buy_entity: str | None = None
    price_sell_entity: str | None = None
    tariff: TariffConfig = field(default_factory=TariffConfig)
    fallback_soc_pct: float = 50.0
    fallback_buy_price: float = 0.0
    fallback_sell_price: float = 0.0
    extra_entity_units: dict[str, str | None] = field(default_factory=dict)

    @property
    def entity_ids(self) -> set[str]:
        return self.sensors.entity_ids | {
            e
            for e in (
                *self.battery_soc_entities,
                self.price_buy_entity,
                self.price_sell_entity,
            )
            if e
        }

    @property
    def entity_units(self) -> dict[str, str | None]:
        units = dict(self.sensors.entity_units)
        units.update(self.extra_entity_units)
        return units

    @property
    def entity_kinds(self) -> dict[str, str]:
        kinds: dict[str, str] = {ent: "power" for ent in self.sensors.entity_ids}
        for ent in self.battery_soc_entities:
            if ent:
                kinds[ent] = "soc"
        for ent in (self.price_buy_entity, self.price_sell_entity):
            if ent:
                kinds[ent] = "price"
        return kinds


def reconstruct_chart_history_slots(
    config: ChartHistoryBackfillConfig,
    start_time: datetime,
    end_time: datetime,
    *,
    statistics: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    state_history: Mapping[str, Sequence[Any]] | None = None,
    local_tz: tzinfo | None = None,
    strict_sensors: bool = False,
    require_in_slot_activity: bool = False,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Reconstruct 15-minute chart history slots grouped by local calendar day."""
    merged = _merge_bucketed_sources(
        sensors=config.sensors,
        units=config.entity_units,
        start_time=start_time,
        end_time=end_time,
        statistics=statistics,
        state_history=state_history,
        entity_kinds=config.entity_kinds,
    )
    if not merged:
        return {}

    active_epochs: set[int] | None = None
    if require_in_slot_activity:
        active_epochs = _slots_with_recorder_activity(
            sensors=config.sensors,
            units=config.entity_units,
            start_time=start_time,
            end_time=end_time,
            statistics=statistics,
            state_history=state_history,
            entity_kinds=config.entity_kinds,
        )
        if not active_epochs:
            return {}

    tz = local_tz or end_time.tzinfo or UTC
    soc_ents = config.battery_soc_entities
    price_buy_ent = config.price_buy_entity
    price_sell_ent = config.price_sell_entity

    by_day: dict[str, dict[str, dict[str, Any]]] = {}
    for slot_epoch in sorted(merged.keys()):
        if active_epochs is not None and slot_epoch not in active_epochs:
            continue
        row_map = merged[slot_epoch]
        bd = _reconstruct_row_breakdown(
            row_map, config.sensors, strict_sensors=strict_sensors
        )
        if bd is None:
            continue

        soc_vals = [row_map[e] for e in soc_ents if e in row_map]
        soc_pct = (sum(soc_vals) / len(soc_vals)) if soc_vals else config.fallback_soc_pct

        raw_buy = row_map.get(price_buy_ent) if price_buy_ent else None
        raw_sell = row_map.get(price_sell_ent) if price_sell_ent else None
        if raw_buy is not None:
            buy_p, sell_p = compute_effective_prices(raw_buy, raw_sell, config.tariff)
        else:
            buy_p, sell_p = config.fallback_buy_price, config.fallback_sell_price

        slot_dt = datetime.fromtimestamp(slot_epoch, tz=UTC).astimezone(tz)
        day_str = slot_dt.date().isoformat()
        key = slot_dt.isoformat()
        slot_dict = build_chart_history_slot(
            slot_start_iso=key,
            breakdown=bd,
            soc_pct=soc_pct,
            buy_price=buy_p,
            sell_price=sell_p,
        )
        slot_dict["source"] = "backfill"
        slot_dict["backfilled"] = True
        by_day.setdefault(day_str, {})[key] = slot_dict

    return by_day


def _is_protected_live_chart_slot(slot: Mapping[str, Any] | None) -> bool:
    """Return True if an existing chart slot is live SolixFlow telemetry that must not be overwritten."""
    if slot is None:
        return False
    if is_missing_chart_slot(slot):
        return False
    source = slot.get("source")
    if source == "live":
        return True
    if source in ("backfill", "interpolated"):
        return False
    # Legacy persisted slots (prior to `source` tagging): preserve slots with real telemetry
    # while allowing backfill to replace all-zero idle price placeholders.
    return bool(
        slot.get("action") != "idle"
        or slot.get("solar_curtailed")
        or (slot.get("grid_import_w") or 0) != 0
        or (slot.get("solar_charge_w") or 0) != 0
        or (slot.get("grid_charge_w") or 0) != 0
        or (slot.get("self_consumption_w") or 0) != 0
        or (slot.get("export_w") or 0) != 0
    )


def merge_chart_history_slots(
    existing_history: dict[str, dict[str, dict[str, Any]]],
    backfilled_history: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> int:
    """Idempotently merge Recorder-backfilled chart slots into `existing_history`.

    Precedence: ``live`` > ``backfill`` > ``interpolated`` > ``missing``/``placeholder``.
    Never overwrites live SolixFlow telemetry. Replaces price-only placeholders while
    preserving their exact Nord Pool buy/sell prices, and skips identical existing
    backfill slots so repeated runs return 0 and avoid unnecessary storage writes.
    """
    changed = 0
    for day_str, slots_map in backfilled_history.items():
        day_map = existing_history.setdefault(day_str, {})
        for key, new_slot in slots_map.items():
            existing = day_map.get(key)
            if _is_protected_live_chart_slot(existing):
                continue
            candidate = dict(new_slot)
            if existing is not None:
                # Never downgrade a Recorder backfill slot to an interpolated estimate
                if (
                    existing.get("source") == "backfill"
                    and candidate.get("source") == "interpolated"
                ):
                    continue
                if (
                    is_missing_chart_slot(existing) or not candidate.get("buy_price")
                ) and existing.get("buy_price"):
                    candidate["buy_price"] = existing["buy_price"]
                if (
                    is_missing_chart_slot(existing) or not candidate.get("sell_price")
                ) and existing.get("sell_price"):
                    candidate["sell_price"] = existing["sell_price"]
                if existing == candidate:
                    continue
            day_map[key] = candidate
            changed += 1
    return changed


def _lerp(a: Any, b: Any, alpha: float) -> float:
    val_a = float(a or 0.0)
    val_b = float(b or 0.0)
    return val_a + (val_b - val_a) * alpha


def interpolate_short_chart_history_gaps(
    chart_history: dict[str, dict[str, dict[str, Any]]],
    *,
    max_gap_slots: int = MAX_GAP_INTERPOLATION_SLOTS,
    local_tz: tzinfo | None = None,
) -> int:
    """Interpolate short outages (<= ``max_gap_slots``) bounded by real telemetry slots.

    Used as a fallback when Recorder also lacks samples for a brief Home Assistant outage.
    Every interpolated slot is tagged with ``source="interpolated"``, ``backfilled=True``,
    and ``interpolated=True`` so habit baselines can exclude it and real Recorder backfill
    can still upgrade it if history arrives later.
    """
    if max_gap_slots < 1:
        return 0

    anchors: dict[int, tuple[datetime, Mapping[str, Any]]] = {}
    existing_by_epoch: dict[int, Mapping[str, Any]] = {}
    inferred_tz: tzinfo | None = local_tz

    for day_map in chart_history.values():
        for key, slot in day_map.items():
            raw_start = slot.get("start") or key
            try:
                slot_dt = datetime.fromisoformat(str(raw_start))
            except ValueError:
                continue
            if inferred_tz is None and slot_dt.tzinfo is not None:
                inferred_tz = slot_dt.tzinfo
            epoch = (int(slot_dt.timestamp()) // _SLOT_SECONDS) * _SLOT_SECONDS
            existing_by_epoch[epoch] = slot
            if is_missing_chart_slot(slot) or slot.get("source") == "interpolated":
                continue
            anchors[epoch] = (slot_dt, slot)

    if len(anchors) < 2:
        return 0

    tz = inferred_tz or UTC
    ordered_epochs = sorted(anchors.keys())
    interpolated = 0

    for idx in range(len(ordered_epochs) - 1):
        epoch_a = ordered_epochs[idx]
        epoch_b = ordered_epochs[idx + 1]
        gap_slots = (epoch_b - epoch_a) // _SLOT_SECONDS - 1
        if gap_slots < 1 or gap_slots > max_gap_slots:
            continue

        _, slot_a = anchors[epoch_a]
        _, slot_b = anchors[epoch_b]
        soc_a = slot_a.get("soc_pct")
        if soc_a is None:
            soc_a = slot_a.get("soc_start_pct")
        soc_b = slot_b.get("soc_start_pct")
        if soc_b is None:
            soc_b = slot_b.get("soc_pct")
        prev_soc = float(soc_a) if soc_a is not None else 50.0
        next_soc = float(soc_b) if soc_b is not None else prev_soc

        for step in range(1, gap_slots + 1):
            target_epoch = epoch_a + step * _SLOT_SECONDS
            existing = existing_by_epoch.get(target_epoch)
            if (
                existing is not None
                and not is_missing_chart_slot(existing)
                and existing.get("source") != "interpolated"
            ):
                continue

            alpha = step / float(gap_slots + 1)
            soc_r = round(max(0.0, min(100.0, prev_soc + (next_soc - prev_soc) * alpha)), 1)

            solar_w = round(
                max(
                    0.0,
                    _lerp(
                        slot_a.get("solar_w", slot_a.get("solar_charge_w")),
                        slot_b.get("solar_w", slot_b.get("solar_charge_w")),
                        alpha,
                    ),
                )
            )
            solar_ch = round(max(0.0, _lerp(slot_a.get("solar_charge_w"), slot_b.get("solar_charge_w"), alpha)))
            grid_ch = round(max(0.0, _lerp(slot_a.get("grid_charge_w"), slot_b.get("grid_charge_w"), alpha)))
            self_cons = round(min(0.0, _lerp(slot_a.get("self_consumption_w"), slot_b.get("self_consumption_w"), alpha)))
            export_w = round(min(0.0, _lerp(slot_a.get("export_w"), slot_b.get("export_w"), alpha)))
            grid_exp = round(
                min(
                    0.0,
                    _lerp(
                        slot_a.get("grid_export_w", slot_a.get("export_w")),
                        slot_b.get("grid_export_w", slot_b.get("export_w")),
                        alpha,
                    ),
                )
            )
            grid_imp = round(max(0.0, _lerp(slot_a.get("grid_import_w"), slot_b.get("grid_import_w"), alpha)))

            total_ch = solar_ch + grid_ch
            total_dis = abs(self_cons) + abs(export_w)
            if total_ch >= total_dis and total_ch >= 5:
                action = "charge"
                self_cons = 0
                export_w = 0
                target_w = total_ch
            elif abs(export_w) >= 5:
                action = "discharge_export"
                solar_ch = 0
                grid_ch = 0
                target_w = -total_dis
            elif total_dis >= 5:
                action = "self_consumption"
                solar_ch = 0
                grid_ch = 0
                target_w = -total_dis
            else:
                action = "idle"
                solar_ch = 0
                grid_ch = 0
                self_cons = 0
                export_w = 0
                target_w = 0

            if existing is not None and existing.get("buy_price") is not None:
                buy_p = float(existing["buy_price"])
            else:
                buy_p = _lerp(slot_a.get("buy_price"), slot_b.get("buy_price"), alpha)
            if existing is not None and existing.get("sell_price") is not None:
                sell_p = float(existing["sell_price"])
            else:
                sell_p = _lerp(slot_a.get("sell_price"), slot_b.get("sell_price"), alpha)

            slot_dt = datetime.fromtimestamp(target_epoch, tz=UTC).astimezone(tz)
            day_str = slot_dt.date().isoformat()
            key = slot_dt.isoformat()
            candidate: dict[str, Any] = {
                "start": key,
                "action": action,
                "solar_w": solar_w,
                "charge_w": solar_ch + grid_ch,
                "solar_charge_w": solar_ch,
                "grid_charge_w": grid_ch,
                "self_consumption_w": self_cons,
                "export_w": export_w,
                "grid_export_w": min(grid_exp, export_w),
                "grid_import_w": grid_imp,
                "target_w": target_w,
                "soc_start_pct": soc_r,
                "soc_pct": soc_r,
                "buy_price": round(buy_p, 5),
                "sell_price": round(sell_p, 5),
                "source": "interpolated",
                "backfilled": True,
                "interpolated": True,
            }
            day_map = chart_history.setdefault(day_str, {})
            if day_map.get(key) != candidate:
                day_map[key] = candidate
                interpolated += 1

    return interpolated
