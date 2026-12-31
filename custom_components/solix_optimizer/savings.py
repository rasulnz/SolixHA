"""Persisted multi-period euro savings tracker (today, week, month, year, lifetime)."""

from __future__ import annotations

import calendar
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

    SD-card friendly retention:
    - Keeps exact daily buckets for the last 400 days (~45 KB JSON) so users can browse
      any individual day or week over the past year+.
    - Automatically compacts daily buckets older than 400 days into compact `"YYYY-MM"`
      monthly buckets (~110 bytes/month = ~13 KB per 10 years!) so historical months,
      years, and lifetime totals stay 100% browsable and exact forever on Raspberry Pi SD cards.
    """

    _RETENTION_DAYS = 400

    def __init__(self) -> None:
        self._daily: dict[str, DailySavingsBucket] = {}
        self._monthly: dict[str, DailySavingsBucket] = {}
        self._archived: DailySavingsBucket = DailySavingsBucket()
        self._dirty: bool = False

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def mark_saved(self) -> None:
        self._dirty = False

    @staticmethod
    def _add_bucket(target: DailySavingsBucket | PeriodSummary, src: DailySavingsBucket) -> None:
        target.net_eur += src.net_eur
        target.gross_eur += src.gross_eur
        target.degradation_eur += src.degradation_eur
        target.shadow_simulated_eur += src.shadow_simulated_eur
        target.charge_kwh += src.charge_kwh
        target.discharge_kwh += src.discharge_kwh
        if isinstance(target, DailySavingsBucket):
            target.intervals += src.intervals

    def _compact_old_days(self, ref_date: date) -> None:
        """Roll daily buckets older than 400 days into compact YYYY-MM monthly buckets."""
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
                month_key = f"{d.year:04d}-{d.month:02d}"
                m_bucket = self._monthly.setdefault(month_key, DailySavingsBucket())
                self._add_bucket(m_bucket, bucket)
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
            self._add_bucket(summary, self._archived)
            for m_bucket in self._monthly.values():
                self._add_bucket(summary, m_bucket)
        for day_str, bucket in self._daily.items():
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                continue
            if start_date is not None and d < start_date:
                continue
            if end_date is not None and d > end_date:
                continue
            self._add_bucket(summary, bucket)
        return summary

    def _aggregate_month(self, year: int, month: int) -> PeriodSummary:
        """Aggregate a specific calendar month across both daily and compacted monthly buckets."""
        summary = PeriodSummary()
        month_key = f"{year:04d}-{month:02d}"
        if month_key in self._monthly:
            self._add_bucket(summary, self._monthly[month_key])
        for day_str, bucket in self._daily.items():
            if day_str.startswith(month_key):
                self._add_bucket(summary, bucket)
        return summary

    def _aggregate_year(self, year: int) -> PeriodSummary:
        """Aggregate a specific calendar year across both daily and compacted monthly buckets."""
        summary = PeriodSummary()
        prefix = f"{year:04d}-"
        for m_key, m_bucket in self._monthly.items():
            if m_key.startswith(prefix):
                self._add_bucket(summary, m_bucket)
        for day_str, bucket in self._daily.items():
            if day_str.startswith(prefix):
                self._add_bucket(summary, bucket)
        return summary

    def summary_today(self, ref_date: date) -> PeriodSummary:
        return self._aggregate_range(ref_date, ref_date)

    def summary_week(self, ref_date: date) -> PeriodSummary:
        """ISO calendar week (Monday through Sunday containing ref_date)."""
        monday = ref_date - timedelta(days=ref_date.weekday())
        sunday = monday + timedelta(days=6)
        return self._aggregate_range(monday, sunday)

    def summary_month(self, ref_date: date) -> PeriodSummary:
        return self._aggregate_month(ref_date.year, ref_date.month)

    def summary_year(self, ref_date: date) -> PeriodSummary:
        return self._aggregate_year(ref_date.year)

    def summary_total(self) -> PeriodSummary:
        return self._aggregate_range(None, None, include_archived=True)

    def earliest_date(self) -> date | None:
        """Return the earliest calendar date with recorded savings data, or None if empty."""
        earliest: date | None = None
        for day_str, bucket in self._daily.items():
            if bucket.intervals <= 0 and bucket.net_eur == 0.0 and bucket.shadow_simulated_eur == 0.0:
                continue
            try:
                d = date.fromisoformat(day_str)
            except ValueError:
                continue
            if earliest is None or d < earliest:
                earliest = d
        for month_str, bucket in self._monthly.items():
            if bucket.intervals <= 0 and bucket.net_eur == 0.0 and bucket.shadow_simulated_eur == 0.0:
                continue
            try:
                d = date.fromisoformat(f"{month_str}-01")
            except ValueError:
                continue
            if earliest is None or d < earliest:
                earliest = d
        return earliest

    def max_browse_offset(self, ref_date: date, period: str = "month") -> int:
        """Maximum allowed backward offset so users cannot browse before recorded data."""
        earliest = self.earliest_date()
        if earliest is None or earliest >= ref_date:
            return 0
        p = period.lower()
        if p == "month":
            cur_m = ref_date.year * 12 + (ref_date.month - 1)
            ear_m = earliest.year * 12 + (earliest.month - 1)
            return max(0, cur_m - ear_m)
        if p == "year":
            return max(0, ref_date.year - earliest.year)
        if p == "years":
            return 0
        if p == "day":
            return min(self._RETENTION_DAYS, max(0, (ref_date - earliest).days))
        if p == "week":
            cur_mon = ref_date - timedelta(days=ref_date.weekday())
            ear_mon = earliest - timedelta(days=earliest.weekday())
            return min(57, max(0, (cur_mon - ear_mon).days // 7))
        return 0

    def browse_period(
        self,
        ref_date: date,
        period: str = "month",
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return browsable savings summary & natural breakdown for Month/Year/Years + offset."""
        p = period.lower() if period.lower() in ("month", "year", "years", "day", "week") else "month"
        max_off = self.max_browse_offset(ref_date, p)
        off = max(0, min(int(offset), max_off))
        earliest = self.earliest_date()
        recent: list[dict[str, Any]] = []

        if p == "month":
            total_m = (ref_date.year * 12 + (ref_date.month - 1)) - off
            y, m0 = divmod(total_m, 12)
            m = m0 + 1
            m_date = date(y, m, 1)
            label = (
                f"This Month ({m_date.strftime('%B %Y')})"
                if off == 0
                else (f"Last Month ({m_date.strftime('%B %Y')})" if off == 1 else m_date.strftime("%B %Y"))
            )
            summary = self._aggregate_month(y, m)
            if earliest is not None:
                has_daily = any(k.startswith(f"{y:04d}-{m:02d}-") for k in self._daily)
                if has_daily:
                    num_days = calendar.monthrange(y, m)[1]
                    max_d = min(num_days, ref_date.day) if (y == ref_date.year and m == ref_date.month) else num_days
                    min_d = earliest.day if (y == earliest.year and m == earliest.month) else 1
                    for day_num in range(max_d, min_d - 1, -1):
                        d = date(y, m, day_num)
                        s = self._aggregate_range(d, d)
                        recent.append({"label": d.isoformat(), "summary": s})
        elif p == "year":
            y = ref_date.year - off
            label = f"This Year ({y})" if off == 0 else (f"Last Year ({y})" if off == 1 else str(y))
            summary = self._aggregate_year(y)
            if earliest is not None:
                max_m = ref_date.month if y == ref_date.year else 12
                min_m = earliest.month if y == earliest.year else 1
                for m_num in range(max_m, min_m - 1, -1):
                    s = self._aggregate_month(y, m_num)
                    recent.append({"label": f"{y:04d}-{m_num:02d}", "summary": s})
        elif p == "years":
            label = "All Years"
            summary = self.summary_total()
            if earliest is not None:
                for yr in range(ref_date.year, earliest.year - 1, -1):
                    s = self._aggregate_year(yr)
                    recent.append({"label": str(yr), "summary": s})
        elif p == "day":
            target = ref_date - timedelta(days=off)
            if off == 0:
                label = f"Today ({target.strftime('%a %d %b %Y')})"
            elif off == 1:
                label = f"Yesterday ({target.strftime('%a %d %b %Y')})"
            else:
                label = target.strftime("%a %d %b %Y")
            summary = self._aggregate_range(target, target)
            for k in range(7):
                d = target - timedelta(days=k)
                if k > 0 and (earliest is None or d < earliest):
                    break
                s = self._aggregate_range(d, d)
                r_lbl = (
                    "Today"
                    if d == ref_date
                    else ("Yesterday" if d == ref_date - timedelta(days=1) else d.strftime("%a %d %b"))
                )
                recent.append({"label": r_lbl, "summary": s})
        else:  # week
            cur_mon = ref_date - timedelta(days=ref_date.weekday())
            ear_mon = (earliest - timedelta(days=earliest.weekday())) if earliest else None
            mon = cur_mon - timedelta(weeks=off)
            sun = mon + timedelta(days=6)
            iso_w = mon.isocalendar()[1]
            span = f"W{iso_w:02d} · {mon.strftime('%d %b')}–{sun.strftime('%d %b %Y')}"
            label = f"This Week ({span})" if off == 0 else (f"Last Week ({span})" if off == 1 else span)
            summary = self._aggregate_range(mon, sun)
            for k in range(4):
                w_mon = mon - timedelta(weeks=k)
                if k > 0 and (ear_mon is None or w_mon < ear_mon):
                    break
                w_sun = w_mon + timedelta(days=6)
                w_num = w_mon.isocalendar()[1]
                s = self._aggregate_range(w_mon, w_sun)
                recent.append(
                    {"label": f"W{w_num:02d} ({w_mon.strftime('%d %b')}–{w_sun.strftime('%d %b')})", "summary": s}
                )

        return {
            "period": p,
            "offset": off,
            "max_offset": max_off,
            "label": label,
            "summary": summary,
            "recent": recent,
        }

    def format_browse_markdown(
        self,
        ref_date: date,
        period: str = "month",
        offset: int = 0,
        shadow_mode: bool = False,
    ) -> str:
        """Format a polished Lovelace Markdown summary + natural breakdown table with CSS flex KPI strip and tabular-nums."""
        data = self.browse_period(ref_date, period=period, offset=offset)
        s: PeriodSummary = data["summary"]
        show_shadow = shadow_mode or s.shadow_simulated_eur > 0.005 or any(
            r["summary"].shadow_simulated_eur > 0.005 for r in data["recent"]
        )
        cycled = s.charge_kwh + s.discharge_kwh

        kpi_items = [
            ("Net Savings", f"€{s.net_eur:.2f}", "var(--success-color, #43a047)" if s.net_eur >= 0 else "var(--error-color, #e53935)"),
            ("Gross Savings", f"€{s.gross_eur:.2f}", "var(--primary-text-color)"),
            ("Degradation", f"€{s.degradation_eur:.2f}", "var(--secondary-text-color)"),
            ("Battery Cycled", f"{cycled:.1f} kWh", "var(--primary-text-color)"),
        ]
        if show_shadow:
            kpi_items.append(("Shadow Sim", f"€{s.shadow_simulated_eur:.2f}", "var(--info-color, #0288d1)"))

        kpi_html = "".join(
            f"""
            <div style="background: var(--card-background-color, var(--primary-background-color)); border: 1px solid var(--divider-color, rgba(127,127,127,0.2)); border-radius: 8px; padding: 10px 12px; text-align: center; flex: 1; min-width: 110px;">
              <div style="font-size: 0.8em; color: var(--secondary-text-color); margin-bottom: 2px; text-transform: uppercase; letter-spacing: 0.5px;">{label}</div>
              <div style="font-size: 1.25em; font-weight: 700; color: {color}; font-variant-numeric: tabular-nums;">{val}</div>
            </div>
            """
            for label, val, color in kpi_items
        )

        p = data["period"]
        col0 = "Day" if p == "month" else ("Month" if p == "year" else ("Year" if p == "years" else "Period"))

        if not data["recent"]:
            table_html = '<div style="text-align: center; padding: 16px; color: var(--secondary-text-color); font-style: italic;">No recorded savings history for this period.</div>'
        else:
            headers = [col0, "Net €", ("Shadow €" if show_shadow else "Gross €"), "Cycled kWh"]
            th_html = "".join(
                f'<th style="padding: 10px 12px; text-align: {"left" if i == 0 else "right"}; font-weight: 600; color: var(--primary-text-color); border-bottom: 2px solid var(--divider-color, rgba(127,127,127,0.3));">{h}</th>'
                for i, h in enumerate(headers)
            )
            table_rows = []
            for row in data["recent"]:
                rs: PeriodSummary = row["summary"]
                r_cycled = rs.charge_kwh + rs.discharge_kwh
                val2 = f"€{rs.shadow_simulated_eur:.2f}" if show_shadow else f"€{rs.gross_eur:.2f}"
                tr_cells = [row["label"], f"€{rs.net_eur:.2f}", val2, f"{r_cycled:.1f}"]
                cells_html = "".join(
                    f'<td style="padding: 9px 12px; text-align: {"left" if i == 0 else "right"}; color: var(--primary-text-color); font-variant-numeric: tabular-nums; border-bottom: 1px solid var(--divider-color, rgba(127,127,127,0.15));">{c}</td>'
                    for i, c in enumerate(tr_cells)
                )
                table_rows.append(f"<tr>{cells_html}</tr>")

            table_html = f"""
            <div style="overflow-x: auto; margin-top: 12px;">
              <table style="width: 100%; border-collapse: collapse; font-size: 0.95em;">
                <thead><tr>{th_html}</tr></thead>
                <tbody>{''.join(table_rows)}</tbody>
              </table>
            </div>
            """

        html = f"""
        ### {data['label']}
        <div style="display: flex; flex-direction: column; gap: 12px; padding: 4px 0;">
          <div style="display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between;">
            {kpi_html}
          </div>
          {table_html}
        </div>
        """
        return html.strip()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "daily": {k: v.to_dict() for k, v in sorted(self._daily.items())},
        }
        if self._monthly:
            out["monthly"] = {k: v.to_dict() for k, v in sorted(self._monthly.items())}
        if self._archived.intervals > 0:
            out["archived"] = self._archived.to_dict()
        return out

    def load_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            raise ValueError("Savings data must be a dict")
        daily_raw = data.get("daily", {})
        if not isinstance(daily_raw, dict):
            raise ValueError("Savings 'daily' must be a dict")
        parsed_daily: dict[str, DailySavingsBucket] = {}
        for day_str, bucket_raw in daily_raw.items():
            date.fromisoformat(str(day_str))
            parsed_daily[str(day_str)] = DailySavingsBucket.from_dict(bucket_raw)

        parsed_monthly: dict[str, DailySavingsBucket] = {}
        monthly_raw = data.get("monthly", {})
        if isinstance(monthly_raw, dict):
            for month_str, bucket_raw in monthly_raw.items():
                date.fromisoformat(f"{month_str}-01")
                parsed_monthly[str(month_str)] = DailySavingsBucket.from_dict(bucket_raw)

        self._daily = parsed_daily
        self._monthly = parsed_monthly
        self._archived = DailySavingsBucket.from_dict(data.get("archived", {}))
        self._dirty = False
