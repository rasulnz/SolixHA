"""Hierarchical 7-day-of-week rolling EWMA habit load forecaster.

Learns household gross electricity consumption per 15-minute slot for each individual
day of the week (Monday..Sunday, 7 x 96 = 672 slots) with Empirical Bayes shrinkage
toward pooled weekday/weekend priors during cold start.

Explicitly reconstructs true gross household load by stripping out live and historical
battery AC charge/discharge power and AC-coupled PV generation from the P1 meter.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from .const import (
    CHART_HISTORY_RETENTION_DAYS,
    DEFAULT_FALLBACK_LOAD_W,
    DEFAULT_HABIT_WINDOW_WEEKS,
    DEFAULT_HOME_ALL_DAY_END_HOUR,
    DEFAULT_HOME_ALL_DAY_EVENING_CUTOFF_HOUR,
    DEFAULT_HOME_ALL_DAY_START_HOUR,
    DEFAULT_NO_COOKING_END_HOUR,
    DEFAULT_NO_COOKING_START_HOUR,
    DEFAULT_NOWCAST_TAU_HOURS,
    DEFAULT_NOWCAST_WEIGHT_0,
    DEFAULT_OUTLIER_SIGMA_K,
    DEFAULT_SHRINKAGE_N0,
    MAX_HABIT_WINDOW_WEEKS,
    MIN_HABIT_BOOTSTRAP_OBSERVATIONS,
    MIN_HABIT_WINDOW_WEEKS,
    PV_COUPLING_AC,
    SLOTS_PER_DAY_15M,
)
from .models import LoadBreakdown, LoadModifier
from .price_adapter import TariffConfig, compute_effective_prices


def habit_window_to_alpha(window_weeks: int) -> float:
    """Convert rolling habit window (weeks) into per-day-of-week EWMA alpha.

    Default window_weeks = 4 gives alpha ~= 0.206 (~60% weight in last 4 weeks,
    ~85% in last 8 weeks), balancing weekly noise smoothing with Dutch seasonal shifts.
    """
    w = max(MIN_HABIT_WINDOW_WEEKS, min(MAX_HABIT_WINDOW_WEEKS, int(window_weeks)))
    half_life_occurrences = max(1.0, 0.75 * float(w))
    return 1.0 - math.pow(0.5, 1.0 / half_life_occurrences)


def slot_index_15m(dt: datetime) -> int:
    """Return 0..95 index for the 15-minute slot of local time dt."""
    return (dt.hour * 60 + dt.minute) // 15


def reconstruct_gross_load(
    p1_net_w: float,
    pv_w: float = 0.0,
    battery_signed_w: float | None = None,
    battery_charge_w: float = 0.0,
    battery_discharge_w: float = 0.0,
    invert_battery_sign: bool = False,
    pv_coupling_mode: str = PV_COUPLING_AC,
) -> LoadBreakdown:
    """Reconstruct true gross household load (W) from P1 + PV + battery telemetry.

    Sign conventions:
    - p1_net_w > 0: importing from grid; p1_net_w < 0: exporting to grid.
    - pv_w >= 0: PV production power.
    - battery_signed_w > 0: AC charging (default convention); < 0: AC discharging.
      If invert_battery_sign is True, the sign of battery_signed_w is flipped.
    - If battery_signed_w is None, uses separate battery_charge_w - battery_discharge_w.
    - If pv_coupling_mode == 'ac_coupled', PV is added to P1 balance.
      If pv_coupling_mode == 'dc_coupled_in_battery', DC PV is already reflected in
      the battery's AC port power so it is NOT double-counted in the P1 balance.
    """
    pv_clean = max(0.0, float(pv_w))

    if battery_signed_w is not None:
        batt_net = -float(battery_signed_w) if invert_battery_sign else float(battery_signed_w)
        batt_ch = max(0.0, batt_net)
        batt_dis = max(0.0, -batt_net)
    else:
        batt_ch = max(0.0, float(battery_charge_w))
        batt_dis = max(0.0, float(battery_discharge_w))
        batt_net = batt_ch - batt_dis

    include_pv = pv_coupling_mode == PV_COUPLING_AC
    pv_term = pv_clean if include_pv else 0.0

    # Grid balance: P_p1 = P_load - P_pv_ac + P_batt_ac => P_load = P_p1 + P_pv_ac - P_batt_ac
    reconstructed = max(0.0, float(p1_net_w) + pv_term - batt_net)

    return LoadBreakdown(
        p1_net_w=float(p1_net_w),
        pv_w=pv_clean,
        battery_charge_w=batt_ch,
        battery_discharge_w=batt_dis,
        battery_net_w=batt_net,
        reconstructed_load_w=reconstructed,
        pv_included_in_balance=include_pv,
    )


def build_chart_history_slot(
    slot_start_iso: str,
    breakdown: LoadBreakdown,
    soc_pct: float,
    buy_price: float,
    sell_price: float,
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
    solar_ch = min(breakdown.battery_charge_w, pv_surplus) if breakdown.battery_charge_w > 0 else 0.0
    grid_ch = max(0.0, breakdown.battery_charge_w - solar_ch) if breakdown.battery_charge_w > 0 else 0.0
    soc_r = round(max(0.0, min(100.0, float(soc_pct))), 1)
    return {
        "start": slot_start_iso,
        "action": action,
        "solar_charge_w": round(solar_ch),
        "grid_charge_w": round(grid_ch),
        "self_consumption_w": round(-batt_to_home) if batt_to_home > 0 else 0,
        "export_w": round(-batt_to_grid) if batt_to_grid > 0 else 0,
        "grid_import_w": round(max(0.0, breakdown.p1_net_w)),
        "target_w": round(breakdown.battery_charge_w - breakdown.battery_discharge_w),
        "soc_start_pct": soc_r,
        "soc_pct": soc_r,
        "buy_price": round(float(buy_price), 5),
        "sell_price": round(float(sell_price), 5),
    }


@dataclass(slots=True)
class _SlotStats:
    """EWMA mean, variance, and observation count for a single time slot."""

    mean_w: float = 0.0
    var_w2: float = 0.0
    count: int = 0

    def update(self, value_w: float, alpha: float, outlier_k: float) -> None:
        val = max(0.0, float(value_w))
        if self.count == 0:
            self.mean_w = val
            self.var_w2 = 0.0
            self.count = 1
            return

        # Apply Winsorized outlier clipping once we have >= 3 observations
        clipped = val
        if self.count >= 3 and self.var_w2 > 1.0:
            sigma = math.sqrt(self.var_w2)
            low = max(0.0, self.mean_w - outlier_k * sigma)
            high = self.mean_w + outlier_k * sigma
            clipped = max(low, min(high, val))

        # Use 1/(count+1) early on for smooth initialization, then steady-state EWMA alpha
        eff_alpha = max(alpha, 1.0 / (self.count + 1)) if self.count < 5 else alpha
        diff = clipped - self.mean_w
        self.mean_w += eff_alpha * diff
        self.var_w2 = (1.0 - eff_alpha) * (self.var_w2 + eff_alpha * diff * diff)
        self.count += 1

    def to_list(self) -> list[float | int]:
        return [round(self.mean_w, 1), round(self.var_w2, 1), self.count]

    @classmethod
    def from_list(cls, data: list[Any]) -> _SlotStats:
        if not isinstance(data, list) or len(data) < 3:
            return cls()
        return cls(
            mean_w=max(0.0, float(data[0])),
            var_w2=max(0.0, float(data[1])),
            count=max(0, int(data[2])),
        )


def _hour_in_window(hour: int, start_hour: int, end_hour: int) -> bool:
    """Return True if `hour` (0..23) falls within [start_hour, end_hour)."""
    start = start_hour % 24
    end = end_hour % 24
    if start == end:
        return True  # Full 24-hour window (e.g., Away Today)
    if start < end:
        return start <= hour < end
    # Wraps past midnight (e.g., 22:00 -> 02:00)
    return hour >= start or hour < end


def _modifier_applies_to_hour(mod: LoadModifier, hour: int) -> bool:
    """Return True if a modifier's [start_hour, end_hour) window covers `hour`."""
    if not mod.active:
        return False
    return _hour_in_window(hour, mod.start_hour, mod.end_hour)


