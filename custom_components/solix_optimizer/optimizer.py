"""Pure-Python exact deterministic LP battery optimizer.

Uses Exact Convex Piecewise-Linear Dynamic Programming (infimal convolution of
1D convex piecewise-linear Bellman value functions) to solve the multi-period
battery dispatch LP to machine precision with ZERO C/Fortran dependencies
(100% compatible with Home Assistant OS on Alpine/musl Raspberry Pi).

Mathematical formulation per interval t in {0, ..., T-1} (duration dt_t hours):
    min  sum_t dt_t * (buy_t * g_imp_t - sell_t * g_exp_t + c_eff * (p_ch_t + p_dis_t))
         - terminal_price * eta_d * (e_T - E_min)
    s.t. e_{t+1} = e_t + dt_t * (eta_c * p_ch_t - (1 / eta_d) * p_dis_t)
         g_imp_t - g_exp_t = (load_t - solar_t) + p_ch_t - p_dis_t
         E_min <= e_t <= E_max
         0 <= p_ch_t <= P_max_ch
         0 <= p_dis_t <= P_max_dis  (capped to max(0, load_t - solar_t) if export disabled)
         p_ch_t * p_dis_t = 0       (no simultaneous charge & discharge)
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .const import (
    ACTION_CHARGE,
    ACTION_DISCHARGE_EXPORT,
    ACTION_IDLE,
    ACTION_SELF_CONSUMPTION,
)
from .models import OptimizationInput, OptimizationResult, ScheduleSlot

_EPS = 1e-11
_POWER_EPS_W = 5.0  # Threshold below which power is classified as idle


@dataclass(slots=True)
class _PLFunc:
    """Convex piecewise-linear function on [x0, x0 + sum(widths)].

    Represented by starting point (x0, y0) and a list of (width, slope) segments
    sorted in non-decreasing order of slope.
    """

    x0: float
    y0: float
    segments: list[tuple[float, float]]  # (width > 0, slope)

    @property
    def x_end(self) -> float:
        return self.x0 + sum(w for w, _ in self.segments)

    def evaluate(self, x: float) -> float:
        """Evaluate the piecewise-linear function at x (clamped to domain)."""
        if x <= self.x0 + _EPS:
            return self.y0
        rem = x - self.x0
        y = self.y0
        for w, slope in self.segments:
            if rem <= w:
                return y + rem * slope
            y += w * slope
            rem -= w
        return y

    def breakpoints(self) -> list[float]:
        """Return all domain breakpoints including endpoints."""
        pts = [self.x0]
        x = self.x0
        for w, _ in self.segments:
            x += w
            pts.append(x)
        return pts

    def restrict(self, low: float, high: float) -> _PLFunc:
        """Restrict domain to [low, high] (assumed within [x0, x_end])."""
        low = max(low, self.x0)
        high = min(high, self.x_end)
        if high <= low + _EPS:
            return _PLFunc(x0=low, y0=self.evaluate(low), segments=[])

        new_segs: list[tuple[float, float]] = []
        x = self.x0
        y = self.y0
        y_low: float | None = None

        for w, slope in self.segments:
            seg_end = x + w
            if seg_end <= low + _EPS:
                x = seg_end
                y += w * slope
                continue
            if x >= high - _EPS:
                break

            clip_start = max(x, low)
            clip_end = min(seg_end, high)
            if y_low is None:
                y_low = y + (clip_start - x) * slope
            clip_w = clip_end - clip_start
            if clip_w > _EPS:
                if new_segs and abs(new_segs[-1][1] - slope) <= 1e-12:
                    prev_w, prev_s = new_segs[-1]
                    new_segs[-1] = (prev_w + clip_w, prev_s)
                else:
                    new_segs.append((clip_w, slope))

            x = seg_end
            y += w * slope

        if y_low is None:
            y_low = self.evaluate(low)
        return _PLFunc(x0=low, y0=y_low, segments=new_segs)


def _infimal_convolution(f: _PLFunc, g: _PLFunc) -> _PLFunc:
    """Compute exact infimal convolution (f □ g)(x) = min_{a+b=x} (f(a) + g(b)).

    For two convex piecewise-linear functions, this is an exact O(|f| + |g|)
    merge of their sorted (width, slope) segment lists.
    """
    merged: list[tuple[float, float]] = []
    i = 0
    j = 0
    nf = len(f.segments)
    ng = len(g.segments)

    while i < nf and j < ng:
        wf, sf = f.segments[i]
        wg, sg = g.segments[j]
        if sf <= sg:
            seg = (wf, sf)
            i += 1
        else:
            seg = (wg, sg)
            j += 1
        if merged and abs(merged[-1][1] - seg[1]) <= 1e-12:
            merged[-1] = (merged[-1][0] + seg[0], merged[-1][1])
        else:
            merged.append(seg)

    while i < nf:
        seg = f.segments[i]
        i += 1
        if merged and abs(merged[-1][1] - seg[1]) <= 1e-12:
            merged[-1] = (merged[-1][0] + seg[0], merged[-1][1])
        else:
            merged.append(seg)

    while j < ng:
        seg = g.segments[j]
        j += 1
        if merged and abs(merged[-1][1] - seg[1]) <= 1e-12:
            merged[-1] = (merged[-1][0] + seg[0], merged[-1][1])
        else:
            merged.append(seg)

    return _PLFunc(x0=f.x0 + g.x0, y0=f.y0 + g.y0, segments=merged)


def _stage_cost_value(
    u_kwh: float,
    net_load_kwh: float,
    buy_price: float,
    sell_price: float,
    eta_c: float,
    eta_d: float,
    cycle_cost: float,
    ignore_trickle_self_consumption: bool = False,
) -> float:
    """Exact stage cost (€) for stored energy change u_kwh = e_{t+1} - e_t."""
    if u_kwh >= 0.0:
        ac_ch_kwh = u_kwh / eta_c
        grid_kwh = net_load_kwh + ac_ch_kwh
        energy_cost = buy_price * grid_kwh if grid_kwh >= 0.0 else sell_price * grid_kwh
        return energy_cost + cycle_cost * ac_ch_kwh

    ac_dis_kwh = -u_kwh * eta_d
    if ignore_trickle_self_consumption:
        # In Vacation Mode when load < min_useful_discharge_w, value discharge strictly
        # at sell_price so tiny baseload never triggers trickle or 300 W pulsing chatter.
        base_cost = buy_price * net_load_kwh if net_load_kwh >= 0.0 else sell_price * net_load_kwh
        return base_cost - sell_price * ac_dis_kwh + cycle_cost * ac_dis_kwh

    grid_kwh = net_load_kwh - ac_dis_kwh
    energy_cost = buy_price * grid_kwh if grid_kwh >= 0.0 else sell_price * grid_kwh
    return energy_cost + cycle_cost * ac_dis_kwh


def _lower_convex_envelope(points: list[tuple[float, float]]) -> _PLFunc:
    """Build exact lower convex hull _PLFunc from sorted (x, y) points.

    Guarantees convexity even under extreme negative prices where f_t(u) has
    a slight non-convex kink at u = 0 due to round-trip efficiency.
    """
    # Deduplicate close x coordinates keeping minimum y
    cleaned: list[tuple[float, float]] = []
    for x, y in sorted(points, key=lambda p: p[0]):
        if cleaned and abs(x - cleaned[-1][0]) <= _EPS:
            if y < cleaned[-1][1]:
                cleaned[-1] = (cleaned[-1][0], y)
        else:
            cleaned.append((x, y))

    if len(cleaned) == 1:
        return _PLFunc(x0=cleaned[0][0], y0=cleaned[0][1], segments=[])

    # Andrew's monotone chain for lower convex hull
    hull: list[tuple[float, float]] = []
    for pt in cleaned:
        while len(hull) >= 2:
            x1, y1 = hull[-2]
            x2, y2 = hull[-1]
            x3, y3 = pt
            # Cross product <= 0 means turn is clockwise or collinear -> pop middle
            cross = (x2 - x1) * (y3 - y1) - (y2 - y1) * (x3 - x1)
            if cross <= 1e-14:
                hull.pop()
            else:
                break
        hull.append(pt)

    segments: list[tuple[float, float]] = []
    for k in range(len(hull) - 1):
        x1, y1 = hull[k]
        x2, y2 = hull[k + 1]
        w = x2 - x1
        if w > _EPS:
            slope = (y2 - y1) / w
            if segments and abs(segments[-1][1] - slope) <= 1e-12:
                segments[-1] = (segments[-1][0] + w, segments[-1][1])
            else:
                segments.append((w, slope))

    return _PLFunc(x0=hull[0][0], y0=hull[0][1], segments=segments)


def _build_stage_cost_g(
    u_min: float,
    u_max: float,
    net_load_kwh: float,
    buy_price: float,
    sell_price: float,
    eta_c: float,
    eta_d: float,
    cycle_cost: float,
    ignore_trickle_self_consumption: bool = False,
) -> tuple[_PLFunc, list[float]]:
    """Build g_t(v) = f_t(-v) for backward infimal convolution and return f_t breakpoints.

    Note: v = -u in [-u_max, -u_min].
    """
    cand_u = [u_min, 0.0, u_max]

    # Breakpoint where charging absorbs all PV surplus (net_load_kwh < 0)
    if net_load_kwh < 0.0:
        u_pv = -eta_c * net_load_kwh
        if u_min < u_pv < u_max:
            cand_u.append(u_pv)

    # Breakpoint where discharging covers all household load (net_load_kwh > 0)
    if net_load_kwh > 0.0 and not ignore_trickle_self_consumption:
        u_home = -net_load_kwh / eta_d
        if u_min < u_home < u_max:
            cand_u.append(u_home)

    # Filter to valid [u_min, u_max]
    valid_u = sorted({min(u_max, max(u_min, u)) for u in cand_u})
    f_points = [
        (
            u,
            _stage_cost_value(
                u,
                net_load_kwh,
                buy_price,
                sell_price,
                eta_c,
                eta_d,
                cycle_cost,
                ignore_trickle_self_consumption=ignore_trickle_self_consumption,
            ),
        )
        for u in valid_u
    ]

    # Build convex envelope for f_t(u), then reflect to g_t(v) = f_t(-v)
    f_env = _lower_convex_envelope(f_points)
    v_points = [(-u, f_env.evaluate(u)) for u in f_env.breakpoints()]
    g_func = _lower_convex_envelope(v_points)
    return g_func, valid_u


def _estimate_terminal_price(opt_input: OptimizationInput) -> float:
    """Estimate value of stored energy at horizon end to prevent artificial draining or hoarding.

    Uses the duration-weighted mean over the last 24 hours (a full daily cycle, avoiding
    the upward bias of averaging only the 18:00-24:00 evening peak).
    """
    if opt_input.terminal_price_eur_kwh is not None:
        return float(opt_input.terminal_price_eur_kwh)
    if not opt_input.slots:
        return 0.0
    tail_hours = 0.0
    weighted_sum = 0.0
    for slot in reversed(opt_input.slots):
        dt = slot.duration_hours
        if dt <= 0:
            continue
        mid = 0.5 * (slot.buy_price + slot.sell_price)
        weighted_sum += mid * dt
        tail_hours += dt
        if tail_hours >= 24.0:
            break
    if tail_hours <= 0:
        return 0.0
    return max(0.0, weighted_sum / tail_hours)


def optimize_schedule(opt_input: OptimizationInput) -> OptimizationResult:
    """Solve the deterministic battery dispatch LP exactly in pure Python."""
    t0 = time.perf_counter()

    slots = opt_input.slots
    n = len(slots)
    bat = opt_input.battery
    terminal_price = _estimate_terminal_price(opt_input)

    if n == 0:
        return OptimizationResult(
            slots=[],
            total_cost_eur=0.0,
            baseline_cost_eur=0.0,
            expected_savings_eur=0.0,
            solve_time_ms=(time.perf_counter() - t0) * 1000.0,
            terminal_soc_pct=opt_input.initial_soc_pct,
            terminal_price_eur_kwh=terminal_price,
        )

    if len(opt_input.load_forecast_w) != n or len(opt_input.solar_forecast_w) != n:
        raise ValueError("load_forecast_w and solar_forecast_w must match len(slots)")

    e_min = bat.min_energy_kwh
    e_max = bat.max_energy_kwh
    eta_c = bat.eta_charge
    eta_d = bat.eta_discharge
    cycle_cost = bat.effective_cycle_cost_eur_kwh
    p_ch_max_kw = bat.max_charge_power_w / 1000.0
    p_dis_max_kw = bat.max_discharge_power_w / 1000.0

    # Precompute per-slot bounds and stage cost functions
    dt_list: list[float] = []
    net_load_kwh_list: list[float] = []
    buy_list: list[float] = []
    sell_list: list[float] = []
    u_bounds: list[tuple[float, float]] = []
    ignore_trickle_list: list[bool] = []
    g_funcs: list[_PLFunc] = []
    stage_u_bps: list[list[float]] = []

    min_dis_w = max(0.0, float(bat.min_useful_discharge_w))

    for i, slot in enumerate(slots):
        dt = max(slot.duration_hours, 1e-6)
        dt_list.append(dt)

        load_kw = max(0.0, float(opt_input.load_forecast_w[i])) / 1000.0
        solar_kw = max(0.0, float(opt_input.solar_forecast_w[i])) / 1000.0
        net_load_kw = load_kw - solar_kw
        net_load_kwh = net_load_kw * dt
        net_load_kwh_list.append(net_load_kwh)

        buy_p = float(slot.buy_price)
        # Ensure sell <= buy for physical/convexity consistency
        sell_p = min(float(slot.sell_price), buy_p)
        buy_list.append(buy_p)
        sell_list.append(sell_p)

        u_max = eta_c * p_ch_max_kw * dt
        if bat.allow_grid_export:
            p_dis_lim_kw = p_dis_max_kw
        else:
            p_dis_lim_kw = min(p_dis_max_kw, max(0.0, net_load_kw))
        u_min = -(p_dis_lim_kw * dt) / eta_d
        u_bounds.append((u_min, u_max))

        ignore_trickle = min_dis_w > 0.0 and (net_load_kw * 1000.0) < min_dis_w
        ignore_trickle_list.append(ignore_trickle)

        g_t, u_bps = _build_stage_cost_g(
            u_min=u_min,
            u_max=u_max,
            net_load_kwh=net_load_kwh,
            buy_price=buy_p,
            sell_price=sell_p,
            eta_c=eta_c,
            eta_d=eta_d,
            cycle_cost=cycle_cost,
            ignore_trickle_self_consumption=ignore_trickle,
        )
        g_funcs.append(g_t)
        stage_u_bps.append(u_bps)

    # Backward Bellman recursion: V_T(e) = -max(0, terminal_price - cycle_cost) * eta_d * (e - e_min)
    # Subtracting cycle_cost ensures terminal energy at midnight never gets an artificial
    # degradation-free subsidy over discharging during real evening peak hours.
    eff_term_unit_val = max(0.0, terminal_price - cycle_cost) * eta_d
    v_funcs: list[_PLFunc] = [None] * (n + 1)  # type: ignore[list-item]
    v_funcs[n] = _PLFunc(
        x0=e_min,
        y0=0.0,
        segments=[(e_max - e_min, -eff_term_unit_val)] if e_max > e_min + _EPS else [],
    )

    for t in range(n - 1, -1, -1):
        conv = _infimal_convolution(v_funcs[t + 1], g_funcs[t])
        v_funcs[t] = conv.restrict(e_min, e_max)

    # Forward optimal dispatch extraction (with optional Bellman-guided anti-chatter smoothing)
    e_init = max(e_min, min(e_max, bat.capacity_kwh * (opt_input.initial_soc_pct / 100.0)))

    def _pick_optimal_u(t: int, e_curr_val: float) -> float:
        dt = dt_list[t]
        net_load_kwh = net_load_kwh_list[t]
        buy_p = buy_list[t]
        sell_p = sell_list[t]
        u_min, u_max = u_bounds[t]

        feas_min = max(u_min, e_min - e_curr_val)
        feas_max = min(u_max, e_max - e_curr_val)

        cand_u: list[float] = [feas_min, feas_max]
        if feas_min <= 0.0 <= feas_max:
            cand_u.append(0.0)
        for u_bp in stage_u_bps[t]:
            if feas_min <= u_bp <= feas_max:
                cand_u.append(u_bp)
        for e_next_bp in v_funcs[t + 1].breakpoints():
            u_bp = e_next_bp - e_curr_val
            if feas_min - _EPS <= u_bp <= feas_max + _EPS:
                cand_u.append(min(feas_max, max(feas_min, u_bp)))

        ignore_trickle = ignore_trickle_list[t]
        best_u = 0.0 if feas_min <= 0.0 <= feas_max else feas_min
        best_val = float("inf")
        for u in cand_u:
            if min_dis_w > 0.0 and u < -_EPS:
                cand_dis_w = (-u * eta_d / dt) * 1000.0
                if cand_dis_w < min_dis_w - 1e-3:
                    continue
            val = _stage_cost_value(
                u,
                net_load_kwh,
                buy_p,
                sell_p,
                eta_c,
                eta_d,
                cycle_cost,
                ignore_trickle_self_consumption=ignore_trickle,
            ) + v_funcs[t + 1].evaluate(e_curr_val + u)
            if val < best_val - 1e-11 or (
                abs(val - best_val) <= 1e-11 and abs(u) < abs(best_u)
            ):
                best_val = val
                best_u = u
        return best_u

    def _run_forward(
        start_idx: int,
        e_start: float,
        u_plan: list[float],
        e_before: list[float],
        locked: dict[int, float],
    ) -> None:
        e_c = e_start
        for idx in range(start_idx, n):
            e_before[idx] = e_c
            u_min, u_max = u_bounds[idx]
            feas_min = max(u_min, e_min - e_c)
            feas_max = min(u_max, e_max - e_c)
            if idx in locked:
                u_choice = min(feas_max, max(feas_min, locked[idx]))
            else:
                u_choice = _pick_optimal_u(idx, e_c)
            e_n = max(e_min, min(e_max, e_c + u_choice))
            u_plan[idx] = e_n - e_c
            e_c = e_n

    min_export_mode_w = max(_POWER_EPS_W, 0.20 * bat.max_discharge_power_w)

    def _coarse_mode(idx: int, u_kwh: float) -> str:
        dt = dt_list[idx]
        if u_kwh > _EPS and (u_kwh / (eta_c * dt)) * 1000.0 >= _POWER_EPS_W:
            return "charge"
        if u_kwh < -_EPS:
            dis_w = (-u_kwh * eta_d / dt) * 1000.0
            if dis_w >= _POWER_EPS_W:
                home_need_w = max(0.0, net_load_kwh_list[idx] / dt * 1000.0)
                if (dis_w - home_need_w) >= min_export_mode_w:
                    return "export"
                return "self_consumption"
        return "idle"

    u_plan = [0.0] * n
    e_before = [e_init] * n
    locked: dict[int, float] = {}
    _run_forward(0, e_init, u_plan, e_before, locked)

    # Anti-chatter smoothing for short (<= 30 min) isolated 1-slot mode blips across all 4 modes:
    # Eliminates 15-min Idle<->Active and Self-Consumption<->Export flips/gaps whose exact
    # Bellman-evaluated profit gain is below min_switch_gain_eur, while preserving high-value
    # 15-min price spikes and guaranteeing 100% SoC/power feasibility.
    min_switch_gain = max(0.0, float(bat.min_switch_gain_eur))
    if min_switch_gain > 0.0 and n >= 3:
        for _pass in range(2):
            changed = False
            for t in range(1, n - 1):
                if t in locked or dt_list[t] > 0.5 + 1e-9:
                    continue
                m_prev = _coarse_mode(t - 1, u_plan[t - 1])
                m_curr = _coarse_mode(t, u_plan[t])
                m_next = _coarse_mode(t + 1, u_plan[t + 1])
                if m_prev != m_next or m_curr == m_prev:
                    continue

                e_c = e_before[t]
                u_min, u_max = u_bounds[t]
                feas_min = max(u_min, e_min - e_c)
                feas_max = min(u_max, e_max - e_c)

                u_alt: float | None = None
                if m_prev == "idle":
                    # Isolated 15-min active blip -> test staying Idle
                    if feas_min <= 0.0 <= feas_max:
                        u_alt = 0.0
                elif m_prev == "self_consumption":
                    # Isolated 15-min idle gap OR export spike inside continuous self-consumption
                    if net_load_kwh_list[t] > 0.0 and not ignore_trickle_list[t]:
                        cand = max(feas_min, min(0.0, -net_load_kwh_list[t] / eta_d))
                        cand_w = (-cand * eta_d / dt_list[t]) * 1000.0
                        if cand_w >= max(_POWER_EPS_W, min_dis_w):
                            u_alt = cand
                elif m_prev == "export":
                    # Isolated 15-min self-consumption/idle gap inside continuous grid export
                    avg_u = 0.5 * (u_plan[t - 1] + u_plan[t + 1])
                    cand = max(feas_min, min(0.0, avg_u))
                    if _coarse_mode(t, cand) == "export":
                        u_alt = cand
                elif m_prev == "charge":
                    # Isolated 15-min idle gap inside continuous charge -> test continuing charge
                    avg_u = 0.5 * (u_plan[t - 1] + u_plan[t + 1])
                    cand = min(feas_max, max(0.0, avg_u))
                    if _coarse_mode(t, cand) == "charge":
                        u_alt = cand

                if u_alt is None:
                    continue

                cost_curr = _stage_cost_value(
                    u_plan[t],
                    net_load_kwh_list[t],
                    buy_list[t],
                    sell_list[t],
                    eta_c,
                    eta_d,
                    cycle_cost,
                    ignore_trickle_self_consumption=ignore_trickle_list[t],
                ) + v_funcs[t + 1].evaluate(e_c + u_plan[t])
                cost_alt = _stage_cost_value(
                    u_alt,
                    net_load_kwh_list[t],
                    buy_list[t],
                    sell_list[t],
                    eta_c,
                    eta_d,
                    cycle_cost,
                    ignore_trickle_self_consumption=ignore_trickle_list[t],
                ) + v_funcs[t + 1].evaluate(e_c + u_alt)

                if (cost_alt - cost_curr) < min_switch_gain:
                    locked[t] = u_alt
                    _run_forward(t, e_c, u_plan, e_before, locked)
                    changed = True
            if not changed:
                break

    e_curr = e_init
    schedule: list[ScheduleSlot] = []
    total_cost = 0.0
    baseline_total_cost = 0.0

    for t in range(n):
        dt = dt_list[t]
        buy_p = buy_list[t]
        sell_p = sell_list[t]
        e_next = max(e_min, min(e_max, e_curr + u_plan[t]))
        actual_u = e_next - e_curr

        if actual_u > _EPS:
            charge_w = (actual_u / (eta_c * dt)) * 1000.0
            discharge_w = 0.0
        elif actual_u < -_EPS:
            charge_w = 0.0
            discharge_w = (-actual_u * eta_d / dt) * 1000.0
        else:
            charge_w = 0.0
            discharge_w = 0.0

        # Suppress negligible numerical dust
        if charge_w < 1e-3:
            charge_w = 0.0
        if discharge_w < 1e-3:
            discharge_w = 0.0

        load_w = max(0.0, float(opt_input.load_forecast_w[t]))
        solar_w = max(0.0, float(opt_input.solar_forecast_w[t]))
        net_load_w = load_w - solar_w
        grid_w = net_load_w + charge_w - discharge_w
        grid_import_w = max(0.0, grid_w)
        grid_export_w = max(0.0, -grid_w)

        # Split discharge into self-consumption (covering household load) vs grid export
        if discharge_w > 0.0:
            home_need_w = max(0.0, net_load_w)
            battery_to_home_w = min(discharge_w, home_need_w)
            battery_to_grid_w = max(0.0, discharge_w - battery_to_home_w)
        else:
            battery_to_home_w = 0.0
            battery_to_grid_w = 0.0

        # Classify into 4 supervisory actions
        if charge_w >= _POWER_EPS_W:
            action = ACTION_CHARGE
        elif battery_to_grid_w >= _POWER_EPS_W:
            action = ACTION_DISCHARGE_EXPORT
        elif discharge_w >= _POWER_EPS_W:
            action = ACTION_SELF_CONSUMPTION
        else:
            action = ACTION_IDLE

        # True economic cost (using degradation_cost only, excluding optional extra hurdle margin)
        slot_cost = dt * (
            buy_p * (grid_import_w / 1000.0)
            - sell_p * (grid_export_w / 1000.0)
            + bat.degradation_cost_eur_kwh * ((charge_w + discharge_w) / 1000.0)
        )
        base_import_kw = max(0.0, net_load_w) / 1000.0
        base_export_kw = max(0.0, -net_load_w) / 1000.0
        base_cost = dt * (buy_p * base_import_kw - sell_p * base_export_kw)

        total_cost += slot_cost
        baseline_total_cost += base_cost

        soc_start = (e_curr / bat.capacity_kwh) * 100.0
        soc_end = (e_next / bat.capacity_kwh) * 100.0

        schedule.append(
            ScheduleSlot(
                start=slots[t].start,
                end=slots[t].end,
                buy_price=buy_p,
                sell_price=sell_p,
                load_forecast_w=load_w,
                solar_forecast_w=solar_w,
                charge_w=charge_w,
                discharge_w=discharge_w,
                battery_to_home_w=battery_to_home_w,
                battery_to_grid_w=battery_to_grid_w,
                grid_import_w=grid_import_w,
                grid_export_w=grid_export_w,
                soc_start_pct=soc_start,
                soc_end_pct=soc_end,
                action=action,
                slot_cost_eur=slot_cost,
                baseline_cost_eur=base_cost,
            )
        )
        e_curr = e_next

    # Include net terminal stored-energy value change when computing expected savings
    e_init = max(e_min, min(e_max, bat.capacity_kwh * (opt_input.initial_soc_pct / 100.0)))
    terminal_delta_value = eff_term_unit_val * (e_curr - e_init)
    expected_savings = (baseline_total_cost - total_cost) + terminal_delta_value

    return OptimizationResult(
        slots=schedule,
        total_cost_eur=total_cost,
        baseline_cost_eur=baseline_total_cost,
        expected_savings_eur=expected_savings,
        solve_time_ms=(time.perf_counter() - t0) * 1000.0,
        terminal_soc_pct=(e_curr / bat.capacity_kwh) * 100.0,
        terminal_price_eur_kwh=terminal_price,
    )
