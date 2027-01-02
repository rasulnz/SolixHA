"""Live Home Assistant telemetry reading, gross-load sampling, and 15-min bucketing helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .const import (
    ACTION_IDLE,
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_POWER_ENTITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_BATTERY_TEMPERATURE_ENTITY,
    CONF_INVERT_BATTERY_POWER_SIGN,
    CONF_P1_EXPORT_POWER_ENTITY,
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_PV_COUPLING_MODE,
    CONF_PV_POWER_ENTITY,
    PV_COUPLING_AC,
    RECONSTRUCTED_LOAD_PUBLISH_INTERVAL_SECONDS,
    RECONSTRUCTED_LOAD_PUBLISH_MIN_DELTA_W,
)
from .forecaster import reconstruct_gross_load
from .models import LoadBreakdown

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def to_watts(state_val: str, unit: str | None) -> float | None:
    """Parse HA sensor state into Watts (converting kW -> W automatically)."""
    try:
        val = float(state_val)
    except (TypeError, ValueError):
        return None
    if unit and unit.strip().lower() == "kw":
        return val * 1000.0
    return val


def read_watts(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Read a single HA power sensor in Watts, or None if unavailable."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    return to_watts(state.state, state.attributes.get("unit_of_measurement"))


def sum_watts(
    hass: HomeAssistant,
    entity_ids: Sequence[str],
    *,
    require_all: bool = False,
) -> float | None:
    """Sum Watts across a list of HA power sensors, returning None if unavailable.

    When ``require_all`` is True, returns None if any configured entity is
    unavailable/unknown so missing sensors are never silently treated as 0 W.
    """
    if not entity_ids:
        return None
    total = 0.0
    found = False
    for ent_id in entity_ids:
        val = read_watts(hass, ent_id)
        if val is None:
            if require_all:
                return None
            continue
        total += val
        found = True
    return total if found else None


def read_battery_temperature_c(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
) -> float | None:
    """Read optional battery temperature sensor in °C (converts °F if needed)."""
    ent_id = cfg.get(CONF_BATTERY_TEMPERATURE_ENTITY)
    if not ent_id:
        return None
    st = hass.states.get(ent_id)
    if st is None or st.state in ("unknown", "unavailable"):
        return None
    try:
        val = float(st.state)
    except (TypeError, ValueError):
        return None
    unit = str(st.attributes.get("unit_of_measurement", "")).strip().upper()
    if "F" in unit:
        val = (val - 32.0) * 5.0 / 9.0
    return val


def read_live_soc_pct(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
) -> float | None:
    """Read live average battery SoC (%) across configured entities, or None if unavailable."""
    soc_entities = list(cfg.get(CONF_BATTERY_SOC_ENTITIES, []))
    vals: list[float] = []
    for ent_id in soc_entities:
        st = hass.states.get(ent_id)
        if st is None or st.state in ("unknown", "unavailable"):
            continue
        try:
            vals.append(max(0.0, min(100.0, float(st.state))))
        except (TypeError, ValueError):
            continue
    return (sum(vals) / len(vals)) if vals else None


def read_current_soc_pct(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
    *,
    fallback_soc_pct: float = 50.0,
) -> float:
    """Read average battery SoC (%) across configured SoC entities (or `fallback_soc_pct`)."""
    live = read_live_soc_pct(hass, cfg)
    return live if live is not None else float(fallback_soc_pct)


def sample_load_breakdown(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
) -> LoadBreakdown | None:
    """Sample live P1, PV, and battery sensors and reconstruct gross household load.

    Returns None when any configured P1 or battery power sensor is unavailable/unknown
    so missing telemetry intervals are clearly distinguished from true 0 W readings.
    """
    p1_net_ent = cfg.get(CONF_P1_NET_POWER_ENTITY)
    p1_imp_ent = cfg.get(CONF_P1_IMPORT_POWER_ENTITY)
    p1_exp_ent = cfg.get(CONF_P1_EXPORT_POWER_ENTITY)

    p1_net = read_watts(hass, p1_net_ent)
    if p1_net is None:
        if not p1_imp_ent and not p1_exp_ent:
            return None
        p1_imp = read_watts(hass, p1_imp_ent) if p1_imp_ent else 0.0
        p1_exp = read_watts(hass, p1_exp_ent) if p1_exp_ent else 0.0
        if (p1_imp_ent and p1_imp is None) or (p1_exp_ent and p1_exp is None):
            return None
        p1_net = (p1_imp or 0.0) - (p1_exp or 0.0)

    batt_power_ents = list(cfg.get(CONF_BATTERY_POWER_ENTITIES, []))
    batt_ch_ents = list(cfg.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []))
    batt_dis_ents = list(cfg.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, []))

    batt_signed: float | None = None
    batt_ch = 0.0
    batt_dis = 0.0
    has_split_batt = bool(batt_ch_ents or batt_dis_ents)
    if has_split_batt:
        ch_ok = True
        dis_ok = True
        if batt_ch_ents:
            batt_ch_val = sum_watts(hass, batt_ch_ents, require_all=True)
            if batt_ch_val is None:
                ch_ok = False
            else:
                batt_ch = batt_ch_val
        if batt_dis_ents:
            batt_dis_val = sum_watts(hass, batt_dis_ents, require_all=True)
            if batt_dis_val is None:
                dis_ok = False
            else:
                batt_dis = batt_dis_val
        if not (ch_ok and dis_ok):
            # Fall back to single signed sensor only if user also configured one
            if batt_power_ents:
                batt_signed = sum_watts(hass, batt_power_ents, require_all=True)
                if batt_signed is None:
                    return None
                batt_ch = 0.0
                batt_dis = 0.0
            else:
                return None
    elif batt_power_ents:
        batt_signed = sum_watts(hass, batt_power_ents, require_all=True)
        if batt_signed is None:
            return None

    pv_w = read_watts(hass, cfg.get(CONF_PV_POWER_ENTITY)) or 0.0

    return reconstruct_gross_load(
        p1_net_w=p1_net,
        pv_w=pv_w,
        battery_signed_w=batt_signed,
        battery_charge_w=batt_ch,
        battery_discharge_w=batt_dis,
        invert_battery_sign=bool(cfg.get(CONF_INVERT_BATTERY_POWER_SIGN, False)),
        pv_coupling_mode=str(cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC)),
    )


def average_load_breakdowns(
    samples: Sequence[LoadBreakdown],
    pv_coupling_mode: str,
) -> LoadBreakdown:
    """Compute mean LoadBreakdown over a completed 15-minute telemetry bucket."""
    n = len(samples)
    avg_load = sum(s.reconstructed_load_w for s in samples) / n
    avg_p1 = sum(s.p1_net_w for s in samples) / n
    avg_pv = sum(s.pv_w for s in samples) / n
    avg_ch = sum(s.battery_charge_w for s in samples) / n
    avg_dis = sum(s.battery_discharge_w for s in samples) / n
    return LoadBreakdown(
        p1_net_w=avg_p1,
        pv_w=avg_pv,
        battery_charge_w=avg_ch,
        battery_discharge_w=avg_dis,
        battery_net_w=avg_ch - avg_dis,
        reconstructed_load_w=avg_load,
        pv_included_in_balance=(pv_coupling_mode == PV_COUPLING_AC),
    )


def should_publish_reconstructed_load(
    new_load_w: float,
    last_published_w: float | None,
    last_published_at: datetime | None,
    now: datetime,
) -> bool:
    """Return True when Reconstructed Load passes the >= 25 W AND >= 5 min SD-card throttle."""
    if last_published_w is None:
        return True
    if abs(new_load_w - last_published_w) < RECONSTRUCTED_LOAD_PUBLISH_MIN_DELTA_W:
        return False
    return (
        last_published_at is None
        or (now - last_published_at).total_seconds()
        >= RECONSTRUCTED_LOAD_PUBLISH_INTERVAL_SECONDS
    )


def should_trigger_solar_surplus_capture(
    *,
    current_action: str | None,
    breakdown: LoadBreakdown,
    soc_pct: float,
    max_soc_pct: float,
    last_trigger_at: datetime | None,
    now: datetime,
) -> bool:
    """Return True when unforecasted >= 300 W solar export warrants an immediate re-solve."""
    return (
        current_action == ACTION_IDLE
        and breakdown.p1_net_w <= -300.0
        and breakdown.battery_discharge_w < 50.0
        and soc_pct < (max_soc_pct - 2.0)
        and (last_trigger_at is None or (now - last_trigger_at).total_seconds() >= 300)
    )