def _modifier_applies_to_date(
    mod: LoadModifier, slot_date: date, now_date: date | None = None
) -> bool:
    """Return True if a modifier's day scope covers `slot_date`."""
    if mod.all_days:
        return True
    if mod.active_until is not None:
        if now_date is None:
            return slot_date <= mod.active_until
        return now_date <= slot_date <= mod.active_until
    return now_date is None or slot_date == now_date


def compute_home_all_day_until(
    now_local: datetime,
    cutoff_hour: int = DEFAULT_HOME_ALL_DAY_EVENING_CUTOFF_HOUR,
) -> date:
    """Return the inclusive local end date for smart one-shot 'Home All Day'.

    Toggling before `cutoff_hour` (default 18:00) applies to Today only and resets at
    midnight; toggling at or after `cutoff_hour` applies to Today & Tomorrow so the
    boosted daytime forecast survives the overnight charging window and resets the
    following midnight.
    """
    today = now_local.date()
    return today + timedelta(days=1) if now_local.hour >= cutoff_hour else today


class HabitForecaster:
    """7-day-of-week hierarchical EWMA household load forecaster."""

    def __init__(
        self,
        habit_window_weeks: int = DEFAULT_HABIT_WINDOW_WEEKS,
        outlier_sigma_k: float = DEFAULT_OUTLIER_SIGMA_K,
        shrinkage_n0: float = DEFAULT_SHRINKAGE_N0,
        fallback_load_w: float = DEFAULT_FALLBACK_LOAD_W,
        no_cooking_start_hour: int = DEFAULT_NO_COOKING_START_HOUR,
        no_cooking_end_hour: int = DEFAULT_NO_COOKING_END_HOUR,
        recent_days_retention: int = CHART_HISTORY_RETENTION_DAYS,
    ) -> None:
        self._window_weeks = max(
            MIN_HABIT_WINDOW_WEEKS, min(MAX_HABIT_WINDOW_WEEKS, int(habit_window_weeks))
        )
        self._alpha = habit_window_to_alpha(self._window_weeks)
        self._outlier_k = float(outlier_sigma_k)
        self._shrinkage_n0 = float(shrinkage_n0)
        self._fallback_load_w = float(fallback_load_w)
        self._no_cooking_start_hour = int(no_cooking_start_hour) % 24
        self._no_cooking_end_hour = int(no_cooking_end_hour) % 24
        self._recent_days_retention = max(1, int(recent_days_retention))

        # Permanent base EWMA stats for history older than the retroactive editable window
        self._base_dow: list[list[_SlotStats]] = [
            [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)] for _ in range(7)
        ]
        self._base_weekday_prior: list[_SlotStats] = [
            _SlotStats() for _ in range(SLOTS_PER_DAY_15M)
        ]
        self._base_weekend_prior: list[_SlotStats] = [
            _SlotStats() for _ in range(SLOTS_PER_DAY_15M)
        ]

        # Effective 7 individual days (0=Mon .. 6=Sun), each with 96 15-min slots
        self._dow: list[list[_SlotStats]] = [
            [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)] for _ in range(7)
        ]
        # Pooled weekday (Mon-Fri) and weekend (Sat-Sun) priors for cold-start shrinkage
        self._weekday_prior: list[_SlotStats] = [
            _SlotStats() for _ in range(SLOTS_PER_DAY_15M)
        ]
        self._weekend_prior: list[_SlotStats] = [
            _SlotStats() for _ in range(SLOTS_PER_DAY_15M)
        ]

        # Raw 15-min gross load observations for recent days (today + past 7 days) so past
        # days can be retroactively flagged/unflagged as Away or No Cooking without losing data.
        self._recent_days: dict[str, dict[int, float]] = {}
        # Per-date retroactive exclusion flags: {"YYYY-MM-DD": {"away": bool, "no_cooking": bool}}
        self._day_flags: dict[str, dict[str, bool]] = {}

        self._bootstrapped: bool = False
        self._first_live_ts: float | None = None
        self._dirty: bool = False

    @property
    def habit_window_weeks(self) -> int:
        return self._window_weeks

    @habit_window_weeks.setter
    def habit_window_weeks(self, weeks: int) -> None:
        self._window_weeks = max(
            MIN_HABIT_WINDOW_WEEKS, min(MAX_HABIT_WINDOW_WEEKS, int(weeks))
        )
        self._alpha = habit_window_to_alpha(self._window_weeks)

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def is_bootstrapped(self) -> bool:
        return self._bootstrapped

    @property
    def first_live_ts(self) -> float | None:
        return self._first_live_ts

    @property
    def total_observations(self) -> int:
        return sum(s.count for day in self._dow for s in day)

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def needs_backfill(
        self, min_observations: int = MIN_HABIT_BOOTSTRAP_OBSERVATIONS
    ) -> bool:
        """Return True when not yet bootstrapped and local history is below threshold."""
        return not self._bootstrapped and self.total_observations < max(1, int(min_observations))

    def mark_saved(self) -> None:
        self._dirty = False

    def mark_bootstrapped(self) -> None:
        self._bootstrapped = True
        self._dirty = True

    def set_no_cooking_window(self, start_hour: int, end_hour: int) -> None:
        """Update the evening cooking window [start_hour, end_hour) for No Cooking flags."""
        new_start = int(start_hour) % 24
        new_end = int(end_hour) % 24
        if new_start != self._no_cooking_start_hour or new_end != self._no_cooking_end_hour:
            self._no_cooking_start_hour = new_start
            self._no_cooking_end_hour = new_end
            if any(f.get("no_cooking") for f in self._day_flags.values()):
                self._rebuild_from_base()

    def get_day_flags(self, day: date | str) -> dict[str, bool]:
        """Return {'away': bool, 'no_cooking': bool, 'home_all_day': bool} for the given date."""
        key = day.isoformat() if isinstance(day, date) else str(day)
        raw = self._day_flags.get(key)
        return {
            "away": bool(raw.get("away", False)) if raw else False,
            "no_cooking": bool(raw.get("no_cooking", False)) if raw else False,
            "home_all_day": bool(raw.get("home_all_day", False)) if raw else False,
        }

    def get_all_day_flags(self) -> dict[str, dict[str, bool]]:
        """Return a normalized copy of all active per-date flags."""
        return {
            d: {
                "away": bool(f.get("away", False)),
                "no_cooking": bool(f.get("no_cooking", False)),
                "home_all_day": bool(f.get("home_all_day", False)),
            }
            for d, f in sorted(self._day_flags.items())
            if f.get("away") or f.get("no_cooking") or f.get("home_all_day")
        }

    def set_day_flags(
        self,
        day: date | str,
        *,
        away: bool | None = None,
        no_cooking: bool | None = None,
        home_all_day: bool | None = None,
    ) -> bool:
        """Retroactively set/clear 'away', 'no_cooking', and/or 'home_all_day' and rebuild baseline."""
        key = day.isoformat() if isinstance(day, date) else str(day)
        date.fromisoformat(key)

        cur = self.get_day_flags(key)
        new_away = cur["away"] if away is None else bool(away)
        new_no_cooking = cur["no_cooking"] if no_cooking is None else bool(no_cooking)
        new_home_all_day = cur["home_all_day"] if home_all_day is None else bool(home_all_day)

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
            self._day_flags[key] = {
                "away": new_away,
                "no_cooking": new_no_cooking,
                "home_all_day": new_home_all_day,
            }
        else:
            self._day_flags.pop(key, None)

        self._rebuild_from_base()
        self._dirty = True
        return True

    def _is_slot_excluded_by_flags(self, date_str: str, slot_idx: int) -> bool:
        flags = self._day_flags.get(date_str)
        if not flags:
            return False
        if flags.get("away"):
            return True
        hour = slot_idx // 4
        if flags.get("home_all_day") and _hour_in_window(
            hour, DEFAULT_HOME_ALL_DAY_START_HOUR, DEFAULT_HOME_ALL_DAY_END_HOUR
        ):
            return True
        return bool(
            flags.get("no_cooking")
            and _hour_in_window(
                hour, self._no_cooking_start_hour, self._no_cooking_end_hour
            )
        )

    def _apply_slot_to(
        self,
        dow_stats: list[list[_SlotStats]],
        wk_prior: list[_SlotStats],
        we_prior: list[_SlotStats],
        dow: int,
        idx: int,
        gross_load_w: float,
    ) -> None:
        val = max(0.0, float(gross_load_w))
        dow_stats[dow][idx].update(val, self._alpha, self._outlier_k)
        # Pooled prior updates slightly slower (more samples per week)
        prior_alpha = self._alpha * 0.5
        if dow < 5:
            wk_prior[idx].update(val, prior_alpha, self._outlier_k)
        else:
            we_prior[idx].update(val, prior_alpha, self._outlier_k)

    def _rebuild_from_base(self) -> None:
        """Recompute active EWMA stats from permanent base + non-excluded recent days."""
        self._dow = [
            [_SlotStats(s.mean_w, s.var_w2, s.count) for s in day]
            for day in self._base_dow
        ]
        self._weekday_prior = [
            _SlotStats(s.mean_w, s.var_w2, s.count) for s in self._base_weekday_prior
        ]
        self._weekend_prior = [
            _SlotStats(s.mean_w, s.var_w2, s.count) for s in self._base_weekend_prior
        ]
        for date_str in sorted(self._recent_days.keys()):
            try:
                dow = date.fromisoformat(date_str).weekday()
            except ValueError:
                continue
            slots = self._recent_days[date_str]
            for idx in sorted(slots.keys()):
                if self._is_slot_excluded_by_flags(date_str, idx):
                    continue
                self._apply_slot_to(
                    self._dow,
                    self._weekday_prior,
                    self._weekend_prior,
                    dow,
                    idx,
                    slots[idx],
                )

    def prune_recent_days(self, ref_date: date) -> bool:
        """Fold days older than retention into base EWMA (respecting flags) and prune them."""
        cutoff_str = (ref_date - timedelta(days=self._recent_days_retention)).isoformat()
        aged_days = sorted(d for d in self._recent_days if d < cutoff_str)
        stale_flag_days = [
            d for d in self._day_flags if d < cutoff_str and d not in self._recent_days
        ]
        if not aged_days and not stale_flag_days:
            return False

        for d_str in aged_days:
            slots = self._recent_days.pop(d_str)
            try:
                dow = date.fromisoformat(d_str).weekday()
            except ValueError:
                self._day_flags.pop(d_str, None)
                continue
            for idx in sorted(slots.keys()):
                if self._is_slot_excluded_by_flags(d_str, idx):
                    continue
                self._apply_slot_to(
                    self._base_dow,
                    self._base_weekday_prior,
                    self._base_weekend_prior,
                    dow,
                    idx,
                    slots[idx],
                )
            self._day_flags.pop(d_str, None)

        for d_str in stale_flag_days:
            self._day_flags.pop(d_str, None)

        self._dirty = True
        return True

    def observe(
        self,
        slot_start: datetime,
        gross_load_w: float,
        active_modifiers: list[LoadModifier] | None = None,
    ) -> bool:
        """Record a completed 15-min gross load observation.

        Returns False and skips EWMA update if an active one-shot LoadModifier
        with pause_habit_learning=True covers this slot (e.g. 'No Cooking Tonight'
        or 'Away Today'), protecting the long-term weekly habit baseline.
        """
        if active_modifiers:
            slot_date = slot_start.date()
            for mod in active_modifiers:
                if (
                    mod.pause_habit_learning
                    and _modifier_applies_to_date(mod, slot_date)
                    and _modifier_applies_to_hour(mod, slot_start.hour)
                ):
                    return False

        dow = slot_start.weekday()
        idx = slot_index_15m(slot_start)
        val = max(0.0, float(gross_load_w))
        slot_date = slot_start.date()
        date_str = slot_date.isoformat()

        max_recent_str = max(self._recent_days.keys()) if self._recent_days else None
        latest_date = slot_date
        if max_recent_str is not None:
            max_recent_date = date.fromisoformat(max_recent_str)
            if max_recent_date > latest_date:
                latest_date = max_recent_date

        cutoff = latest_date - timedelta(days=self._recent_days_retention)
        excluded = self._is_slot_excluded_by_flags(date_str, idx)

        if slot_date < cutoff:
            if not excluded:
                self._apply_slot_to(
                    self._base_dow,
                    self._base_weekday_prior,
                    self._base_weekend_prior,
                    dow,
                    idx,
                    val,
                )
                self._rebuild_from_base()
        else:
            existing_day = self._recent_days.get(date_str)
            is_in_order = (max_recent_str is None or date_str >= max_recent_str) and (
                existing_day is None or idx not in existing_day
            )
            self._recent_days.setdefault(date_str, {})[idx] = val
            self.prune_recent_days(latest_date)
            if is_in_order:
                if not excluded:
                    self._apply_slot_to(
                        self._dow,
                        self._weekday_prior,
                        self._weekend_prior,
                        dow,
                        idx,
                        val,
                    )
            else:
                self._rebuild_from_base()

        ts = slot_start.timestamp()
        if self._first_live_ts is None or ts < self._first_live_ts:
            self._first_live_ts = ts

        self._dirty = True
        return not excluded

    def seed_from_backfill(
        self,
        samples: Iterable[tuple[datetime, float]],
        *,
        mark_bootstrapped: bool = True,
    ) -> int:
        """Idempotently seed historical gross load slots without overwriting live data.

        - Applies historical observations in chronological order so newer days receive
          proper EWMA recency weight.
        - Skips samples at or after `first_live_ts` so backfill never duplicates or
          overwrites newer observations collected directly by SolixFlow.
        - Skips any (day_of_week, 15-min slot) that already had observations before this
          backfill call, making repeated backfill invocations strictly idempotent and
          protecting existing live slots from dilution by older history.
        - Retains the most recent 7 days in `_recent_days` so newly backfilled past days
          can immediately be retroactively flagged as Away or No Cooking.
        - Marks `bootstrapped = True` only when at least one historical slot was seeded.
        """
        existing_slots: set[tuple[int, int]] = {
            (d, i)
            for d in range(7)
            for i in range(SLOTS_PER_DAY_15M)
            if self._dow[d][i].count > 0
        }

        ordered: list[tuple[int, datetime, float]] = []
        for slot_dt, load_w in samples:
            ts = slot_dt.timestamp()
            if self._first_live_ts is not None and ts >= self._first_live_ts:
                continue
            slot_epoch = (int(ts) // 900) * 900
            ordered.append((slot_epoch, slot_dt, max(0.0, float(load_w))))

        ordered.sort(key=lambda item: item[0])

        latest_date: date | None = (
            date.fromisoformat(max(self._recent_days.keys())) if self._recent_days else None
        )
        if ordered:
            max_ordered_date = ordered[-1][1].date()
            if latest_date is None or max_ordered_date > latest_date:
                latest_date = max_ordered_date
        cutoff_str = (
            (latest_date - timedelta(days=self._recent_days_retention)).isoformat()
            if latest_date is not None
            else ""
        )

        seen_epochs: set[int] = set()
        inserted = 0
        for slot_epoch, slot_dt, val in ordered:
            if slot_epoch in seen_epochs:
                continue
            dow = slot_dt.weekday()
            idx = slot_index_15m(slot_dt)
            if (dow, idx) in existing_slots:
                continue
            seen_epochs.add(slot_epoch)
            date_str = slot_dt.date().isoformat()
            if date_str < cutoff_str:
                if not self._is_slot_excluded_by_flags(date_str, idx):
                    self._apply_slot_to(
                        self._base_dow,
                        self._base_weekday_prior,
                        self._base_weekend_prior,
                        dow,
                        idx,
                        val,
                    )
            else:
                self._recent_days.setdefault(date_str, {})[idx] = val
            inserted += 1

        if inserted > 0:
            if latest_date is not None:
                self.prune_recent_days(latest_date)
            self._rebuild_from_base()
            if mark_bootstrapped:
                self._bootstrapped = True
            self._dirty = True
        return inserted

    def predict_slot_baseline(self, dt: datetime) -> float:
        """Return baseline habit load (W) for the 15-min slot containing `dt`."""
        dow = dt.weekday()
        idx = slot_index_15m(dt)
        day_stat = self._dow[dow][idx]
        prior_stat = self._weekday_prior[idx] if dow < 5 else self._weekend_prior[idx]

        if day_stat.count == 0 and prior_stat.count == 0:
            # Fall back to global average across any observed slots, else default
            all_obs = [s.mean_w for day in self._dow for s in day if s.count > 0]
            return (sum(all_obs) / len(all_obs)) if all_obs else self._fallback_load_w

        if prior_stat.count == 0:
            return day_stat.mean_w

        # Empirical Bayes shrinkage toward weekday/weekend prior during cold start
        n = float(day_stat.count)
        n0 = self._shrinkage_n0
        return (n * day_stat.mean_w + n0 * prior_stat.mean_w) / (n + n0)

    def forecast_interval(
        self,
        slot_start: datetime,
        slot_end: datetime,
        now: datetime | None = None,
        current_load_w: float | None = None,
        active_modifiers: list[LoadModifier] | None = None,
    ) -> float:
        """Forecast gross household load (W) averaged over [slot_start, slot_end).

        Supports both 15-minute and 60-minute (or arbitrary) intervals, applies
        short-term nowcast blending for the next ~2 hours, and applies active
        daily event modifiers (e.g., No Cooking Tonight, Away Today) for today's date.
        """
        duration_min = max(1, int(round((slot_end - slot_start).total_seconds() / 60.0)))
        n_sub = max(1, duration_min // 15)

        # Align slot timestamp to local timezone (matching `now`) so 7-day habits and
        # daily event windows (e.g. 17:00-20:00) always use local wall-clock time, not UTC.
        slot_local = (
            slot_start.astimezone(now.tzinfo)
            if (now is not None and now.tzinfo is not None and slot_start.tzinfo is not None)
            else slot_start
        )

        # Average baseline across constituent 15-min sub-slots (using timedelta handles midnight)
        sub_vals: list[float] = []
        for k in range(n_sub):
            sub_dt = (slot_local + timedelta(minutes=k * 15)).replace(second=0, microsecond=0)
            sub_vals.append(self.predict_slot_baseline(sub_dt))
        baseline_w = sum(sub_vals) / len(sub_vals)

        # Short-term nowcast blending if current_load_w and now are provided
        pred_w = baseline_w
        if now is not None and current_load_w is not None:
            lead_hours = max(0.0, (slot_local - now).total_seconds() / 3600.0)
            if lead_hours < 4.0:
                w_now = DEFAULT_NOWCAST_WEIGHT_0 * math.exp(
                    -lead_hours / DEFAULT_NOWCAST_TAU_HOURS
                )
                pred_w = w_now * max(0.0, float(current_load_w)) + (1.0 - w_now) * baseline_w

        # Apply active event modifiers (today-only, date-bounded, or all_days for Vacation Mode)
        if active_modifiers:
            now_date = now.date() if now is not None else None
            slot_date = slot_local.date()
            for mod in active_modifiers:
                if _modifier_applies_to_date(mod, slot_date, now_date) and _modifier_applies_to_hour(
                    mod, slot_local.hour
                ):
                    if mod.override_w is not None:
                        pred_w = float(mod.override_w)
                    else:
                        floor_w = min(pred_w, max(0.0, float(mod.min_load_w)))
                        pred_w = max(floor_w, pred_w * mod.scale_factor + mod.delta_w)

        return max(0.0, pred_w)

    def forecast_horizon(
        self,
        slot_intervals: list[tuple[datetime, datetime]],
        now: datetime | None = None,
        current_load_w: float | None = None,
        active_modifiers: list[LoadModifier] | None = None,
    ) -> list[float]:
        """Generate aligned gross load forecasts (W) for every (start, end) interval."""
        return [
            self.forecast_interval(
                start,
                end,
                now=now,
                current_load_w=current_load_w,
                active_modifiers=active_modifiers,
            )
            for start, end in slot_intervals
        ]

    def to_dict(self) -> dict[str, Any]:
        """Serialize compactly for HA .storage/ and portable JSON backup."""
        payload: dict[str, Any] = {
            "window_weeks": self._window_weeks,
            "bootstrapped": self._bootstrapped,
            "dow": [[s.to_list() for s in day] for day in self._dow],
            "weekday_prior": [s.to_list() for s in self._weekday_prior],
            "weekend_prior": [s.to_list() for s in self._weekend_prior],
            "base_dow": [[s.to_list() for s in day] for day in self._base_dow],
            "base_weekday_prior": [s.to_list() for s in self._base_weekday_prior],
            "base_weekend_prior": [s.to_list() for s in self._base_weekend_prior],
            "recent_days": {
                d: {str(idx): round(val, 2) for idx, val in sorted(slots.items())}
                for d, slots in sorted(self._recent_days.items())
                if slots
            },
            "day_flags": self.get_all_day_flags(),
        }
        if self._first_live_ts is not None:
            payload["first_live_ts"] = self._first_live_ts
        return payload

    def load_dict(self, data: dict[str, Any]) -> None:
        """Restore habit state from persisted dict (validating dimensions)."""
        if not isinstance(data, dict):
            raise ValueError("Habit data must be a dict")

        dow_raw = data.get("dow")
        if not isinstance(dow_raw, list) or len(dow_raw) != 7:
            raise ValueError("Habit 'dow' must be a list of 7 days")

        new_dow: list[list[_SlotStats]] = []
        for day_raw in dow_raw:
            if not isinstance(day_raw, list) or len(day_raw) != SLOTS_PER_DAY_15M:
                raise ValueError(f"Each day must have {SLOTS_PER_DAY_15M} slots")
            new_dow.append([_SlotStats.from_list(item) for item in day_raw])

        wk_raw = data.get("weekday_prior")
        we_raw = data.get("weekend_prior")
        new_wk = (
            [_SlotStats.from_list(item) for item in wk_raw]
            if isinstance(wk_raw, list) and len(wk_raw) == SLOTS_PER_DAY_15M
            else [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)]
        )
        new_we = (
            [_SlotStats.from_list(item) for item in we_raw]
            if isinstance(we_raw, list) and len(we_raw) == SLOTS_PER_DAY_15M
            else [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)]
        )

        self._dow = new_dow
        self._weekday_prior = new_wk
        self._weekend_prior = new_we
        self._bootstrapped = bool(data.get("bootstrapped", False))
        raw_first_live = data.get("first_live_ts")
        self._first_live_ts = float(raw_first_live) if raw_first_live is not None else None
        if "window_weeks" in data:
            self.habit_window_weeks = int(data["window_weeks"])

        # Parse optional per-date retroactive flags
        parsed_flags: dict[str, dict[str, bool]] = {}
        raw_flags = data.get("day_flags")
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
        self._day_flags = parsed_flags

        # Parse optional base EWMA + recent daily log (backward-compatible with legacy payloads)
        base_dow_raw = data.get("base_dow")
        has_valid_base = (
            isinstance(base_dow_raw, list)
            and len(base_dow_raw) == 7
            and all(
                isinstance(d, list) and len(d) == SLOTS_PER_DAY_15M for d in base_dow_raw
            )
        )
        if has_valid_base:
            self._base_dow = [
                [_SlotStats.from_list(item) for item in day_raw] for day_raw in base_dow_raw
            ]
            base_wk_raw = data.get("base_weekday_prior")
            base_we_raw = data.get("base_weekend_prior")
            self._base_weekday_prior = (
                [_SlotStats.from_list(item) for item in base_wk_raw]
                if isinstance(base_wk_raw, list) and len(base_wk_raw) == SLOTS_PER_DAY_15M
                else [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)]
            )
            self._base_weekend_prior = (
                [_SlotStats.from_list(item) for item in base_we_raw]
                if isinstance(base_we_raw, list) and len(base_we_raw) == SLOTS_PER_DAY_15M
                else [_SlotStats() for _ in range(SLOTS_PER_DAY_15M)]
            )
            parsed_recent: dict[str, dict[int, float]] = {}
            raw_recent = data.get("recent_days")
            if isinstance(raw_recent, dict):
                for day_str, slot_map in raw_recent.items():
                    try:
                        date.fromisoformat(str(day_str))
                    except ValueError:
                        continue
                    if not isinstance(slot_map, dict):
                        continue
                    day_slots: dict[int, float] = {}
                    for k_raw, v_raw in slot_map.items():
                        try:
                            idx = int(k_raw)
                            val = float(v_raw)
                        except (TypeError, ValueError):
                            continue
                        if 0 <= idx < SLOTS_PER_DAY_15M and math.isfinite(val):
                            day_slots[idx] = max(0.0, val)
                    if day_slots:
                        parsed_recent[str(day_str)] = day_slots
            self._recent_days = parsed_recent
            self._rebuild_from_base()
        else:
            self._base_dow = [
                [_SlotStats(s.mean_w, s.var_w2, s.count) for s in day] for day in self._dow
            ]
            self._base_weekday_prior = [
                _SlotStats(s.mean_w, s.var_w2, s.count) for s in self._weekday_prior
            ]
            self._base_weekend_prior = [
                _SlotStats(s.mean_w, s.var_w2, s.count) for s in self._weekend_prior
            ]
            self._recent_days = {}

        self._dirty = False


