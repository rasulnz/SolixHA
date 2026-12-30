"""Hierarchical 7-day-of-week rolling EWMA habit load forecaster.

Learns household gross electricity consumption per 15-minute slot for each individual
day of the week (Monday..Sunday, 7 x 96 = 672 slots) with Empirical Bayes shrinkage
toward pooled weekday/weekend priors during cold start.

Explicitly reconstructs true gross household load by stripping out live and historical
battery AC charge/discharge power and AC-coupled PV generation from the P1 meter.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .chart_history import build_chart_history_slot  # noqa: F401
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
        *,
        is_backfilled: bool = False,
        slot_source: str | None = None,
    ) -> bool:
        """Record a completed 15-min gross load observation.

        Returns False and skips EWMA update if the slot is marked as backfilled,
        interpolated, or missing, or if an active one-shot LoadModifier with
        pause_habit_learning=True covers this slot (e.g. 'No Cooking Tonight'
        or 'Away Today'), protecting the long-term weekly habit baseline.
        """
        if is_backfilled or slot_source in ("backfill", "interpolated", "missing"):
            return False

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


# Backward-compatible lazy re-exports for Recorder backfill symbols moved to `backfill.py`
_BACKFILL_EXPORTS = frozenset(
    {
        "BackfillSensorConfig",
        "ChartHistoryBackfillConfig",
        "backfill_forecaster_from_recorder_data",
        "bucket_state_history_to_15m",
        "bucket_statistics_to_15m",
        "entities_needing_state_history_fallback",
        "interpolate_short_chart_history_gaps",
        "merge_chart_history_slots",
        "reconstruct_backfill_samples",
        "reconstruct_chart_history_slots",
    }
)


def __getattr__(name: str) -> Any:
    if name in _BACKFILL_EXPORTS:
        from . import backfill

        return getattr(backfill, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
