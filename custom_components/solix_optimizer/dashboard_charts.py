"""ApexCharts 24h Battery Plan & Dynamic Electricity Prices card builders for SolixFlow."""

from __future__ import annotations

from typing import Any


def build_battery_mode_timeline(
    action_ent: str, day_offset: int = 0, has_tomorrow_prices: bool = True
) -> dict[str, Any]:
    """Build a compact 24h Battery Mode Timeline ApexCharts strip aligned with the plan & price charts.

    Uses `custom:apexcharts-card` instead of styled HTML in a Markdown card because Home Assistant's
    `<ha-markdown>` DOMPurify sanitizer strips inline `style` / `bgcolor` attributes.
    """
    if day_offset == 1 and not has_tomorrow_prices:
        return {
            "type": "markdown",
            "content": (
                "### Battery Mode Timeline\n"
                "*Tomorrow's prices not available yet — battery plan unavailable.*"
            ),
        }

    is_today = day_offset == 0
    if day_offset > 0:
        span_cfg: dict[str, Any] = {"start": "day", "offset": f"+{day_offset}d"}
    elif day_offset < 0:
        span_cfg = {"start": "day", "offset": f"{day_offset}d"}
    else:
        span_cfg = {"start": "day"}
    now_cfg: dict[str, Any] = {"show": True, "label": "Now"} if is_today else {"show": False}

    mode_specs = (
        ("Charge", "#2ecc71", "s.action === 'charge'"),
        ("Self-Consumption", "#3498db", "s.action === 'self_consumption'"),
        ("Grid Export", "#e67e22", "s.action === 'discharge_export'"),
        ("Idle", "#64748B", "(!s.action || s.action === 'idle')"),
    )
    series: list[dict[str, Any]] = [
        {
            "entity": action_ent,
            "name": name,
            "type": "column",
            "yaxis_id": "mode",
            "color": color,
            "opacity": 0.95,
            "stroke_width": 0,
            "show": {"in_header": False, "legend_value": False},
            "data_generator": (
                "return (entity.attributes.schedule || [])"
                f".map(s => [new Date(s.start).getTime(), ({cond}) ? 1 : null]);"
            ),
        }
        for name, color, cond in mode_specs
    ]

    return {
        "type": "custom:apexcharts-card",
        "header": {
            "show": True,
            "title": "Battery Mode Timeline",
            "show_states": False,
        },
        "graph_span": "24h",
        "span": span_cfg,
        "now": now_cfg,
        "apex_config": {
            "chart": {"height": 165, "stacked": True, "toolbar": {"show": False}},
            "plotOptions": {"bar": {"columnWidth": "100%", "borderRadius": 0}},
            "legend": {
                "show": True,
                "position": "top",
                "horizontalAlign": "center",
                "fontSize": "16px",
                "itemMargin": {"horizontal": 22, "vertical": 6},
                "markers": {"width": 14, "height": 14},
            },
            "grid": {
                "show": False,
                "padding": {"top": 4, "bottom": 0, "left": 73, "right": 54},
            },
            "xaxis": build_compact_time_xaxis(),
            "tooltip": {
                "shared": False,
                "intersect": True,
                "followCursor": True,
                "x": {"format": "ddd HH:mm"},
                "y": {
                    "formatter": "EVAL:function() { return ''; }",
                    "title": {"formatter": "EVAL:function(seriesName) { return seriesName; }"},
                },
            },
        },
        "yaxis": [
            {
                "id": "mode",
                "min": 0,
                "max": 2.6,
                "show": False,
            }
        ],
        "series": series,
    }


def build_compact_time_xaxis() -> dict[str, Any]:
    """Build compact 24h local-time X-axis config so tick labels do not overlap on mobile."""
    return {
        "labels": {
            "format": "HH:mm",
            "datetimeUTC": False,
            "hideOverlappingLabels": True,
            "rotate": 0,
        }
    }