# ---------------------------------------------------------------------------
# Pure-Python Home Assistant Recorder History / Statistics Backfill Helpers
# ---------------------------------------------------------------------------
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
    merged: dict[int, dict[str, float]] = {}
    if statistics:
        merged = bucket_statistics_to_15m(
            statistics, sensor_config.entity_units, start_time, end_time
        )
    if state_history:
        p1_hold_caps = {
            e: _DEFAULT_P1_MAX_HOLD_SECONDS
            for e in (
                sensor_config.p1_net_entity,
                sensor_config.p1_import_entity,
                sensor_config.p1_export_entity,
            )
            if e
        }
        hist_slots = bucket_state_history_to_15m(
            state_history,
            sensor_config.entity_units,
            start_time,
            end_time,
            entity_max_hold_seconds=p1_hold_caps,
        )
        for slot_epoch, ent_map in hist_slots.items():
            merged.setdefault(slot_epoch, {}).update(ent_map)

    if not merged:
        return []

    tz = local_tz or end_time.tzinfo or UTC
    p1_net_ent = sensor_config.p1_net_entity
    p1_imp_ent = sensor_config.p1_import_entity
    p1_exp_ent = sensor_config.p1_export_entity
    pv_ent = sensor_config.pv_entity
    batt_signed_ents = sensor_config.battery_power_entities
    batt_ch_ents = sensor_config.battery_charge_entities
    batt_dis_ents = sensor_config.battery_discharge_entities

    samples: list[tuple[datetime, float]] = []
    for slot_epoch in sorted(merged.keys()):
        row_map = merged[slot_epoch]
        if p1_net_ent and p1_net_ent in row_map:
            p1_net = row_map[p1_net_ent]
        elif (p1_imp_ent and p1_imp_ent in row_map) or (
            p1_exp_ent and p1_exp_ent in row_map
        ):
            p1_net = row_map.get(p1_imp_ent or "", 0.0) - row_map.get(p1_exp_ent or "", 0.0)
        else:
            continue

        pv_w = row_map.get(pv_ent, 0.0) if pv_ent else 0.0
        batt_signed = (
            sum(row_map.get(e, 0.0) for e in batt_signed_ents)
            if batt_signed_ents
            else None
        )
        batt_ch = sum(row_map.get(e, 0.0) for e in batt_ch_ents)
        batt_dis = sum(row_map.get(e, 0.0) for e in batt_dis_ents)

        bd = reconstruct_gross_load(
            p1_net_w=p1_net,
            pv_w=pv_w,
            battery_signed_w=batt_signed,
            battery_charge_w=batt_ch,
            battery_discharge_w=batt_dis,
            invert_battery_sign=sensor_config.invert_battery_sign,
            pv_coupling_mode=sensor_config.pv_coupling_mode,
        )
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
) -> dict[str, dict[str, dict[str, Any]]]:
    """Reconstruct 15-minute chart history slots grouped by local calendar day."""
    units = config.entity_units
    kinds = config.entity_kinds
    merged: dict[int, dict[str, float]] = {}
    if statistics:
        merged = bucket_statistics_to_15m(
            statistics, units, start_time, end_time, entity_kinds=kinds
        )
    if state_history:
        p1_hold_caps = {
            e: _DEFAULT_P1_MAX_HOLD_SECONDS
            for e in (
                config.sensors.p1_net_entity,
                config.sensors.p1_import_entity,
                config.sensors.p1_export_entity,
            )
            if e
        }
        hist_slots = bucket_state_history_to_15m(
            state_history,
            units,
            start_time,
            end_time,
            entity_kinds=kinds,
            entity_max_hold_seconds=p1_hold_caps,
        )
        for slot_epoch, ent_map in hist_slots.items():
            merged.setdefault(slot_epoch, {}).update(ent_map)

    if not merged:
        return {}

    tz = local_tz or end_time.tzinfo or UTC
    sensors = config.sensors
    p1_net_ent = sensors.p1_net_entity
    p1_imp_ent = sensors.p1_import_entity
    p1_exp_ent = sensors.p1_export_entity
    pv_ent = sensors.pv_entity
    batt_signed_ents = sensors.battery_power_entities
    batt_ch_ents = sensors.battery_charge_entities
    batt_dis_ents = sensors.battery_discharge_entities
    soc_ents = config.battery_soc_entities
    price_buy_ent = config.price_buy_entity
    price_sell_ent = config.price_sell_entity

    by_day: dict[str, dict[str, dict[str, Any]]] = {}
    for slot_epoch in sorted(merged.keys()):
        row_map = merged[slot_epoch]
        if p1_net_ent and p1_net_ent in row_map:
            p1_net = row_map[p1_net_ent]
        elif (p1_imp_ent and p1_imp_ent in row_map) or (
            p1_exp_ent and p1_exp_ent in row_map
        ):
            p1_net = row_map.get(p1_imp_ent or "", 0.0) - row_map.get(p1_exp_ent or "", 0.0)
        else:
            continue

        pv_w = row_map.get(pv_ent, 0.0) if pv_ent else 0.0
        batt_signed = (
            sum(row_map.get(e, 0.0) for e in batt_signed_ents)
            if batt_signed_ents
            else None
        )
        batt_ch = sum(row_map.get(e, 0.0) for e in batt_ch_ents)
        batt_dis = sum(row_map.get(e, 0.0) for e in batt_dis_ents)
        bd = reconstruct_gross_load(
            p1_net_w=p1_net,
            pv_w=pv_w,
            battery_signed_w=batt_signed,
            battery_charge_w=batt_ch,
            battery_discharge_w=batt_dis,
            invert_battery_sign=sensors.invert_battery_sign,
            pv_coupling_mode=sensors.pv_coupling_mode,
        )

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
        by_day.setdefault(day_str, {})[key] = slot_dict

    return by_day


