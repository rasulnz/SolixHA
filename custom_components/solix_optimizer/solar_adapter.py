"""Solar PV forecast adapter (Forecast.Solar, Solcast, and HA weather.* fallback)."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from .const import (
    CURTAILMENT_MAX_ACTUAL_RATIO,
    CURTAILMENT_MIN_ACTUAL_FLOOR_W,
    CURTAILMENT_MIN_EXPECTED_SOLAR_W,
)

# Weather condition -> approximate clear-sky solar transmittance fallback
_CONDITION_TRANSMITTANCE: dict[str, float] = {
    "sunny": 1.00,
    "clear-night": 0.00,
    "partlycloudy": 0.65,
    "windy": 0.85,
    "windy-variant": 0.70,
    "cloudy": 0.35,
    "fog": 0.25,
    "rainy": 0.20,
    "pouring": 0.12,
    "snowy": 0.20,
    "snowy-rainy": 0.15,
    "hail": 0.12,
    "lightning": 0.12,
    "lightning-rainy": 0.10,
    "exceptional": 0.30,
}


def _parse_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _extract_solar_points(attributes: dict[str, Any]) -> list[tuple[datetime, float]]:
    """Extract sorted (timestamp, watts) points from Forecast.Solar, Solcast, or generic entity."""
    if not isinstance(attributes, dict):
        return []

    points: list[tuple[datetime, float]] = []

    # 1. Forecast.Solar: attributes["watts"] or HA Energy platform ["wh_hours"]
    #    (wh_hours gives Wh per 1-hour bucket == average Watts over that hour)
    for dict_key in ("watts", "wh_hours"):
        if isinstance(attributes.get(dict_key), dict):
            for ts_str, val in attributes[dict_key].items():
                dt = _parse_dt(ts_str)
                if dt is not None and val is not None:
                    try:
                        points.append((dt, max(0.0, float(val))))
                    except (TypeError, ValueError):
                        continue
            if points:
                break

    # 2. Solcast: detailedForecast or detailedHourly = [{"period_start": ..., "pv_estimate": kW}, ...]
    if not points:
        for key in ("detailedForecast", "detailedHourly", "forecast"):
            series = attributes.get(key)
            if not isinstance(series, list):
                continue
            for item in series:
                if not isinstance(item, dict):
                    continue
                dt = _parse_dt(
                    item.get("period_start")
                    or item.get("start")
                    or item.get("datetime")
                    or item.get("time")
                )
                if dt is None:
                    continue
                if "pv_estimate" in item and item["pv_estimate"] is not None:
                    # Solcast pv_estimate is in kW -> convert to W
                    try:
                        points.append((dt, max(0.0, float(item["pv_estimate"]) * 1000.0)))
                    except (TypeError, ValueError):
                        continue
                else:
                    val = item.get("watts") if "watts" in item else item.get("power")
                    if val is None:
                        val = item.get("value")
                    if val is not None:
                        try:
                            points.append((dt, max(0.0, float(val))))
                        except (TypeError, ValueError):
                            continue
            if points:
                break

    points.sort(key=lambda p: p[0])
    return points


def align_solar_forecast(
    slot_intervals: list[tuple[datetime, datetime]],
    solar_attributes: dict[str, Any] | None,
) -> list[float] | None:
    """Interpolate/align dedicated solar forecast attributes onto optimizer slots.

    Returns None if no usable forecast points were found (allowing weather fallback).
    """
    if not solar_attributes:
        return None
    points = _extract_solar_points(solar_attributes)
    if not points:
        return None

    result: list[float] = []
    # Normalize timestamps to UTC epoch seconds for safe comparison across tzinfo variants
    pt_secs = [
        (p[0].timestamp() if p[0].tzinfo else p[0].replace(tzinfo=UTC).timestamp(), p[1])
        for p in points
    ]
    if slot_intervals:
        first_start = slot_intervals[0][0]
        first_s = (
            first_start.timestamp()
            if first_start.tzinfo
            else first_start.replace(tzinfo=UTC).timestamp()
        )
        # If the newest primary forecast point is already before our horizon (stale outage cache),
        # return None so SolixFlow falls back to weather.* instead of returning all zeros.
        if pt_secs[-1][0] < first_s:
            return None

    for start, end in slot_intervals:
        mid = start + (end - start) / 2
        mid_s = mid.timestamp() if mid.tzinfo else mid.replace(tzinfo=UTC).timestamp()

        if mid_s <= pt_secs[0][0]:
            # Before first forecast point: 0 if more than 1 hour away, else first point
            w = pt_secs[0][1] if (pt_secs[0][0] - mid_s) <= 3600 else 0.0
            result.append(w)
            continue
        if mid_s >= pt_secs[-1][0]:
            w = pt_secs[-1][1] if (mid_s - pt_secs[-1][0]) <= 3600 else 0.0
            result.append(w)
            continue

        # Linear interpolation between surrounding forecast points
        lo = 0
        hi = len(pt_secs) - 1
        while hi - lo > 1:
            m = (lo + hi) // 2
            if pt_secs[m][0] <= mid_s:
                lo = m
            else:
                hi = m

        t1, w1 = pt_secs[lo]
        t2, w2 = pt_secs[hi]
        if t2 - t1 > 6 * 3600:
            # Overnight gap between sunset and next sunrise -> 0 W
            result.append(0.0)
        elif t2 <= t1:
            result.append(w1)
        else:
            frac = (mid_s - t1) / (t2 - t1)
            result.append(max(0.0, w1 + frac * (w2 - w1)))

    return result


def solar_position_deg(dt: datetime, latitude_deg: float, longitude_deg: float) -> tuple[float, float]:
    """Compute approximate solar (elevation_deg, azimuth_deg) in pure Python.

    Azimuth convention: 0° = North, 90° = East, 180° = South, 270° = West.
    Uses standard Spencer solar declination and equation-of-time approximation.
    """
    dt_utc = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    day_of_year = dt_utc.timetuple().tm_yday
    frac_hour = dt_utc.hour + dt_utc.minute / 60.0 + dt_utc.second / 3600.0

    gamma = 2.0 * math.pi / 365.0 * (day_of_year - 1 + (frac_hour - 12.0) / 24.0)

    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )

    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )

    tst = (frac_hour * 60.0 + eqtime + 4.0 * longitude_deg) % 1440.0
    hour_angle_deg = tst / 4.0 - 180.0
    hour_angle_rad = math.radians(hour_angle_deg)
    lat_rad = math.radians(latitude_deg)

    sin_elev = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(
        hour_angle_rad
    )
    sin_elev = max(-1.0, min(1.0, sin_elev))
    elev_rad = math.asin(sin_elev)
    elev_deg = math.degrees(elev_rad)

    cos_elev = math.cos(elev_rad)
    if cos_elev <= 1e-6:
        return elev_deg, 180.0

    # Solar azimuth measured clockwise from North (180° = South)
    denom = math.cos(lat_rad) * cos_elev
    if abs(denom) <= 1e-6:
        return elev_deg, 180.0
    cos_az = (math.sin(decl) - math.sin(lat_rad) * sin_elev) / denom
    cos_az = max(-1.0, min(1.0, cos_az))
    az_deg = math.degrees(math.acos(cos_az))
    if hour_angle_deg > 0.0:
        az_deg = 360.0 - az_deg
    return elev_deg, az_deg


def solar_elevation_deg(dt: datetime, latitude_deg: float, longitude_deg: float) -> float:
    """Compute approximate solar elevation angle (degrees) in pure Python."""
    elev, _ = solar_position_deg(dt, latitude_deg, longitude_deg)
    return elev


def estimate_solar_from_weather(
    slot_intervals: list[tuple[datetime, datetime]],
    weather_forecasts: list[dict[str, Any]] | None,
    latitude: float,
    longitude: float,
    pv_peak_kwp: float,
    pv_tilt_deg: float = 35.0,
    pv_azimuth_deg: float = 180.0,
) -> list[float]:
    """Fallback PV watt estimator combining solar elevation with HA weather.* hourly forecasts.

    Uses `cloud_coverage` (0-100%) when available (Kasten-Czeplak cloud attenuation:
    1 - 0.75 * (cloud/100)^3.4), otherwise maps the weather `condition` string.
    """
    if pv_peak_kwp <= 0 or not slot_intervals:
        return [0.0] * len(slot_intervals)

    # Parse weather forecast entries into (epoch_sec, transmittance)
    wx_points: list[tuple[float, float]] = []
    if weather_forecasts:
        for item in weather_forecasts:
            if not isinstance(item, dict):
                continue
            dt = _parse_dt(item.get("datetime"))
            if dt is None:
                continue
            ts = dt.timestamp() if dt.tzinfo else dt.replace(tzinfo=UTC).timestamp()

            cloud = item.get("cloud_coverage")
            if cloud is not None:
                try:
                    c = max(0.0, min(100.0, float(cloud))) / 100.0
                    # Kasten-Czeplak empirical cloud attenuation model
                    trans = max(0.15, 1.0 - 0.75 * math.pow(c, 3.4))
                except (TypeError, ValueError):
                    trans = 0.5
            else:
                cond = str(item.get("condition", "")).lower()
                trans = _CONDITION_TRANSMITTANCE.get(cond, 0.5)
            wx_points.append((ts, trans))
        wx_points.sort(key=lambda x: x[0])

    def _lookup_transmittance(mid_s: float) -> float:
        if not wx_points:
            return 0.65  # Moderate Dutch sky default if weather list empty
        best = min(wx_points, key=lambda p: abs(p[0] - mid_s))
        return best[1] if abs(best[0] - mid_s) <= 6 * 3600 else 0.65

    # System derating factor (inverter + temperature + wiring losses ~= 0.82)
    peak_ac_w = pv_peak_kwp * 1000.0 * 0.82
    out: list[float] = []

    tilt_rad = math.radians(max(0.0, min(90.0, float(pv_tilt_deg))))
    az_panel_rad = math.radians(float(pv_azimuth_deg) % 360.0)

    for start, end in slot_intervals:
        mid = start + (end - start) / 2
        elev, az_sun = solar_position_deg(mid, latitude, longitude)
        if elev <= 0.0:
            out.append(0.0)
            continue

        # Exact 3D plane-of-array incidence angle for configured roof tilt & azimuth (180° = South)
        elev_rad = math.radians(elev)
        sin_e = math.sin(elev_rad)
        cos_e = math.cos(elev_rad)
        air_mass = 1.0 / max(0.08, sin_e + 0.50572 * math.pow(elev + 6.07995, -1.6364))
        atm_trans = math.pow(0.76, math.pow(air_mass, 0.678))
        cos_inc = max(
            0.0,
            sin_e * math.cos(tilt_rad)
            + cos_e * math.sin(tilt_rad) * math.cos(math.radians(az_sun) - az_panel_rad),
        )
        # Direct beam on tilted plane + diffuse sky component
        clear_sky_factor = min(1.0, atm_trans * (0.85 * cos_inc + 0.15 * sin_e))

        mid_s = mid.timestamp() if mid.tzinfo else mid.replace(tzinfo=UTC).timestamp()
        trans = _lookup_transmittance(mid_s)
        out.append(max(0.0, min(peak_ac_w, peak_ac_w * clear_sky_factor * trans)))

    return out


def build_solar_forecast(
    slot_intervals: list[tuple[datetime, datetime]],
    solar_attributes: dict[str, Any] | None = None,
    weather_forecasts: list[dict[str, Any]] | None = None,
    latitude: float = 51.9,
    longitude: float = 4.5,
    pv_peak_kwp: float = 0.0,
    pv_tilt_deg: float = 35.0,
    pv_azimuth_deg: float = 180.0,
) -> list[float]:
    """Return PV watt forecast per slot using primary solar entity or weather.* fallback."""
    primary = align_solar_forecast(slot_intervals, solar_attributes)
    if primary is not None:
        return primary
    if pv_peak_kwp > 0.0:
        return estimate_solar_from_weather(
            slot_intervals=slot_intervals,
            weather_forecasts=weather_forecasts,
            latitude=latitude,
            longitude=longitude,
            pv_peak_kwp=pv_peak_kwp,
            pv_tilt_deg=pv_tilt_deg,
            pv_azimuth_deg=pv_azimuth_deg,
        )
    return [0.0] * len(slot_intervals)


def detect_solar_curtailment(
    *,
    smart_feed_in_enabled: bool,
    slot_time: datetime,
    latitude: float,
    longitude: float,
    expected_solar_w: float,
    actual_pv_w: float | None,
    has_pv_sensor: bool,
    market_price_non_positive: bool,
    min_expected_solar_w: float = CURTAILMENT_MIN_EXPECTED_SOLAR_W,
    max_actual_ratio: float = CURTAILMENT_MAX_ACTUAL_RATIO,
    min_actual_floor_w: float = CURTAILMENT_MIN_ACTUAL_FLOOR_W,
) -> bool:
    """Reactively detect probable Smart Feed-In (Slim Terugleveren) inverter curtailment.

    Returns True only when Smart Feed-In is enabled, a live PV sensor is configured and
    available, bare market price is <= 0 €/kWh (or sell price <= 0 fallback), it is daytime
    (solar elevation > 0°), expected solar generation is meaningful (>= 300 W), and actual
    PV drops sharply (< 15% of expected or < 50 W).
    """
    if not smart_feed_in_enabled:
        return False
    if not has_pv_sensor or actual_pv_w is None:
        return False
    if not market_price_non_positive:
        return False
    expected_w = float(expected_solar_w)
    if expected_w < float(min_expected_solar_w):
        return False
    if solar_elevation_deg(slot_time, latitude, longitude) <= 0.0:
        return False
    actual_w = max(0.0, float(actual_pv_w))
    threshold_w = max(float(min_actual_floor_w), expected_w * float(max_actual_ratio))
    return actual_w < threshold_w


def apply_live_solar_nowcast(
    solar_forecast_w: list[float],
    slot_intervals: list[tuple[datetime, datetime]],
    now: datetime,
    current_pv_w: float | None = None,
    unforecasted_p1_export_w: float = 0.0,
    *,
    curtailed: bool = False,
) -> list[float]:
    """Blend live solar production / P1 export surplus into the immediate horizon (~1.5h).

    Ensures that if clouds clear unexpectedly and P1 flips negative (exporting to grid),
    the current slot immediately sees the real solar surplus so the LP can schedule
    charging for later profit arbitrage instead of spilling energy to the grid.

    When `curtailed` is True (active Smart Feed-In inverter curtailment), live PV is only
    applied to the currently active slot (index 0) and is NOT propagated into upcoming
    forecast slots so positive-price solar generation is not dragged down.
    """
    if not solar_forecast_w or len(solar_forecast_w) != len(slot_intervals):
        return solar_forecast_w

    live_w = max(0.0, float(current_pv_w or 0.0), float(unforecasted_p1_export_w))
    if current_pv_w is None and unforecasted_p1_export_w <= 0.0:
        return list(solar_forecast_w)

    blended = list(solar_forecast_w)
    for i, (start, _end) in enumerate(slot_intervals):
        if curtailed and i > 0:
            break
        lead_hours = max(0.0, (start - now).total_seconds() / 3600.0)
        if lead_hours >= 1.5:
            break
        weight = 0.80 * math.exp(-lead_hours / 0.5)
        est = weight * live_w + (1.0 - weight) * blended[i]
        # For the active current slot (i == 0), never under-estimate confirmed live surplus
        if i == 0 and live_w > est:
            est = live_w
        blended[i] = max(0.0, est)
    return blended
