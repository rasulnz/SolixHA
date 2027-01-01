"""ApexCharts 24h Battery Plan & Dynamic Electricity Prices card builders for SolixFlow."""

from __future__ import annotations

from typing import Any


def build_battery_mode_timeline(
    action_ent: str, day_offset: int = 0, has_tomorrow_prices: bool = True
) -> dict[str, Any]:
    """Build a compact single-row Battery Mode Timeline markdown card using SVG for robust Lovelace sanitization compatibility and hover tooltips."""
    if day_offset == 1 and not has_tomorrow_prices:
        return {
            "type": "markdown",
            "content": (
                "### Battery Mode Timeline\n"
                "*Tomorrow's prices not available yet — battery plan unavailable.*"
            ),
        }

    return {
        "type": "markdown",
        "content": (
            f"{{%- set day_offset = {day_offset} -%}}"
            f"{{%- set is_today = (day_offset == 0) -%}}"
            f"{{%- set sched = state_attr('{action_ent}', 'schedule') or [] -%}}"
            f"### Battery Mode Timeline\n"
            f"{{%- if not sched -%}}"
            f'<svg width="100%" height="24" viewBox="0 0 1440 24" preserveAspectRatio="none" style="display: block; border-radius: 4px; overflow: hidden; background: #64748B;">'
            f'<rect width="1440" height="24" fill="#64748B"><title>No schedule available (Idle 0W)</title></rect>'
            f"</svg>"
            f"{{%- else -%}}"
            f'<svg width="100%" height="24" viewBox="0 0 1440 24" preserveAspectRatio="none" style="display: block; border-radius: 4px; overflow: hidden; background: #64748B;">'
            f"{{%- set total_slots = sched | length -%}}"
            f"{{%- for s in sched -%}}"
            f"{{%- set act = s.action | default('idle') -%}}"
            f"{{%- set title_act = act | replace('_', ' ') | title -%}}"
            f"{{%- set bg = '#2ecc71' if act == 'charge' else ('#3498db' if act == 'self_consumption' else ('#e67e22' if act == 'discharge_export' else '#64748B')) -%}}"
            f"{{%- set x_start = (loop.index0 / total_slots) * 1440 -%}}"
            f"{{%- set x_end = (loop.index / total_slots) * 1440 -%}}"
            f"{{%- set w = x_end - x_start -%}}"
            f'<rect x="{{ x_start }}" y="0" width="{{ w }}" height="24" fill="{{ bg }}">'
            f"<title>{{ s.start[11:16] }} — {{ title_act }} ({{ s.target_w | default(0) }}W)</title>"
            f"</rect>"
            f"{{%- endfor -%}}"
            f"{{%- if is_today -%}}"
            f"{{%- set now_min = (now().hour * 60) + now().minute -%}}"
            f"{{%- if now_min >= 0 and now_min <= 1440 -%}}"
            f'<line x1="{{ now_min }}" y1="0" x2="{{ now_min }}" y2="24" stroke="var(--accent-color, #f1c40f)" stroke-width="3" />'
            f'<circle cx="{{ now_min }}" cy="12" r="4" fill="var(--accent-color, #f1c40f)"><title>Now ({{ now().strftime("%H:%M") }})</title></circle>'
            f"{{%- endif -%}}"
            f"{{%- endif -%}}"
            f"</svg>"
            f"{{%- endif -%}}"
            f'<table width="100%" border="0" cellspacing="0" cellpadding="0" style="font-size: 10px; color: var(--secondary-text-color); margin-top: 2px;">'
            f'<tr><td align="left">00:00</td><td align="center">06:00</td><td align="center">12:00</td><td align="center">18:00</td><td align="right">24:00</td></tr>'
            f"</table>"
        ),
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
    # Use "before_now" on Today (shows live Now value) and boolean True on Tomorrow/Past days
    # (shows computed numeric value from data_generator instead of "raw" string state "idle" -> N/A).
    price_header_mode: str | bool = "before_now" if is_today else True
    plan_noun = "History" if is_past else "Plan"
    title_prefix = f"{day_label}'s" if day_label in ("Today", "Tomorrow", "Yesterday") else f"{day_label} —"

    battery_card: dict[str, Any] = {
        "type": "custom:apexcharts-card",
        "header": {
            "show": True,
            "title": f"{title_prefix} Battery {plan_noun}",
            "show_states": True,
        },
        "graph_span": "24h",
        "span": span_cfg,
        "now": now_cfg,
        "apex_config": {
            "chart": {"height": 300, "stacked": False},
            "legend": {"position": "top"},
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
                "name": "Solar Charge (PV)",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#f1c40f",
                "opacity": 0.50,
                "stroke_width": 2,
                "show": {"in_header": price_header_mode},
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.solar_charge_w ?? null]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Grid Charge",
                "unit": " W",
                "type": "area",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#2ecc71",
                "opacity": 0.45,
                "stroke_width": 2,
                "show": {"in_header": price_header_mode},
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.grid_charge_w ?? null]);"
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
                "show": {"in_header": price_header_mode},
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
                "show": {"in_header": price_header_mode},
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.export_w]);"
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
                "show": {"in_header": price_header_mode},
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.grid_import_w ?? null]);"
                ),
            },
            {
                "entity": action_ent,
                "name": "Planned SoC (%)",
                "unit": "%",
                "type": "line",
                "curve": "straight",
                "yaxis_id": "soc",
                "color": "#e0e0e0",
                "stroke_width": 2.5,
                "show": {"in_header": price_header_mode},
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
    price_line_header: Any = "before_now" if is_today else False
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
            "show": {"in_header": price_line_header},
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
            "show": {"in_header": price_line_header},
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
                "padding": {"left": 31, "right": 78},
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
