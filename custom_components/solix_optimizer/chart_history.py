"""Pure-Python 7-day chart history, day-browser navigation, and day-flag helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .const import CHART_HISTORY_BACKFILL_VERSION, CHART_HISTORY_RETENTION_DAYS
from .models import LoadBreakdown
from .price_adapter import TariffConfig, build_price_slots


def build_chart_history_slot(
    slot_start_iso: str,
    breakdown: LoadBreakdown,
    soc_pct: float,
    buy_price: float,
    sell_price: float,
    *,
    solar_curtailed: bool = False,
) -> dict[str, Any]:
    """Build a compact ApexCharts-ready history slot dict from reconstructed telemetry."""
    pv_ac = breakdown.pv_w if breakdown.pv_included_in_balance else 0.0
    home_need = max(0.0, breakdown.reconstructed_load_w - pv_ac)
    batt_to_home = min(breakdown.battery_discharge_w, home_need)
    batt_to_grid = max(0.0, breakdown.battery_discharge_w - batt_to_home)
    action = (
        "charge"
        if breakdown.battery_charge_w >= 5.0
        else "discharge_export"
        if batt_to_grid >= 5.0
        else "self_consumption"
        if breakdown.battery_discharge_w >= 5.0
        else "idle"
    )
    pv_surplus = max(0.0, pv_ac - breakdown.reconstructed_load_w)
    solar_ch = (
        min(breakdown.battery_charge_w, pv_surplus)
        if breakdown.battery_charge_w > 0
        else 0.0
    )
    grid_ch = (
        max(0.0, breakdown.battery_charge_w - solar_ch)
        if breakdown.battery_charge_w > 0
        else 0.0
    )
    soc_r = round(max(0.0, min(100.0, float(soc_pct))), 1)
    grid_exp_w = max(0.0, -breakdown.p1_net_w)
    slot_dict: dict[str, Any] = {
        "start": slot_start_iso,
        "action": action,
        "solar_w": round(max(0.0, breakdown.pv_w)),
        "charge_w": round(max(0.0, breakdown.battery_charge_w)),
        "solar_charge_w": round(solar_ch),
        "grid_charge_w": round(grid_ch),
        "self_consumption_w": round(-batt_to_home) if batt_to_home > 0 else 0,
        "export_w": round(-batt_to_grid) if batt_to_grid > 0 else 0,
        "grid_export_w": round(-grid_exp_w) if grid_exp_w > 0 else 0,
        "grid_import_w": round(max(0.0, breakdown.p1_net_w)),
        "target_w": round(breakdown.battery_charge_w - breakdown.battery_discharge_w),
        "soc_start_pct": soc_r,
        "soc_pct": soc_r,
        "buy_price": round(float(buy_price), 5),
        "sell_price": round(float(sell_price), 5),
    }
    if solar_curtailed:
        slot_dict["solar_curtailed"] = True
    return slot_dict


def build_missing_chart_history_slot(
    slot_start_iso: str,
    buy_price: float = 0.0,
    sell_price: float = 0.0,
) -> dict[str, Any]:
    """Build an explicit missing/offline chart slot distinct from verified 0 W idle."""
    return {
        "start": slot_start_iso,
        "action": "missing",
        "solar_w": None,
        "charge_w": None,
        "solar_charge_w": None,
        "grid_charge_w": None,
        "self_consumption_w": None,
        "export_w": None,
        "grid_export_w": None,
        "grid_import_w": None,
        "target_w": 0,
        "soc_start_pct": None,
        "soc_pct": None,
        "buy_price": round(float(buy_price), 5),
        "sell_price": round(float(sell_price), 5),
        "placeholder": True,
        "source": "missing",
    }


def is_missing_chart_slot(slot: Mapping[str, Any] | None) -> bool:
    """Return True if `slot` represents an offline/missing placeholder interval."""
    if slot is None:
        return True
    return bool(
        slot.get("placeholder")
        or slot.get("source") == "missing"
        or slot.get("action") == "missing"
    )


def is_backfilled_chart_slot(slot: Mapping[str, Any] | None) -> bool:
    """Return True if `slot` was populated via Recorder backfill or short-outage interpolation."""
    if not slot:
        return False
    return bool(
        slot.get("backfilled")
        or slot.get("source") in ("backfill", "interpolated")
    )


def find_chart_history_gaps(
    chart_history: Mapping[str, Mapping[str, Mapping[str, Any]]],
    now_local: datetime,
    *,
    lookback_days: int = CHART_HISTORY_RETENTION_DAYS,
    ignore_keys: Iterable[str] | None = None,
) -> tuple[datetime, datetime, list[str]] | None:
    """Detect missing/offline 15-minute chart intervals eligible for Recorder gap backfill.

    Scans both explicit missing/placeholder entries (within ``lookback_days``) and
    absent 15-minute slots between the earliest recorded real slot in the recent
    window and the current 15-minute boundary. Returns ``(gap_start, gap_end, keys)``
    or ``None`` when no gaps need attention.
    """
    current_bucket_start = now_local.replace(
        minute=(now_local.minute // 15) * 15, second=0, microsecond=0
    )
    today = current_bucket_start.date()
    cutoff_date = today - timedelta(days=max(1, int(lookback_days)))
    ignored = set(ignore_keys) if ignore_keys else set()

    gap_dts: dict[str, datetime] = {}
    recorded_real_dts: list[datetime] = []
    present_epochs: set[int] = set()

    for day_str, day_map in chart_history.items():
        try:
            day_date = date.fromisoformat(day_str)
        except ValueError:
            continue
        if day_date < cutoff_date or day_date > today:
            continue
        for key, slot in day_map.items():
            raw_start = slot.get("start") or key
            try:
                slot_dt = datetime.fromisoformat(str(raw_start))
            except ValueError:
                continue
            if slot_dt.tzinfo is not None and current_bucket_start.tzinfo is not None:
                slot_dt = slot_dt.astimezone(current_bucket_start.tzinfo)
            if slot_dt >= current_bucket_start:
                continue
            norm_key = slot_dt.isoformat()
            epoch = (int(slot_dt.timestamp()) // 900) * 900
            if is_missing_chart_slot(slot):
                if norm_key not in ignored and key not in ignored:
                    gap_dts[norm_key] = slot_dt
            else:
                present_epochs.add(epoch)
                recorded_real_dts.append(slot_dt)

    # Also catch absent 15-min slots after the earliest real slot today (or from the
    # latest real slot yesterday when HA was offline across midnight into Today).
    today_real = [dt for dt in recorded_real_dts if dt.date() == today]
    if today_real:
        scan_start: datetime | None = min(today_real)
    else:
        yesterday = today - timedelta(days=1)
        yest_real = [dt for dt in recorded_real_dts if dt.date() == yesterday]
        scan_start = max(yest_real) if yest_real else None

    if scan_start is not None:
        tz = current_bucket_start.tzinfo
        cursor_epoch = (int(scan_start.timestamp()) // 900) * 900
        end_epoch = (int(current_bucket_start.timestamp()) // 900) * 900
        while cursor_epoch < end_epoch:
            if cursor_epoch not in present_epochs:
                cursor_dt = (
                    datetime.fromtimestamp(cursor_epoch, tz=UTC).astimezone(tz)
                    if tz is not None
                    else datetime.fromtimestamp(cursor_epoch, tz=UTC).replace(tzinfo=None)
                )
                norm_key = cursor_dt.isoformat()
                if norm_key not in ignored:
                    gap_dts.setdefault(norm_key, cursor_dt)
            cursor_epoch += 900

    if not gap_dts:
        return None

    ordered_items = sorted(gap_dts.items(), key=lambda item: item[1].timestamp())
    earliest = ordered_items[0][1]
    latest = ordered_items[-1][1] + timedelta(minutes=15)
    return earliest, latest, [k for k, _ in ordered_items]


def is_solar_curtailed_slot(slot: Mapping[str, Any] | None) -> bool:
    """Return True if a chart history slot is flagged as solar-curtailed."""
    return bool(slot and slot.get("solar_curtailed", False))


def filter_non_curtailed_solar_slots(
    slots: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Exclude solar-curtailed slots from history collections used for solar efficiency learning."""
    return [dict(slot) for slot in slots if not is_solar_curtailed_slot(slot)]


