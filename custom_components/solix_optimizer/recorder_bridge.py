"""Home Assistant Recorder, external service, and .storage/ recovery bridges.

Isolates all read-only Recorder queries (2-tier Long-Term Statistics + bounded
state history fallback), weather/Nord Pool service calls, and reinstall `.storage/`
auto-recovery from the core coordinator orchestration loop.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .backfill import (
    BackfillSensorConfig,
    ChartHistoryBackfillConfig,
    entities_needing_state_history_fallback,
)
from .const import (
    CONF_BATTERY_CHARGE_POWER_ENTITIES,
    CONF_BATTERY_DISCHARGE_POWER_ENTITIES,
    CONF_BATTERY_POWER_ENTITIES,
    CONF_BATTERY_SOC_ENTITIES,
    CONF_INVERT_BATTERY_POWER_SIGN,
    CONF_P1_EXPORT_POWER_ENTITY,
    CONF_P1_IMPORT_POWER_ENTITY,
    CONF_P1_NET_POWER_ENTITY,
    CONF_PRICE_BUY_ENTITY,
    CONF_PRICE_SELL_ENTITY,
    CONF_PV_COUPLING_MODE,
    CONF_PV_POWER_ENTITY,
    PRICING_MODE_SPOT_FORMULA,
    PV_COUPLING_AC,
)
from .price_adapter import TariffConfig, convert_nordpool_service_response

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


def find_latest_legacy_store_data(
    hass: HomeAssistant,
    key_prefix: str,
    current_entry_id: str,
) -> dict[str, Any] | None:
    """Scan /config/.storage/ for the newest prior SolixFlow store file on reinstall."""
    try:
        storage_dir = Path(hass.config.path(".storage"))
    except Exception:  # noqa: BLE001
        return None
    if not storage_dir.is_dir():
        return None

    current_name = f"{key_prefix}_{current_entry_id}"
    candidates: list[tuple[float, Path]] = []
    for path in storage_dir.glob(f"{key_prefix}_*"):
        if not path.is_file() or path.name == current_name:
            continue
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)

    for _, path in candidates:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        data = raw.get("data") if isinstance(raw, dict) else None
        if isinstance(data, dict) and data:
            _LOGGER.info(
                "Recovered existing SolixFlow %s data from previous install (%s)",
                key_prefix,
                path.name,
            )
            return data
    return None


async def async_get_weather_forecasts(
    hass: HomeAssistant,
    weather_ent: str | None,
) -> list[dict[str, Any]] | None:
    """Fetch hourly weather forecasts via HA weather.get_forecasts for solar fallback."""
    target_ent = weather_ent
    if not target_ent and hasattr(hass, "states") and hasattr(hass.states, "async_all"):
        # Auto-discover the first available weather.* entity if user left fallback blank
        for st in hass.states.async_all("weather"):
            if st.state not in ("unknown", "unavailable"):
                target_ent = st.entity_id
                break
    if not target_ent:
        return None
    try:
        resp = await hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": target_ent, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
        if isinstance(resp, dict) and target_ent in resp:
            return resp[target_ent].get("forecast")
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Weather fallback forecast unavailable: %s", err)
    return None


async def async_fetch_forecast_solar_attributes(
    hass: HomeAssistant,
    entity_id: str | None,
) -> dict[str, Any] | None:
    """Fetch Today+Tomorrow hourly solar forecast from HA Core Forecast.Solar.

    HA's built-in Forecast.Solar integration no longer puts hourly `watts` in sensor
    attributes. This bridge reads Forecast.Solar's cached Energy platform forecast
    (`async_get_solar_forecast` -> `wh_hours`, 0 extra HTTP calls) or calls
    `forecast_solar.get_forecast` if registered, returning `None` cleanly on outages.
    """
    if not entity_id:
        return None
    try:
        from homeassistant.helpers import entity_registry as er

        reg_entry = er.async_get(hass).async_get(entity_id)
    except Exception:  # noqa: BLE001
        return None
    if reg_entry is None or reg_entry.platform != "forecast_solar":
        return None

    # 1. Prefer HA Core's in-RAM Energy solar forecast provider (zero extra API calls)
    if reg_entry.config_entry_id:
        try:
            from homeassistant.components.forecast_solar import energy as fs_energy

            forecast = await fs_energy.async_get_solar_forecast(
                hass, reg_entry.config_entry_id
            )
            if isinstance(forecast, dict) and forecast.get("wh_hours"):
                return {"wh_hours": forecast["wh_hours"]}
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Forecast.Solar energy forecast unavailable: %s", err)

    # 2. Fallback to `forecast_solar.get_forecast` action if available
    if (
        hasattr(hass, "services")
        and hass.services.has_service("forecast_solar", "get_forecast")
        and reg_entry.device_id
    ):
        try:
            resp = await hass.services.async_call(
                "forecast_solar",
                "get_forecast",
                {"device_id": reg_entry.device_id},
                blocking=True,
                return_response=True,
            )
            if isinstance(resp, dict) and resp:
                return resp
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("forecast_solar.get_forecast action failed: %s", err)

    return None


async def async_fetch_official_nordpool_attributes(
    hass: HomeAssistant,
    entity_id: str,
    now: datetime,
) -> dict[str, Any] | None:
    """Fetch today & tomorrow 15-min prices from official HA Core Nord Pool actions."""
    has_indices = hass.services.has_service("nordpool", "get_price_indices_for_date")
    has_prices = hass.services.has_service("nordpool", "get_prices_for_date")
    if not has_indices and not has_prices:
        return None
    from homeassistant.helpers import entity_registry as er

    reg_entry = er.async_get(hass).async_get(entity_id)
    if reg_entry is None or reg_entry.platform != "nordpool" or not reg_entry.config_entry_id:
        return None

    async def _call_date(date_str: str) -> dict[str, Any] | None:
        # Prefer 15-minute quarter-hour resolution via get_price_indices_for_date
        if has_indices:
            try:
                resp = await hass.services.async_call(
                    "nordpool",
                    "get_price_indices_for_date",
                    {
                        "config_entry": reg_entry.config_entry_id,
                        "date": date_str,
                        "resolution": 15,
                    },
                    blocking=True,
                    return_response=True,
                )
                if isinstance(resp, dict) and any(resp.values()):
                    return resp
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Nord Pool 15-min indices unavailable for %s (%s); trying get_prices_for_date",
                    date_str,
                    err,
                )
        if has_prices:
            try:
                return await hass.services.async_call(
                    "nordpool",
                    "get_prices_for_date",
                    {"config_entry": reg_entry.config_entry_id, "date": date_str},
                    blocking=True,
                    return_response=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Nord Pool prices unavailable for %s: %s", date_str, err)
        return None

    today_str = now.date().isoformat()
    tomorrow_str = (now.date() + timedelta(days=1)).isoformat()
    today_resp = await _call_date(today_str)
    tomorrow_resp = await _call_date(tomorrow_str)

    attrs = convert_nordpool_service_response(today_resp, tomorrow_resp)
    return attrs if attrs.get("prices") else None


def build_backfill_sensor_config(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
) -> BackfillSensorConfig:
    """Resolve sensor entity IDs and units from HA state machine for load backfill."""
    p1_net_ent = cfg.get(CONF_P1_NET_POWER_ENTITY)
    p1_imp_ent = cfg.get(CONF_P1_IMPORT_POWER_ENTITY)
    p1_exp_ent = cfg.get(CONF_P1_EXPORT_POWER_ENTITY)
    pv_ent = cfg.get(CONF_PV_POWER_ENTITY)
    batt_signed_ents = tuple(cfg.get(CONF_BATTERY_POWER_ENTITIES, []))
    batt_ch_ents = tuple(cfg.get(CONF_BATTERY_CHARGE_POWER_ENTITIES, []))
    batt_dis_ents = tuple(cfg.get(CONF_BATTERY_DISCHARGE_POWER_ENTITIES, []))

    all_ids = {
        e
        for e in (
            p1_net_ent,
            p1_imp_ent,
            p1_exp_ent,
            pv_ent,
            *batt_signed_ents,
            *batt_ch_ents,
            *batt_dis_ents,
        )
        if e
    }
    entity_units: dict[str, str | None] = {}
    for ent_id in all_ids:
        st_obj = hass.states.get(ent_id)
        entity_units[ent_id] = (
            st_obj.attributes.get("unit_of_measurement") if st_obj is not None else None
        )

    return BackfillSensorConfig(
        p1_net_entity=p1_net_ent,
        p1_import_entity=p1_imp_ent,
        p1_export_entity=p1_exp_ent,
        pv_entity=pv_ent,
        battery_power_entities=batt_signed_ents,
        battery_charge_entities=batt_ch_ents,
        battery_discharge_entities=batt_dis_ents,
        invert_battery_sign=bool(cfg.get(CONF_INVERT_BATTERY_POWER_SIGN, False)),
        pv_coupling_mode=str(cfg.get(CONF_PV_COUPLING_MODE, PV_COUPLING_AC)),
        entity_units=entity_units,
    )


def build_chart_backfill_config(
    hass: HomeAssistant,
    cfg: Mapping[str, Any],
    *,
    tariff_cfg: TariffConfig,
    fallback_soc_pct: float,
    fallback_buy_price: float,
    fallback_sell_price: float,
) -> ChartHistoryBackfillConfig:
    """Resolve sensor IDs, units, and tariff mode for 7-day chart history backfill."""
    sensors = build_backfill_sensor_config(hass, cfg)
    soc_ents = tuple(cfg.get(CONF_BATTERY_SOC_ENTITIES, []))
    price_buy_ent = cfg.get(CONF_PRICE_BUY_ENTITY)
    price_sell_ent = cfg.get(CONF_PRICE_SELL_ENTITY)

    extra_units: dict[str, str | None] = {}
    for ent_id in (*soc_ents, price_buy_ent, price_sell_ent):
        if not ent_id:
            continue
        st_obj = hass.states.get(ent_id)
        unit = st_obj.attributes.get("unit_of_measurement") if st_obj else None
        extra_units[ent_id] = str(unit) if unit is not None else None

    # Official HA Core Nord Pool exposes raw wholesale spot prices -> apply spot formula
    effective_tariff = tariff_cfg
    if price_buy_ent:
        from homeassistant.helpers import entity_registry as er

        reg_ent = er.async_get(hass).async_get(price_buy_ent)
        if reg_ent is not None and reg_ent.platform == "nordpool":
            effective_tariff = replace(tariff_cfg, pricing_mode=PRICING_MODE_SPOT_FORMULA)

    return ChartHistoryBackfillConfig(
        sensors=sensors,
        battery_soc_entities=soc_ents,
        price_buy_entity=price_buy_ent,
        price_sell_entity=price_sell_ent,
        tariff=effective_tariff,
        fallback_soc_pct=fallback_soc_pct,
        fallback_buy_price=fallback_buy_price,
        fallback_sell_price=fallback_sell_price,
        extra_entity_units=extra_units,
    )


async def async_fetch_recorder_backfill_data(
    hass: HomeAssistant,
    *,
    stat_ids: Iterable[str],
    stats_start: datetime,
    hist_start: datetime,
    end_time: datetime,
    context_label: str,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], bool] | None:
    """Query 2-tier HA Recorder data: Long-Term Statistics + bounded state-history fallback.

    Returns ``(statistics, state_history, history_ok)`` or ``None`` if Recorder is
    unavailable or ``stat_ids`` is empty. Strictly read-only and non-blocking.
    """
    stat_id_set = set(stat_ids)
    if not stat_id_set:
        return None

    try:
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period
    except ImportError:
        _LOGGER.debug("Recorder statistics unavailable; skipping %s", context_label)
        return None

    try:
        recorder = get_instance(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug(
            "Recorder instance unavailable; skipping %s: %s", context_label, err
        )
        return None

    stats: dict[str, list[dict[str, Any]]] = {}
    try:
        stats = await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            stats_start,
            end_time,
            stat_id_set,
            "hour",
            None,
            {"mean"},
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Recorder statistics %s query failed: %s", context_label, err)

    missing_ids = entities_needing_state_history_fallback(stat_id_set, stats, hist_start)
    state_history: dict[str, list[Any]] = {}
    history_ok = not missing_ids
    if missing_ids:
        try:
            from homeassistant.components.recorder.history import get_significant_states

            state_history = await recorder.async_add_executor_job(
                partial(
                    get_significant_states,
                    hass,
                    hist_start,
                    end_time,
                    missing_ids,
                    include_start_time_state=True,
                    significant_changes_only=True,
                    minimal_response=True,
                    no_attributes=True,
                )
            )
            history_ok = True
        except ImportError:
            _LOGGER.debug(
                "Recorder state history unavailable; skipping %s fallback", context_label
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Recorder state history %s fallback failed: %s", context_label, err
            )

    return stats, state_history, history_ok


async def async_fetch_recorder_gap_data(
    hass: HomeAssistant,
    *,
    entity_ids: Iterable[str],
    start_time: datetime,
    end_time: datetime,
    context_label: str = "chart gap backfill",
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Any]], bool] | None:
    """Query high-resolution Recorder state history + 5-min statistics for a gap window.

    Strictly read-only and bounded to ``[start_time, end_time]`` so recent 15-minute
    outage gaps can be reconstructed accurately without waiting for hourly LTS rollups.
    """
    entity_list = sorted(set(entity_ids))
    if not entity_list or end_time <= start_time:
        return None

    try:
        from homeassistant.components.recorder import get_instance
    except ImportError:
        _LOGGER.debug("Recorder unavailable; skipping %s", context_label)
        return None

    try:
        recorder = get_instance(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug(
            "Recorder instance unavailable; skipping %s: %s", context_label, err
        )
        return None

    state_history: dict[str, list[Any]] = {}
    history_ok = False
    try:
        from homeassistant.components.recorder.history import get_significant_states

        state_history = await recorder.async_add_executor_job(
            partial(
                get_significant_states,
                hass,
                start_time,
                end_time,
                entity_list,
                include_start_time_state=True,
                significant_changes_only=True,
                minimal_response=True,
                no_attributes=True,
            )
        )
        history_ok = True
    except ImportError:
        _LOGGER.debug("Recorder state history unavailable; skipping %s", context_label)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Recorder state history %s query failed: %s", context_label, err)

    stats: dict[str, list[dict[str, Any]]] = {}
    try:
        from homeassistant.components.recorder.statistics import statistics_during_period

        stats = await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            start_time,
            end_time,
            set(entity_list),
            "5minute",
            None,
            {"mean"},
        )
    except ImportError:
        _LOGGER.debug("Recorder 5-min statistics unavailable; skipping %s", context_label)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Recorder 5-min statistics %s query failed: %s", context_label, err)

    return stats, state_history, history_ok