def _is_protected_live_chart_slot(slot: Mapping[str, Any] | None) -> bool:
    """Return True if an existing chart slot is live SolixFlow telemetry that must not be overwritten."""
    if slot is None:
        return False
    if slot.get("placeholder"):
        return False
    source = slot.get("source")
    if source == "live":
        return True
    if source == "backfill":
        return False
    # Legacy persisted slots (prior to `source` tagging): preserve slots with real telemetry
    # while allowing backfill to replace all-zero idle price placeholders.
    return bool(
        slot.get("action") != "idle"
        or slot.get("grid_import_w", 0) != 0
        or slot.get("solar_charge_w", 0) != 0
        or slot.get("grid_charge_w", 0) != 0
        or slot.get("self_consumption_w", 0) != 0
        or slot.get("export_w", 0) != 0
    )


def merge_chart_history_slots(
    existing_history: dict[str, dict[str, dict[str, Any]]],
    backfilled_history: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> int:
    """Idempotently merge Recorder-backfilled chart slots into `existing_history`.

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
                if (
                    existing.get("placeholder") or not candidate.get("buy_price")
                ) and existing.get("buy_price"):
                    candidate["buy_price"] = existing["buy_price"]
                if (
                    existing.get("placeholder") or not candidate.get("sell_price")
                ) and existing.get("sell_price"):
                    candidate["sell_price"] = existing["sell_price"]
                if existing == candidate:
                    continue
            day_map[key] = candidate
            changed += 1
    return changed