def chart_day_label_for_offset(offset: int) -> str:
    """Convert integer day offset (+1..0..-7) to UI label."""
    if offset == 1:
        return "Tomorrow"
    if offset == 0:
        return "Today"
    if offset == -1:
        return "Yesterday"
    return f"{abs(offset)} days ago"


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


def valid_chart_day_offsets(
    chart_history: Mapping[str, Mapping[str, Any]],
    today: date,
) -> list[int]:
    """Return valid chart day offsets in descending order (+1, 0, and past days with data)."""
    return [1, 0] + [
        -d
        for d in range(1, CHART_HISTORY_RETENTION_DAYS + 1)
        if chart_history.get((today - timedelta(days=d)).isoformat())
    ]


def min_chart_day_offset(
    chart_history: Mapping[str, Mapping[str, Any]],
    today: date,
) -> int:
    """Earliest past day offset (-1..-7) that actually has recorded chart history, or 0."""
    return min(valid_chart_day_offsets(chart_history, today))


def available_chart_day_options(
    chart_history: Mapping[str, Mapping[str, Any]],
    today: date,
) -> list[str]:
    """Return selectable chart days: Tomorrow, Today, plus past days with data (up to 7d)."""
    return [
        chart_day_label_for_offset(off)
        for off in valid_chart_day_offsets(chart_history, today)
    ]


