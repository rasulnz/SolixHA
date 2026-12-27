"""Pure-Python human-readable status summary presenter for SolixFlow."""

from __future__ import annotations

from datetime import date

from .models import (
    BatteryConfig,
    ColdDeratingConfig,
    OptimizationResult,
    apply_temperature_derating,
)


def build_status_note(
    result: OptimizationResult | None,
    *,
    soc_pct: float,
    battery: BatteryConfig,
    cold_cfg: ColdDeratingConfig,
    temp_c: float | None,
    vacation_mode: bool,
    no_cooking_tonight: bool,
    away_today: bool,
    home_all_day: bool,
    home_all_day_until: date | None,
    home_all_day_scale: float,
    today: date,
) -> str:
    """Generate a plain-English summary of the current battery, solar, and grid state."""
    if result is None or result.current_slot is None:
        return (
            "⏳ Waiting for Nord Pool prices and live meter telemetry to compute today's plan."
        )

    s = result.current_slot
    soc = round(soc_pct, 1)
    load_w = round(s.load_forecast_w)
    solar_w = round(s.solar_forecast_w)
    imp_w = round(s.grid_import_w)
    exp_w = round(s.grid_export_w)
    ch_w = round(s.charge_w)
    dis_w = round(s.discharge_w)
    home_dis_w = round(s.battery_to_home_w)
    grid_dis_w = round(s.battery_to_grid_w)
    buy_p = f"€{s.buy_price:.4f}/kWh"
    sell_p = f"€{s.sell_price:.4f}/kWh"

    pv_surplus_w = max(0, solar_w - load_w)
    solar_ch_w = min(ch_w, pv_surplus_w) if ch_w > 0 else 0
    grid_ch_w = max(0, ch_w - solar_ch_w) if ch_w > 0 else 0

    if s.action == "charge":
        if solar_ch_w > 0 and grid_ch_w == 0:
            msg = (
                f"☀️ **Charging from free solar surplus** — storing **{solar_ch_w} W** into "
                f"the battery (SoC **{soc}%**). Solar (**{solar_w} W**) is covering your "
                f"**{load_w} W** home load (**0 W** from grid)."
            )
        elif solar_ch_w > 0 and grid_ch_w > 0:
            msg = (
                f"🟢 **Charging from solar + cheap grid** — **{solar_ch_w} W** solar + "
                f"**{grid_ch_w} W** grid = **{ch_w} W** into battery at {buy_p} (SoC **{soc}%**). "
                f"Total grid import: **{imp_w} W**."
            )
        else:
            msg = (
                f"🟢 **Charging from cheap grid power** — **{ch_w} W** into battery at {buy_p} "
                f"(SoC **{soc}%**). Total grid import is **{imp_w} W** (battery + **{load_w} W** home load)."
            )
    elif s.action == "discharge_export":
        msg = (
            f"🟠 **Exporting to grid for profit** — battery discharging **{dis_w} W** "
            f"(**{home_dis_w} W** covering home + **{grid_dis_w} W** selling to grid at {sell_p}, "
            f"SoC **{soc}%**)."
        )
    elif s.action == "self_consumption":
        if imp_w <= 10:
            msg = (
                f"🔵 **Self-Consumption active** — battery discharging **{home_dis_w} W** to "
                f"cover your **{load_w} W** household demand (**0 W** from grid, avoiding {buy_p}, "
                f"SoC **{soc}%**)."
            )
        else:
            msg = (
                f"🔵 **Self-Consumption active** — battery discharging **{home_dis_w} W** "
                f"toward your **{load_w} W** home demand, drawing **{imp_w} W** from the grid "
                f"at {buy_p} (SoC **{soc}%**)."
            )
    else:
        # IDLE: distinguish solar-covered home vs holding SoC for peak vs at min reserve
        if solar_w >= load_w and solar_w > 20:
            msg = (
                f"☀️ **Solar covering household demand** — **{solar_w} W** solar covers your "
                f"**{load_w} W** home load (**0 W** from grid). Battery is **idle** holding "
                f"**{soc}%** SoC (exporting the **{exp_w} W** surplus at {sell_p} beats cycling right now)."
            )
        elif soc <= battery.min_soc_pct + 1.5:
            msg = (
                f"🪫 **Battery at minimum reserve ({soc}% SoC)** — home is drawing **{imp_w} W** "
                f"from the grid at {buy_p}, waiting for the next cheap charging window or sunshine."
            )
        else:
            solar_note = f" (with **{solar_w} W** solar helping)" if solar_w > 20 else ""
            msg = (
                f"⚪ **Battery idle (holding {soc}% SoC)** — home is drawing **{imp_w} W** "
                f"from the grid at {buy_p}{solar_note}, preserving battery energy for higher peak prices later."
            )

    # Append active mode/override badges
    badges: list[str] = []
    if vacation_mode:
        badges.append("✈️ Vacation Mode (profit arbitrage, skipping low-W trickle)")
    elif no_cooking_tonight:
        badges.append("🥡 No Cooking Tonight (evening load reduced)")
    elif away_today:
        badges.append("🏠 Away Today (reduced load forecast)")
    elif home_all_day:
        until_note = (
            " — active today & tomorrow"
            if home_all_day_until is not None and home_all_day_until > today
            else ""
        )
        badges.append(
            f"⚡ Home All Day ({home_all_day_scale:.2g}× daytime load forecast{until_note})"
        )

    if temp_c is not None and temp_c < cold_cfg.start_temp_c:
        derated = apply_temperature_derating(battery, temp_c, cold_cfg)
        badges.append(
            f"❄️ Cold-weather derating active ({temp_c:.1f}°C): "
            f"max charge throttled to {round(derated.max_charge_power_w)} W "
            f"(from {round(battery.max_charge_power_w)} W), "
            f"max discharge {round(derated.max_discharge_power_w)} W, "
            f"effective capacity {derated.capacity_kwh:.2f} kWh "
            f"(from {battery.capacity_kwh:.1f} kWh)"
        )

    if badges:
        msg += "\n\n*" + " · ".join(badges) + "*"
    return msg
