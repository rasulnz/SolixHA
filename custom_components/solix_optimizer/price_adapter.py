"""Provider-agnostic dynamic electricity price adapter (Nord Pool, ENTSO-E, generic HA sensors).

Supports Home Assistant's official Nord Pool integration (15-minute quarter-hour
indices and hourly delivery periods) as well as generic HA dynamic tariff sensor
attribute schemas, and computes exact all-in buy and sell prices including Energy
Provider fees, Dutch energiebelasting (EB), 21% BTW (VAT), and saldering rules.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .const import (
    DEFAULT_APPLY_VAT_TO_SELL,
    DEFAULT_BUY_FEE_EX_VAT,
    DEFAULT_ENERGY_TAX_EX_VAT,
    DEFAULT_SALDERING_ENABLED,
    DEFAULT_SELL_FEE_EX_VAT,
    DEFAULT_VAT_RATE,
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
    PRICING_MODE_SEPARATE_ALL_IN,
    PRICING_MODE_SPOT_FORMULA,
)
from .models import PriceSlot


@dataclass(slots=True)
class TariffConfig:
    """Tariff fee, tax, and VAT parameters (editable in Options Flow)."""

    pricing_mode: str = PRICING_MODE_BUY_ALL_IN_DERIVED_SELL
    vat_rate: float = DEFAULT_VAT_RATE
    energy_tax_ex_vat: float = DEFAULT_ENERGY_TAX_EX_VAT
    buy_fee_ex_vat: float = DEFAULT_BUY_FEE_EX_VAT
    sell_fee_ex_vat: float = DEFAULT_SELL_FEE_EX_VAT
    apply_vat_to_sell: bool = DEFAULT_APPLY_VAT_TO_SELL
    saldering_enabled: bool = DEFAULT_SALDERING_ENABLED
    sell_sensor_is_ex_vat: bool = False
    sell_sensor_extra_fee: float = 0.0


def _parse_dt(raw: Any) -> datetime | None:
    """Parse ISO string or datetime into a datetime object."""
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


def _extract_raw_series(attributes: dict[str, Any]) -> list[tuple[datetime, datetime | None, float]]:
    """Extract (start, optional_end, price_eur_kwh) tuples from any common HA tariff sensor."""
    if not isinstance(attributes, dict):
        return []

    raw_items: list[Any] = []

    # 1. Generic / EnergyZero 'prices' list
    if isinstance(attributes.get("prices"), list) and attributes["prices"]:
        raw_items.extend(attributes["prices"])
    # 2. Nord Pool 'raw_today' + 'raw_tomorrow'
    elif isinstance(attributes.get("raw_today"), list):
        raw_items.extend(attributes["raw_today"])
        if isinstance(attributes.get("raw_tomorrow"), list):
            raw_items.extend(attributes["raw_tomorrow"])
    # 3. ENTSO-E 'prices_today' + 'prices_tomorrow'
    elif isinstance(attributes.get("prices_today"), list):
        raw_items.extend(attributes["prices_today"])
        if isinstance(attributes.get("prices_tomorrow"), list):
            raw_items.extend(attributes["prices_tomorrow"])
    # 4. EnergyZero / Tibber 'today' + 'tomorrow'
    elif isinstance(attributes.get("today"), list):
        raw_items.extend(attributes["today"])
        if isinstance(attributes.get("tomorrow"), list):
            raw_items.extend(attributes["tomorrow"])
    # 5. Zonneplan 'forecast' or generic 'data'
    elif isinstance(attributes.get("forecast"), list):
        raw_items.extend(attributes["forecast"])
    elif isinstance(attributes.get("data"), list):
        raw_items.extend(attributes["data"])

    entries: list[tuple[datetime, datetime | None, float]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue

        start_raw = (
            item.get("from")
            or item.get("start")
            or item.get("time")
            or item.get("timestamp")
            or item.get("datetime")
            or item.get("startsAt")
        )
        end_raw = item.get("till") or item.get("end") or item.get("endsAt")

        price_raw = None
        for key in ("price", "value", "total", "electricity_price", "market_price"):
            if key in item and item[key] is not None:
                price_raw = item[key]
                break

        start_dt = _parse_dt(start_raw)
        if start_dt is None or price_raw is None:
            continue

        try:
            price = float(price_raw)
        except (TypeError, ValueError):
            continue

        # Zonneplan sometimes reports electricity_price in 1e-7 EUR (e.g. 2500000 = €0.25/kWh)
        if "electricity_price" in item and abs(price) > 1000.0:
            price = price / 10_000_000.0

        end_dt = _parse_dt(end_raw) if end_raw is not None else None
        entries.append((start_dt, end_dt, price))

    # Sort chronologically and deduplicate by start timestamp
    entries.sort(key=lambda e: e[0])
    dedup: list[tuple[datetime, datetime | None, float]] = []
    for entry in entries:
        if dedup and dedup[-1][0] == entry[0]:
            dedup[-1] = entry
        else:
            dedup.append(entry)
    return dedup


def _fill_missing_ends(
    entries: list[tuple[datetime, datetime | None, float]],
) -> list[tuple[datetime, datetime, float]]:
    """Infer interval end timestamps when a provider only supplies start timestamps."""
    if not entries:
        return []

    # Infer default step from consecutive entries (15 min or 60 min)
    default_step = timedelta(hours=1)
    if len(entries) >= 2:
        deltas = [
            (entries[i + 1][0] - entries[i][0]).total_seconds()
            for i in range(len(entries) - 1)
            if (entries[i + 1][0] - entries[i][0]).total_seconds() > 0
        ]
        if deltas:
            min_delta = min(deltas)
            default_step = timedelta(seconds=min_delta)

    resolved: list[tuple[datetime, datetime, float]] = []
    for i, (start, end, price) in enumerate(entries):
        if end is None or end <= start:
            if i + 1 < len(entries) and entries[i + 1][0] > start:
                step = entries[i + 1][0] - start
                # Guard against multi-hour gaps
                end = start + (step if step <= timedelta(hours=1) else default_step)
            else:
                end = start + default_step
        resolved.append((start, end, price))
    return resolved


def compute_effective_prices(
    raw_buy: float,
    raw_sell: float | None,
    tariff: TariffConfig,
) -> tuple[float, float]:
    """Compute effective all-in (buy_price, sell_price) in €/kWh for one slot."""
    vat_mult = 1.0 + tariff.vat_rate
    sell_vat_mult = vat_mult if tariff.apply_vat_to_sell else 1.0

    if tariff.pricing_mode == PRICING_MODE_SPOT_FORMULA:
        spot = raw_buy
        buy_p = (spot + tariff.buy_fee_ex_vat + tariff.energy_tax_ex_vat) * vat_mult
        sell_base = (spot - tariff.sell_fee_ex_vat) * sell_vat_mult
        if tariff.saldering_enabled:
            sell_p = sell_base + tariff.energy_tax_ex_vat * vat_mult
        else:
            sell_p = sell_base
        return buy_p, min(sell_p, buy_p)

    if tariff.pricing_mode == PRICING_MODE_SEPARATE_ALL_IN and raw_sell is not None:
        buy_p = raw_buy
        sell_p = raw_sell
        if tariff.sell_sensor_is_ex_vat:
            sell_p = sell_p * sell_vat_mult
        sell_p = sell_p - tariff.sell_sensor_extra_fee
        return buy_p, min(sell_p, buy_p)

    # Default: PRICING_MODE_BUY_ALL_IN_DERIVED_SELL (also fallback if sell sensor unavailable)
    buy_p = raw_buy
    # Back out spot price from all-in buy price
    spot_est = (buy_p / vat_mult) - tariff.buy_fee_ex_vat - tariff.energy_tax_ex_vat
    if tariff.saldering_enabled:
        # Under saldering, feed-in offsets EB (always incl. VAT) + spot, minus feed-in fee
        sell_p = (
            (spot_est - tariff.sell_fee_ex_vat) * sell_vat_mult
            + tariff.energy_tax_ex_vat * vat_mult
        )
    else:
        # Non-saldering: no EB refund, only spot minus feed-in fee (with configurable VAT)
        sell_p = (spot_est - tariff.sell_fee_ex_vat) * sell_vat_mult
    return buy_p, min(sell_p, buy_p)


def estimate_bare_spot_price(
    buy_price: float,
    tariff: TariffConfig,
    *,
    spot_price: float | None = None,
) -> float | None:
    """Return bare market/spot price (€/kWh), or None in separate_buy_sell mode."""
    if spot_price is not None:
        return float(spot_price)
    if tariff.pricing_mode == PRICING_MODE_SEPARATE_ALL_IN:
        return None
    vat_mult = 1.0 + tariff.vat_rate
    if vat_mult <= 0.0:
        return None
    return (float(buy_price) / vat_mult) - tariff.buy_fee_ex_vat - tariff.energy_tax_ex_vat


def is_market_price_non_positive(
    buy_price: float,
    sell_price: float,
    tariff: TariffConfig,
    *,
    spot_price: float | None = None,
) -> bool:
    """Return True when bare market/spot price is <= 0 €/kWh (falls back to sell_price <= 0)."""
    bare_spot = estimate_bare_spot_price(buy_price, tariff, spot_price=spot_price)
    if bare_spot is not None:
        return bare_spot <= 1e-9
    return float(sell_price) <= 1e-9


def build_price_slots(
    buy_attributes: dict[str, Any],
    sell_attributes: dict[str, Any] | None = None,
    tariff: TariffConfig | None = None,
    now: datetime | None = None,
) -> list[PriceSlot]:
    """Parse provider attributes into aligned future PriceSlot objects from `now` onward."""
    cfg = tariff or TariffConfig()
    buy_entries = _fill_missing_ends(_extract_raw_series(buy_attributes))
    if not buy_entries:
        return []

    sell_map: dict[datetime, float] = {}
    if sell_attributes:
        for s_start, _, s_price in _fill_missing_ends(_extract_raw_series(sell_attributes)):
            sell_map[s_start] = s_price

    slots: list[PriceSlot] = []
    vat_mult = 1.0 + cfg.vat_rate
    for start, end, raw_buy in buy_entries:
        if now is not None and end <= now:
            continue
        raw_sell = sell_map.get(start)
        buy_p, sell_p = compute_effective_prices(raw_buy, raw_sell, cfg)
        if cfg.pricing_mode == PRICING_MODE_SPOT_FORMULA:
            spot_p: float | None = raw_buy
        elif cfg.pricing_mode == PRICING_MODE_SEPARATE_ALL_IN and raw_sell is not None:
            spot_p = None
        elif vat_mult > 0.0:
            spot_p = (buy_p / vat_mult) - cfg.buy_fee_ex_vat - cfg.energy_tax_ex_vat
        else:
            spot_p = None
        slots.append(
            PriceSlot(
                start=start,
                end=end,
                buy_price=buy_p,
                sell_price=sell_p,
                spot_price=spot_p,
            )
        )

    return slots


def convert_nordpool_service_response(
    today_response: dict[str, Any] | None,
    tomorrow_response: dict[str, Any] | None = None,
    area: str | None = None,
) -> dict[str, Any]:
    """Convert official HA Core `nordpool.get_prices_for_date` responses (EUR/MWh) to EUR/kWh.

    Official HA Core Nord Pool returns `{"NL": [{"start": ..., "end": ..., "price": 120.5}, ...]}`
    where `price` is in EUR/MWh (divided by 1000.0 for EUR/kWh).
    """
    combined: list[dict[str, Any]] = []
    for resp in (today_response, tomorrow_response):
        if not isinstance(resp, dict) or not resp:
            continue
        target_area = area if (area and area in resp) else next(iter(resp.keys()))
        items = resp.get(target_area)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("price") is None:
                continue
            try:
                price_kwh = float(item["price"]) / 1000.0
            except (TypeError, ValueError):
                continue
            combined.append(
                {
                    "start": item.get("start"),
                    "end": item.get("end"),
                    "price": price_kwh,
                }
            )
    return {"prices": combined}