def clamp_chart_day_offset(target: int, valid_offsets: list[int]) -> int:
    """Clamp target day offset to the closest available offset so UI never lands on empty."""
    val = int(target)
    if val in valid_offsets:
        return val
    return min(valid_offsets, key=lambda off: (abs(off - val), -off))


def step_chart_day_offset_value(
    current: int,
    delta: int,
    valid_offsets: list[int],
) -> int:
    """Step chart day backward (delta < 0) or forward (delta > 0), skipping empty past days."""
    if current not in valid_offsets:
        return 0
    idx = valid_offsets.index(current)
    # valid_offsets is descending (+1, 0, -1, ...): delta < 0 means older (idx + 1)
    new_idx = max(0, min(len(valid_offsets) - 1, idx - int(delta)))
    return valid_offsets[new_idx]


def needs_chart_history_backfill(
    chart_history: Mapping[str, Mapping[str, Any]],
    backfilled: bool,
    today: date,
) -> bool:
    """Return True when past 7-day chart history should be backfilled from Recorder."""
    if min_chart_day_offset(chart_history, today) == 0:
        return True
    if not backfilled:
        complete_past_days = sum(
            1
            for d_off in range(1, CHART_HISTORY_RETENTION_DAYS + 1)
            if len(chart_history.get((today - timedelta(days=d_off)).isoformat(), {})) >= 90
        )
        if complete_past_days < CHART_HISTORY_RETENTION_DAYS:
            return True
    return False


def prune_chart_history_dicts(
    chart_history: dict[str, dict[str, dict[str, Any]]],
    chart_day_flags: dict[str, dict[str, bool]],
    today: date,
) -> bool:
    """Keep only today and the last CHART_HISTORY_RETENTION_DAYS (7) days in place."""
    cutoff = today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)
    stale: list[str] = []
    for day_str in chart_history:
        try:
            d = date.fromisoformat(day_str)
        except ValueError:
            stale.append(day_str)
            continue
        if d < cutoff or d > today:
            stale.append(day_str)
    for k in stale:
        del chart_history[k]

    stale_flags: list[str] = []
    for day_str in chart_day_flags:
        try:
            d = date.fromisoformat(day_str)
        except ValueError:
            stale_flags.append(day_str)
            continue
        if d < cutoff or d > today:
            stale_flags.append(day_str)
    for k in stale_flags:
        del chart_day_flags[k]

    return bool(stale or stale_flags)


def export_chart_history_dict(
    chart_history: Mapping[str, Mapping[str, Mapping[str, Any]]],
    chart_day_flags: Mapping[str, Mapping[str, bool]],
    backfilled: bool,
) -> dict[str, Any]:
    """Serialize chart history and daily flags for HA .storage/."""
    return {
        "backfill_version": CHART_HISTORY_BACKFILL_VERSION if backfilled else 0,
        "days": chart_history,
        "day_flags": chart_day_flags,
    }


def parse_chart_history_dict(
    data: dict[str, Any],
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, dict[str, bool]], bool] | None:
    """Parse persisted chart history payload into (days, day_flags, is_backfilled)."""
    days_raw = data.get("days", {}) if isinstance(data, dict) else {}
    if not isinstance(days_raw, dict):
        return None

    parsed_days: dict[str, dict[str, dict[str, Any]]] = {}
    for day_str, slots_map in days_raw.items():
        try:
            date.fromisoformat(str(day_str))
        except ValueError:
            continue
        if isinstance(slots_map, dict):
            parsed_days[str(day_str)] = {
                str(k): v for k, v in slots_map.items() if isinstance(v, dict)
            }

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

    try:
        stored_ver = int(data.get("backfill_version", 0))
    except (TypeError, ValueError):
        stored_ver = 0

    return parsed_days, parsed_flags, stored_ver >= CHART_HISTORY_BACKFILL_VERSION


def merge_persisted_day_flags(
    sources: Iterable[Mapping[str, Mapping[str, bool]]],
    today: date,
) -> dict[str, dict[str, bool]]:
    """Reconcile persisted per-date flags across history store and HabitForecaster."""
    cutoff = today - timedelta(days=CHART_HISTORY_RETENTION_DAYS)
    merged: dict[str, dict[str, bool]] = {}
    for source in sources:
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
    return merged


