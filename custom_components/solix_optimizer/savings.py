"""Persisted multi-period euro savings tracker (today, week, month, year, lifetime)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any


@dataclass(slots=True)
class DailySavingsBucket:
    """Accumulated realized and shadow-simulated euro savings for a single calendar day."""

    net_eur: float = 0.0
    gross_eur: float = 0.0
    degradation_eur: float = 0.0
    shadow_simulated_eur: float = 0.0
    charge_kwh: float = 0.0
    discharge_kwh: float = 0.0
    intervals: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": round(self.net_eur, 5),
            "gross": round(self.gross_eur, 5),
            "deg": round(self.degradation_eur, 5),
            "shadow": round(self.shadow_simulated_eur, 5),
            "ch_kwh": round(self.charge_kwh, 4),
            "dis_kwh": round(self.discharge_kwh, 4),
            "n": self.intervals,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DailySavingsBucket:
        if not isinstance(data, dict):
            return cls()
        return cls(
            net_eur=float(data.get("net", 0.0)),
            gross_eur=float(data.get("gross", 0.0)),
            degradation_eur=float(data.get("deg", 0.0)),
            shadow_simulated_eur=float(data.get("shadow", 0.0)),
            charge_kwh=max(0.0, float(data.get("ch_kwh", 0.0))),
            discharge_kwh=max(0.0, float(data.get("dis_kwh", 0.0))),
            intervals=max(0, int(data.get("n", 0))),
        )


@dataclass(slots=True)
class PeriodSummary:
    """Aggregated savings summary over a calendar period."""

    net_eur: float = 0.0
    gross_eur: float = 0.0
    degradation_eur: float = 0.0
    shadow_simulated_eur: float = 0.0
    charge_kwh: float = 0.0
    discharge_kwh: float = 0.0

    def to_attributes(self) -> dict[str, float]:
        return {
            "gross_savings_eur": round(self.gross_eur, 2),
            "degradation_cost_eur": round(self.degradation_eur, 2),
            "shadow_simulated_eur": round(self.shadow_simulated_eur, 2),
            "battery_charged_kwh": round(self.charge_kwh, 2),
            "battery_discharged_kwh": round(self.discharge_kwh, 2),
        }


class SavingsTracker:
    """Tracks realized vs. counterfactual no-battery euro savings across periods.

    Automatically compacts daily buckets older than 400 days into `_archived` so the
    `.storage/` JSON file stays bounded (~15 KB) forever on Raspberry Pi SD cards
    while keeping `summary_total()` 100% exact across multi-year operation.
    """

    _RETENTION_DAYS = 400

    def __init__(self) -> None:
        self._daily: dict[str, DailySavingsBucket] = {}
        self._archived: DailySavingsBucket = DailySavingsBucket()
        self._dirty: bool = False

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def mark_saved(self) -> None:
        self._dirty = False

    def _compact_old_days(self, ref_date: date) -> None:
        """Roll daily buckets from prior years (> 400 days old) into `_archived`."""
        cutoff = ref_date - timedelta(days=self._RETENTION_DAYS)
        jan1_this_year = date(ref_date.year, 1, 1)
        safe_cutoff = min(cutoff, jan1_this_year - timedelta(days=1))
        to_archive: list[str] = []
        for day_str, bucket in self._daily.items():
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                continue
            if d <= safe_cutoff:
                self._archived.net_eur += bucket.net_eur
                self._archived.gross_eur += bucket.gross_eur
                self._archived.degradation_eur += bucket.degradation_eur
                self._archived.shadow_simulated_eur += bucket.shadow_simulated_eur
                self._archived.charge_kwh += bucket.charge_kwh
                self._archived.discharge_kwh += bucket.discharge_kwh
                self._archived.intervals += bucket.intervals
                to_archive.append(day_str)
        for k in to_archive:
            del self._daily[k]

    def record_interval(
        self,
        slot_start: datetime,
        duration_hours: float,
        p1_net_w: float,
        reconstructed_load_w: float,
        pv_ac_w: float,
        battery_charge_w: float,
        battery_discharge_w: float,
        buy_price: float,
        sell_price: float,
        degradation_cost_eur_kwh: float,
        shadow_mode: bool = False,
        shadow_planned_savings_eur: float = 0.0,
    ) -> float:
        """Record one completed interval and return net realized savings (€) for that slot.

        Compares actual metered grid cost + battery degradation against the
        counterfactual baseline cost (if the battery had not charged/discharged).
        """
        dt = max(0.0, float(duration_hours))
        if dt <= 0:
            return 0.0

        slot_date = slot_start.date()
        day_key = slot_date.isoformat()
        bucket = self._daily.setdefault(day_key, DailySavingsBucket())

        # Actual metered grid energy (kWh)
        p1_imp_kwh = max(0.0, float(p1_net_w)) * dt / 1000.0
        p1_exp_kwh = max(0.0, -float(p1_net_w)) * dt / 1000.0
        ch_kwh = max(0.0, float(battery_charge_w)) * dt / 1000.0
        dis_kwh = max(0.0, float(battery_discharge_w)) * dt / 1000.0

        eff_sell = min(float(sell_price), float(buy_price))
        actual_energy_cost = float(buy_price) * p1_imp_kwh - eff_sell * p1_exp_kwh
        deg_cost = max(0.0, float(degradation_cost_eur_kwh)) * (ch_kwh + dis_kwh)

        # Counterfactual baseline without battery: net_base = load - pv_ac
        base_net_w = max(0.0, float(reconstructed_load_w)) - max(0.0, float(pv_ac_w))
        base_imp_kwh = max(0.0, base_net_w) * dt / 1000.0
        base_exp_kwh = max(0.0, -base_net_w) * dt / 1000.0
        baseline_cost = float(buy_price) * base_imp_kwh - eff_sell * base_exp_kwh

        gross_savings = baseline_cost - actual_energy_cost
        net_savings = gross_savings - deg_cost

        bucket.gross_eur += gross_savings
        bucket.degradation_eur += deg_cost
        bucket.net_eur += net_savings
        bucket.charge_kwh += ch_kwh
        bucket.discharge_kwh += dis_kwh
        bucket.intervals += 1

        if shadow_mode:
            bucket.shadow_simulated_eur += float(shadow_planned_savings_eur)

        if len(self._daily) > self._RETENTION_DAYS + 30:
            self._compact_old_days(slot_date)

        self._dirty = True
        return net_savings

    def _aggregate_range(
        self,
        start_date: date | None,
        end_date: date | None,
        include_archived: bool = False,
    ) -> PeriodSummary:
        summary = PeriodSummary()
        if include_archived:
            summary.net_eur += self._archived.net_eur
            summary.gross_eur += self._archived.gross_eur
            summary.degradation_eur += self._archived.degradation_eur
            summary.shadow_simulated_eur += self._archived.shadow_simulated_eur
            summary.charge_kwh += self._archived.charge_kwh
            summary.discharge_kwh += self._archived.discharge_kwh
        for day_str, bucket in self._daily.items():
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                continue
            if start_date is not None and d < start_date:
                continue
            if end_date is not None and d > end_date:
                continue
            summary.net_eur += bucket.net_eur
            summary.gross_eur += bucket.gross_eur
            summary.degradation_eur += bucket.degradation_eur
            summary.shadow_simulated_eur += bucket.shadow_simulated_eur
            summary.charge_kwh += bucket.charge_kwh
            summary.discharge_kwh += bucket.discharge_kwh
        return summary

    def summary_today(self, ref_date: date) -> PeriodSummary:
        return self._aggregate_range(ref_date, ref_date)

    def summary_week(self, ref_date: date) -> PeriodSummary:
        """ISO calendar week (Monday through Sunday containing ref_date)."""
        monday = ref_date - timedelta(days=ref_date.weekday())
        sunday = monday + timedelta(days=6)
        return self._aggregate_range(monday, sunday)

    def summary_month(self, ref_date: date) -> PeriodSummary:
        first_day = ref_date.replace(day=1)
        return self._aggregate_range(first_day, ref_date)

    def summary_year(self, ref_date: date) -> PeriodSummary:
        jan1 = date(ref_date.year, 1, 1)
        return self._aggregate_range(jan1, ref_date)

    def summary_total(self) -> PeriodSummary:
        return self._aggregate_range(None, None, include_archived=True)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "daily": {k: v.to_dict() for k, v in sorted(self._daily.items())},
        }
        if self._archived.intervals > 0:
            out["archived"] = self._archived.to_dict()
        return out

    def load_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            raise ValueError("Savings data must be a dict")
        daily_raw = data.get("daily", {})
        if not isinstance(daily_raw, dict):
            raise ValueError("Savings 'daily' must be a dict")
        parsed: dict[str, DailySavingsBucket] = {}
        for day_str, bucket_raw in daily_raw.items():
            # Validate ISO date key
            date.fromisoformat(str(day_str))
            parsed[str(day_str)] = DailySavingsBucket.from_dict(bucket_raw)
        self._daily = parsed
        self._archived = DailySavingsBucket.from_dict(data.get("archived", {}))
        self._dirty = False
