"""Hierarchical 7-day-of-week rolling EWMA habit load forecaster.

Learns household gross electricity consumption per 15-minute slot for each individual
day of the week (Monday..Sunday, 7 x 96 = 672 slots) with Empirical Bayes shrinkage
toward pooled weekday/weekend priors during cold start.

Explicitly reconstructs true gross household load by stripping out live and historical
battery AC charge/discharge power and AC-coupled PV generation from the P1 meter.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import (
    DEFAULT_FALLBACK_LOAD_W,
    DEFAULT_HABIT_WINDOW_WEEKS,
    DEFAULT_NOWCAST_TAU_HOURS,
    DEFAULT_NOWCAST_WEIGHT_0,
    DEFAULT_OUTLIER_SIGMA_K,
    DEFAULT_SHRINKAGE_N0,
    MAX_HABIT_WINDOW_WEEKS,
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


def _modifier_applies_to_hour(mod: LoadModifier, hour: int) -> bool:
    """Return True if a modifier's [start_hour, end_hour) window covers `hour`."""
    if not mod.active:
        return False
    start = mod.start_hour % 24
    end = mod.end_hour % 24
    if start == end:
        return True  # Full 24-hour modifier (e.g., Away Today)
    if start < end:
        return start <= hour < end
    # Wraps past midnight (e.g., 22:00 -> 02:00)
    return hour >= start or hour < end


class HabitForecaster:
    """7-day-of-week hierarchical EWMA household load forecaster."""

    def __init__(
        self,
        habit_window_weeks: int = DEFAULT_HABIT_WINDOW_WEEKS,
        outlier_sigma_k: float = DEFAULT_OUTLIER_SIGMA_K,
        shrinkage_n0: float = DEFAULT_SHRINKAGE_N0,
        fallback_load_w: float = DEFAULT_FALLBACK_LOAD_W,
    ) -> None:
        self._window_weeks = max(
            MIN_HABIT_WINDOW_WEEKS, min(MAX_HABIT_WINDOW_WEEKS, int(habit_window_weeks))
        )
        self._alpha = habit_window_to_alpha(self._window_weeks)
        self._outlier_k = float(outlier_sigma_k)
        self._shrinkage_n0 = float(shrinkage_n0)
        self._fallback_load_w = float(fallback_load_w)

        # 7 individual days (0=Mon .. 6=Sun), each with 96 15-min slots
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
        self._bootstrapped: bool = False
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
    def total_observations(self) -> int:
        return sum(s.count for day in self._dow for s in day)

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def mark_saved(self) -> None:
        self._dirty = False

    def mark_bootstrapped(self) -> None:
        self._bootstrapped = True
        self._dirty = True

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
            for mod in active_modifiers:
                if mod.pause_habit_learning and _modifier_applies_to_hour(mod, slot_start.hour):
                    return False

        dow = slot_start.weekday()
        idx = slot_index_15m(slot_start)
        val = max(0.0, float(gross_load_w))

        self._dow[dow][idx].update(val, self._alpha, self._outlier_k)
        # Pooled prior updates slightly slower (more samples per week)
        prior_alpha = self._alpha * 0.5
        if dow < 5:
            self._weekday_prior[idx].update(val, prior_alpha, self._outlier_k)
        else:
            self._weekend_prior[idx].update(val, prior_alpha, self._outlier_k)

        self._dirty = True
        return True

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

        # Average baseline across constituent 15-min sub-slots
        sub_vals: list[float] = []
        base_minutes = slot_local.hour * 60 + slot_local.minute
        for k in range(n_sub):
            total_min = (base_minutes + k * 15) % (24 * 60)
            sub_dt = slot_local.replace(hour=total_min // 60, minute=total_min % 60, second=0)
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

        # Apply active event modifiers (today-only by default, or all_days for Vacation Mode)
        if active_modifiers:
            is_today = now is None or (slot_local.date() == now.date())
            for mod in active_modifiers:
                if (mod.all_days or is_today) and _modifier_applies_to_hour(mod, slot_local.hour):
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
        return {
            "window_weeks": self._window_weeks,
            "bootstrapped": self._bootstrapped,
            "dow": [[s.to_list() for s in day] for day in self._dow],
            "weekday_prior": [s.to_list() for s in self._weekday_prior],
            "weekend_prior": [s.to_list() for s in self._weekend_prior],
        }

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
        if "window_weeks" in data:
            self.habit_window_weeks = int(data["window_weeks"])
        self._dirty = False