def build_apex_chart_pair(
    action_ent: str,
    axis_limit: int,
    day_label: str,
    day_offset: int = 0,
    has_tomorrow_prices: bool = True,
) -> list[dict[str, Any]]:
    """Build a fixed 24h Battery Plan + Dynamic Prices ApexCharts pair for any day offset."""
    if day_offset == 1 and not has_tomorrow_prices:
        return []
    is_today = day_offset == 0
    is_past = day_offset < 0
    if day_offset > 0:
        span_cfg: dict[str, Any] = {"start": "day", "offset": f"+{day_offset}d"}
    elif day_offset < 0:
        span_cfg = {"start": "day", "offset": f"{day_offset}d"}
    else:
        span_cfg = {"start": "day"}
    now_cfg: dict[str, Any] = {"show": True, "label": "Now"} if is_today else {"show": False}
    # On Today, use `header.show_states: True` with `in_header: "before_now"` so all 6
    # readouts show exact live Now values (ApexCharts `legend_value` always shows 23:45).
    # On Tomorrow and Past days, hide header states and show a clean centered 16px legend.
    battery_series_show: dict[str, Any] = (
        {"in_header": "before_now", "legend_value": False}
        if is_today
        else {"in_header": False, "legend_value": False}
    )
    plan_noun = "History" if is_past else "Plan"
    title_prefix = f"{day_label}'s" if day_label in ("Today", "Tomorrow", "Yesterday") else f"{day_label} —"

    battery_card: dict[str, Any] = {
        "type": "custom:apexcharts-card",
        "header": {
            "show": True,
            "title": f"{title_prefix} Battery {plan_noun}",
            "show_states": is_today,
        },
        "graph_span": "24h",
        "span": span_cfg,
        "now": now_cfg,
        "apex_config": {
            "chart": {"height": 300 if is_today else 350, "stacked": False},
            "legend": {
                "show": not is_today,
                "position": "top",
                "horizontalAlign": "center",
                "fontSize": "16px",
                "itemMargin": {"horizontal": 22, "vertical": 6},
                "markers": {"width": 14, "height": 14},
            },
            "grid": {"borderColor": "rgba(255,255,255,0.08)"},
            "xaxis": build_compact_time_xaxis(),
            "annotations": {
                "yaxis": [
                    {
                        "y": 0,
                        "yAxisIndex": 0,
                        "borderColor": "rgba(255,255,255,0.28)",
                        "strokeDashArray": 0,
                    }
                ]
            },
            "tooltip": {"shared": True, "intersect": False, "x": {"format": "ddd HH:mm"}},
        },
        "yaxis": [
            {
                "id": "power",
                "min": "|-250|",
                "max": axis_limit,
                "decimals": 0,
                "apex_config": {
                    "tickAmount": 6,
                    "forceNiceScale": True,
                    "title": {"text": "Power (W)"},
                },
            },
            {
                "id": "soc",
                "opposite": True,
                "min": 0,
                "max": 100,
                "decimals": 0,
                "apex_config": {"tickAmount": 5, "title": {"text": "SoC (%)"}},
            },
        ],
        "series": [
            {
                "entity": action_ent,
                "name": "Solar (PV)",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#f1c40f",
                "opacity": 0.50,
                "stroke_width": 2,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.solar_w ?? s.solar_charge_w ?? null]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Battery Charge",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#2ecc71",
                "opacity": 0.45,
                "stroke_width": 2,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), "
                    "s.charge_w ?? ((s.solar_charge_w != null || s.grid_charge_w != null) "
                    "? ((s.solar_charge_w || 0) + (s.grid_charge_w || 0)) : null)]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Self-Consumption (Home)",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#3498db",
                "opacity": 0.35,
                "stroke_width": 1.2,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.self_consumption_w]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Grid Export (Sell)",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#e67e22",
                "opacity": 0.50,
                "stroke_width": 2,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.grid_export_w ?? s.export_w]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Grid Consumption (Import)",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#ff6b6b",
                "opacity": 0.22,
                "stroke_width": 1.2,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.grid_import_w ?? null]);"
                ),
            },
            {
                "entity": action_ent,
                "name": (
                    "Current / Planned SoC (%)"
                    if is_today
                    else ("Battery SoC (%)" if is_past else "Planned SoC (%)")
                ),
                "unit": "%",
                "type": "line",
                "curve": "straight",
                "yaxis_id": "soc",
                "color": "#e0e0e0",
                "stroke_width": 2.5,
                "show": dict(battery_series_show),
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.soc_start_pct ?? s.soc_pct]);"
                ),
            },
        ],
    }

    # On Today, show live current Buy/Sell ("before_now") alongside daily Average Buy/Sell.
    # On Tomorrow and Past Days, the plotted series' last point (23:45) is not meaningful
    # as a header summary, so hide it from the header and show Average Buy/Sell instead.
    price_line_show: dict[str, Any] = (
        {"in_header": "before_now"}
        if is_today
        else {"in_header": False, "legend_value": False}
    )
    price_series: list[dict[str, Any]] = [
        {
            "entity": action_ent,
            "name": "Current Buy Price (€/kWh)" if is_today else "Buy Price (€/kWh)",
            "unit": " €/kWh",
            "type": "area",
            "curve": "stepline",
            "yaxis_id": "price",
            "color": "#e74c3c",
            "opacity": 0.25,
            "stroke_width": 2,
            "float_precision": 5,
            "show": dict(price_line_show),
            "data_generator": (
                "return (entity.attributes.schedule || [])"
                ".map(s => [new Date(s.start).getTime(), s.buy_price]);"
            ),
        },
        {
            "entity": action_ent,
            "name": "Current Sell / Feed-In (€/kWh)"
            if is_today
            else "Sell / Feed-In (€/kWh)",
            "unit": " €/kWh",
            "type": "line",
            "curve": "stepline",
            "yaxis_id": "price",
            "color": "#1abc9c",
            "stroke_width": 2,
            "float_precision": 5,
            "show": dict(price_line_show),
            "data_generator": (
                "return (entity.attributes.schedule || [])"
                ".map(s => [new Date(s.start).getTime(), s.sell_price]);"
            ),
        },
        {
            "entity": action_ent,
            "attribute": "average_buy_price",
            "name": "Average Buy (€/kWh)",
            "unit": " €/kWh",
            "yaxis_id": "price",
            "color": "#e67e22",
            "float_precision": 5,
            "show": {"in_header": "raw", "in_chart": False, "legend_value": False},
        },
        {
            "entity": action_ent,
            "attribute": "average_sell_price",
            "name": "Average Sell (€/kWh)",
            "unit": " €/kWh",
            "yaxis_id": "price",
            "color": "#16a085",
            "float_precision": 5,
            "show": {"in_header": "raw", "in_chart": False, "legend_value": False},
        },
    ]

    price_card: dict[str, Any] = {
        "type": "custom:apexcharts-card",
        "header": {
            "show": True,
            "title": f"{title_prefix} Electricity Prices",
            "show_states": True,
        },
        "graph_span": "24h",
        "span": span_cfg,
        "now": now_cfg,
        "apex_config": {
            "chart": {"height": 180},
            "legend": {"position": "top"},
            "grid": {
                "borderColor": "rgba(255,255,255,0.08)",
                "padding": {"left": 28, "right": 68},
            },
            "xaxis": build_compact_time_xaxis(),
            "tooltip": {"shared": True, "intersect": False, "x": {"format": "ddd HH:mm"}},
        },
        "yaxis": [
            {
                "id": "price",
                "decimals": 4,
                "apex_config": {"title": {"text": "€/kWh"}},
            }
        ],
        "series": price_series,
    }
    return [battery_card, price_card]