def apply_exclusive_day_flag_update(
    current: Mapping[str, bool],
    *,
    away: bool | None = None,
    no_cooking: bool | None = None,
    home_all_day: bool | None = None,
) -> tuple[dict[str, bool], bool]:
    """Compute mutually-exclusive past-day flags and whether anything changed."""
    cur_away = bool(current.get("away", False))
    cur_no_cook = bool(current.get("no_cooking", False))
    cur_home = bool(current.get("home_all_day", False))

    new_away = cur_away if away is None else bool(away)
    new_no_cook = cur_no_cook if no_cooking is None else bool(no_cooking)
    new_home = cur_home if home_all_day is None else bool(home_all_day)

    if away is True:
        new_no_cook = False
        new_home = False
    elif no_cooking is True:
        new_away = False
        new_home = False
    elif home_all_day is True:
        new_away = False
        new_no_cook = False

    changed = new_away != cur_away or new_no_cook != cur_no_cook or new_home != cur_home
    return {
        "away": new_away,
        "no_cooking": new_no_cook,
        "home_all_day": new_home,
    }, changed


def seed_today_past_price_history(
    chart_history: dict[str, dict[str, dict[str, Any]]],
    *,
    raw_buy_attrs: dict[str, Any],
    raw_sell_attrs: dict[str, Any] | None,
    tariff_cfg: TariffConfig,
    now_local: datetime,
    current_soc_pct: float,
    as_local_fn: Callable[[datetime], datetime],
) -> None:
    """Populate today's 00:00 -> Now slots with actual past prices in local timezone."""
    all_slots = build_price_slots(
        buy_attributes=raw_buy_attrs,
        sell_attributes=raw_sell_attrs,
        tariff=tariff_cfg,
        now=None,  # Include past slots from earlier today
    )
    today = now_local.date()
    today_str = today.isoformat()

    # Normalize today's existing keys to local tz
    day_map: dict[str, dict[str, Any]] = {}
    for k, v in chart_history.get(today_str, {}).items():
        try:
            dt_local = as_local_fn(datetime.fromisoformat(k))
        except ValueError:
            continue
        if dt_local.date() == today:
            lk = dt_local.isoformat()
            v["start"] = lk
            day_map[lk] = v
    chart_history[today_str] = day_map

    for slot in all_slots:
        s_start = as_local_fn(slot.start)
        s_end = as_local_fn(slot.end)
        if s_start.date() != today or s_end > now_local:
            continue
        key = s_start.isoformat()
        if key not in day_map:
            day_map[key] = build_missing_chart_history_slot(
                key,
                buy_price=slot.buy_price,
                sell_price=slot.sell_price,
            )
        else:
            # Keep actual recorded battery telemetry, refresh exact prices
            day_map[key]["buy_price"] = round(slot.buy_price, 5)
            day_map[key]["sell_price"] = round(slot.sell_price, 5)


def combine_chart_schedule(
    chart_history: Mapping[str, Mapping[str, dict[str, Any]]],
    future_slots: list[dict[str, Any]],
    chart_day_offset: int,
    today: date,
) -> list[dict[str, Any]]:
    """Assemble chronological chart slots for Today/Tomorrow or a selected past day (-1..-7)."""
    if chart_day_offset < 0:
        target_day = (today + timedelta(days=chart_day_offset)).isoformat()
        day_map = chart_history.get(target_day, {})
        by_ts_past: dict[float, dict[str, Any]] = {}
        for item in day_map.values():
            try:
                ts = datetime.fromisoformat(item["start"]).timestamp()
            except (KeyError, ValueError):
                continue
            by_ts_past[ts] = item
        return [by_ts_past[ts] for ts in sorted(by_ts_past.keys())]

    by_ts: dict[float, dict[str, Any]] = {}
    first_future_ts: float | None = None
    for item in future_slots:
        try:
            ts = datetime.fromisoformat(item["start"]).timestamp()
        except (KeyError, ValueError):
            continue
        if first_future_ts is None or ts < first_future_ts:
            first_future_ts = ts
        by_ts[ts] = item

    today_map = chart_history.get(today.isoformat(), {})
    for item in today_map.values():
        try:
            ts = datetime.fromisoformat(item["start"]).timestamp()
        except (KeyError, ValueError):
            continue
        if first_future_ts is not None and ts >= first_future_ts:
            continue
        by_ts[ts] = item

    return [by_ts[ts] for ts in sorted(by_ts.keys())]


def compute_chart_day_totals(
    schedule: list[dict[str, Any]],
    target_date: date,
    *,
    as_local_fn: Callable[[datetime], datetime] | None = None,
    before_dt: datetime | None = None,
) -> dict[str, float]:
    """Compute daily energy totals (kWh) for the 5 power flows on `target_date`.

    When `before_dt` is provided, only slots starting strictly before `before_dt`
    are included (used to compute Today's actual recorded totals so far).
    """
    solar_kwh = 0.0
    charge_kwh = 0.0
    solar_ch_kwh = 0.0
    grid_ch_kwh = 0.0
    self_cons_kwh = 0.0
    export_kwh = 0.0
    grid_imp_kwh = 0.0

    for item in schedule:
        raw_start = item.get("start")
        if not raw_start:
            continue
        try:
            start_dt = datetime.fromisoformat(str(raw_start))
        except ValueError:
            continue
        local_start = as_local_fn(start_dt) if as_local_fn is not None else start_dt
        if local_start.date() != target_date:
            continue
        if before_dt is not None and local_start >= before_dt:
            continue

        dt_h = 0.25
        raw_end = item.get("end")
        if raw_end:
            try:
                end_dt = datetime.fromisoformat(str(raw_end))
                dur = (end_dt - start_dt).total_seconds() / 3600.0
                if dur > 0.0:
                    dt_h = dur
            except ValueError:
                pass

        raw_solar = item.get("solar_w")
        if raw_solar is None:
            raw_solar = item.get("solar_charge_w")
        solar_kwh += max(0.0, float(raw_solar or 0.0)) * dt_h / 1000.0
        raw_charge = item.get("charge_w")
        if raw_charge is None:
            raw_charge = max(0.0, float(item.get("solar_charge_w") or 0.0)) + max(
                0.0, float(item.get("grid_charge_w") or 0.0)
            )
        charge_kwh += max(0.0, float(raw_charge or 0.0)) * dt_h / 1000.0
        solar_ch_kwh += max(0.0, float(item.get("solar_charge_w") or 0.0)) * dt_h / 1000.0
        grid_ch_kwh += max(0.0, float(item.get("grid_charge_w") or 0.0)) * dt_h / 1000.0
        self_cons_kwh += abs(float(item.get("self_consumption_w") or 0.0)) * dt_h / 1000.0
        raw_export = item.get("grid_export_w")
        if raw_export is None:
            raw_export = item.get("export_w")
        export_kwh += abs(float(raw_export or 0.0)) * dt_h / 1000.0
        grid_imp_kwh += max(0.0, float(item.get("grid_import_w") or 0.0)) * dt_h / 1000.0

    return {
        "solar_kwh": round(solar_kwh, 2),
        "charge_kwh": round(charge_kwh, 2),
        "solar_charge_kwh": round(solar_ch_kwh, 2),
        "grid_charge_kwh": round(grid_ch_kwh, 2),
        "self_consumption_kwh": round(self_cons_kwh, 2),
        "export_kwh": round(export_kwh, 2),
        "grid_import_kwh": round(grid_imp_kwh, 2),
    }


def compute_chart_day_average_prices(
    schedule: list[dict[str, Any]],
    target_date: date,
    *,
    as_local_fn: Callable[[datetime], datetime] | None = None,
) -> tuple[float | None, float | None]:
    """Compute duration-weighted average (buy_price, sell_price) in €/kWh for `target_date`."""
    total_h = 0.0
    weighted_buy = 0.0
    weighted_sell = 0.0

    for item in schedule:
        raw_start = item.get("start")
        if not raw_start:
            continue
        try:
            start_dt = datetime.fromisoformat(str(raw_start))
        except ValueError:
            continue
        local_start = as_local_fn(start_dt) if as_local_fn is not None else start_dt
        if local_start.date() != target_date:
            continue

        buy_raw = item.get("buy_price")
        sell_raw = item.get("sell_price")
        if buy_raw is None or sell_raw is None:
            continue
        try:
            buy_p = float(buy_raw)
            sell_p = float(sell_raw)
        except (TypeError, ValueError):
            continue

        dt_h = 0.25
        raw_end = item.get("end")
        if raw_end:
            try:
                end_dt = datetime.fromisoformat(str(raw_end))
                dur = (end_dt - start_dt).total_seconds() / 3600.0
                if dur > 0.0:
                    dt_h = dur
            except ValueError:
                pass

        weighted_buy += buy_p * dt_h
        weighted_sell += sell_p * dt_h
        total_h += dt_h

    if total_h <= 0.0:
        return None, None
    return round(weighted_buy / total_h, 5), round(weighted_sell / total_h, 5)
