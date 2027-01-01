"""Battery Plan tab card builders for the built-in SolixFlow Lovelace dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DOMAIN, SERVICE_NAVIGATE_CHART, SERVICE_REOPTIMIZE
from .dashboard_charts import build_apex_chart_pair, build_battery_mode_timeline

if TYPE_CHECKING:
    from .dashboard import DashboardContext

DEFAULT_ACTION_ENTITY = "sensor.solixflow_optimizer_action"
DEFAULT_CHART_DAY_ENTITY = "select.solixflow_chart_day"
DEFAULT_SHADOW_MODE_ENTITY = "switch.solixflow_shadow_mode_dry_run"

_DAY_SPECS: tuple[tuple[str, int], ...] = (
    ("Tomorrow", 1),
    ("Today", 0),
    ("Yesterday", -1),
    ("2 days ago", -2),
    ("3 days ago", -3),
    ("4 days ago", -4),
    ("5 days ago", -5),
    ("6 days ago", -6),
    ("7 days ago", -7),
)


def build_mode_banners(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build reusable Shadow Mode and Live Mode conditional status banners."""
    shadow_ent = ctx.entity("shadow_mode", DEFAULT_SHADOW_MODE_ENTITY)
    return [
        {
            "type": "conditional",
            "conditions": [{"condition": "state", "entity": shadow_ent, "state": "on"}],
            "card": {
                "type": "markdown",
                "content": (
                    "### 🛡️ Running in Shadow Mode (Dry-Run)\n"
                    "SolixFlow is observing your meters, learning your 7-day household habits, and "
                    "calculating optimal battery plans — **no control commands are being sent to "
                    "your battery system**. Once you've verified the schedules and pricing, "
                    "turn off **Shadow Mode** in the device controls to enable live control."
                ),
            },
        },
        {
            "type": "conditional",
            "conditions": [{"condition": "state", "entity": shadow_ent, "state": "off"}],
            "card": {
                "type": "markdown",
                "content": (
                    "### ⚡ Running in Live Mode (Automated Control Active)\n"
                    "SolixFlow is actively managing your home battery across **Charge**, "
                    "**Self-Consumption**, **Grid Export**, and **Idle** according to the optimal "
                    "LP schedule — protected by your connection-group power guardrails, mode-switch "
                    "cooldowns, and automatic manual-override detection."
                ),
            },
        },
    ]


def build_status_card(ctx: DashboardContext) -> dict[str, Any]:
    """Build the Current Status markdown card (shown only on Today when Chart Day browser is active)."""
    action_ent = ctx.entity("action", DEFAULT_ACTION_ENTITY)
    card: dict[str, Any] = {
        "type": "markdown",
        "title": "Current Status",
        "content": f"{{{{ state_attr('{action_ent}', 'status_note') or 'Calculating current status...' }}}}",
    }
    if not ctx.use_apexcharts:
        return card
    chart_day_ent = ctx.entity("chart_day", DEFAULT_CHART_DAY_ENTITY)
    return {
        "type": "conditional",
        "conditions": [{"condition": "state", "entity": chart_day_ent, "state": "Today"}],
        "card": card,
    }


def build_chart_day_nav_card(ctx: DashboardContext) -> dict[str, Any]:
    """Build the single-row Chart Day dropdown + compact Previous / Today / Next action buttons."""
    chart_day_ent = ctx.entity("chart_day", DEFAULT_CHART_DAY_ENTITY)
    day_select_card: dict[str, Any] = {
        "type": "entities",
        "entities": [{"entity": chart_day_ent, "name": "Chart Day"}],
    }
    chart_nav: list[dict[str, Any]] = [
        {
            "type": "button",
            "name": label,
            "icon": icon,
            "icon_height": "14px",
            "show_state": False,
            "tap_action": {
                "action": "call-service",
                "service": f"{DOMAIN}.{SERVICE_NAVIGATE_CHART}",
                "service_data": {"direction": direction},
            },
        }
        for direction, label, icon in (
            ("previous", "Previous", "mdi:chevron-left"),
            ("today", "Today", "mdi:calendar-today"),
            ("next", "Next", "mdi:chevron-right"),
        )
    ]
    return {
        "type": "horizontal-stack",
        "cards": [
            day_select_card,
            {"type": "horizontal-stack", "cards": chart_nav},
        ],
    }


def build_retroactive_flag_bar(ctx: DashboardContext) -> dict[str, Any] | None:
    """Build the compact single-row past-day habit exclusion toggle bar."""
    flag_buttons: list[dict[str, Any]] = []
    for key, btn_label, icon in (
        ("chart_day_away", "Exclude: Away", "mdi:home-export-outline"),
        ("chart_day_no_cooking", "Exclude: No Cooking", "mdi:food-takeout-box"),
        ("chart_day_home_all_day", "Exclude: Home All Day", "mdi:home-lightning-bolt-outline"),
    ):
        ent_id = ctx.entity_map.get(key)
        if ent_id:
            flag_buttons.append(
                {
                    "type": "button",
                    "entity": ent_id,
                    "name": btn_label,
                    "icon": icon,
                    "icon_height": "14px",
                    "show_state": True,
                    "tap_action": {"action": "toggle"},
                }
            )
    if not flag_buttons:
        return None
    return {"type": "horizontal-stack", "cards": flag_buttons}


def build_daily_totals_card(action_ent: str, chart_day_ent: str) -> dict[str, Any]:
    """Build compact Daily Totals (so far) & Projected Daily Totals summary card."""
    fmt_row = (
        "🟡 Solar Charge **{{ '%.2f'|format(r.get('solar_charge_kwh', 0)) }} kWh** · "
        "🟢 Grid Charge **{{ '%.2f'|format(r.get('grid_charge_kwh', 0)) }} kWh** · "
        "🔵 Self-Consumption **{{ '%.2f'|format(r.get('self_consumption_kwh', 0)) }} kWh** · "
        "🟠 Grid Export **{{ '%.2f'|format(r.get('export_kwh', 0)) }} kWh** · "
        "🔴 Grid Consumption **{{ '%.2f'|format(r.get('grid_import_kwh', 0)) }} kWh**"
    )
    return {
        "type": "markdown",
        "content": (
            f"{{% set d = state_attr('{action_ent}', 'daily_totals') or {{}} %}}"
            f"{{% set day = states('{chart_day_ent}') %}}"
            "{% if day == 'Today' %}"
            "{% set r = d.get('actual_so_far') or {} %}"
            f"**Daily Totals:** {fmt_row}\n\n"
            "{% set r = d %}"
            f"**Projected Daily Totals:** {fmt_row}"
            "{% elif day == 'Tomorrow' %}"
            "{% set r = d %}"
            f"**Projected Daily Totals:** {fmt_row}"
            "{% else %}"
            "{% set r = d %}"
            f"**Daily Totals:** {fmt_row}"
            "{% endif %}"
        ),
    }


def build_plan_chart_cards(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build either the interactive ApexCharts day browser or Markdown fallback table."""
    action_ent = ctx.entity("action", DEFAULT_ACTION_ENTITY)
    chart_day_ent = ctx.entity("chart_day", DEFAULT_CHART_DAY_ENTITY)
    axis_limit = ctx.axis_limit

    if not ctx.use_apexcharts:
        return [
            {
                "type": "markdown",
                "title": "Today & Tomorrow 4-State Plan (Install ApexCharts via HACS for interactive graph)",
                "content": (
                    "| Time | Action | Power | SoC | Buy € | Sell € |\n"
                    "| :--- | :--- | ---: | ---: | ---: | ---: |\n"
                    f"{{% for s in (state_attr('{action_ent}', 'schedule') or [])[:24] %}}\n"
                    "| {{ s.start[11:16] }} | "
                    "{% if s.action == 'charge' %}🟢 Charge"
                    "{% elif s.action == 'discharge_export' %}🟠 Export"
                    "{% elif s.action == 'self_consumption' %}🔵 Self-Cons"
                    "{% else %}⚪ Idle{% endif %} | "
                    "{{ s.target_w }} W | {{ s.soc_pct }}% | "
                    "{{ '%.4f'|format(s.buy_price) }} | {{ '%.4f'|format(s.sell_price) }} |\n"
                    "{% endfor %}"
                ),
            }
        ]

    totals_card = build_daily_totals_card(action_ent, chart_day_ent)
    if not ctx.has_tomorrow_prices:
        totals_card = {
            "type": "conditional",
            "conditions": [
                {"condition": "state", "entity": chart_day_ent, "state_not": "Tomorrow"}
            ],
            "card": totals_card,
        }

    cards: list[dict[str, Any]] = [
        build_chart_day_nav_card(ctx),
        totals_card,
    ]
    flag_bar = build_retroactive_flag_bar(ctx)
    for label, offset in _DAY_SPECS:
        day_cards: list[dict[str, Any]] = []
        if offset < 0 and flag_bar is not None:
            day_cards.append(flag_bar)
        pair = build_apex_chart_pair(
            action_ent,
            axis_limit,
            label,
            offset,
            has_tomorrow_prices=ctx.has_tomorrow_prices,
        )
        if pair:
            day_cards.extend(
                [
                    pair[0],
                    build_battery_mode_timeline(
                        action_ent, offset, has_tomorrow_prices=ctx.has_tomorrow_prices
                    ),
                    pair[1],
                ]
            )
        if offset == 1 and not ctx.has_tomorrow_prices:
            day_cards.append(
                {
                    "type": "markdown",
                    "content": (
                        "Tomorrow's prices not available yet (usually published after day-ahead auction). "
                        "Battery plan unavailable until tomorrow's prices are published."
                    ),
                }
            )
        cards.append(
            {
                "type": "conditional",
                "conditions": [
                    {"condition": "state", "entity": chart_day_ent, "state": label}
                ],
                "card": {
                    "type": "vertical-stack",
                    "cards": day_cards,
                },
            }
        )
    return cards


def build_quick_toggles_card(ctx: DashboardContext) -> dict[str, Any] | None:
    """Build a compact single-row Quick Toggles bar, or None if no toggles exist."""
    row_buttons: list[dict[str, Any]] = []
    toggle_specs = (
        ("no_cooking_tonight", "No Cooking", "mdi:food-takeout-box"),
        ("away_today", "Away Today", "mdi:home-export-outline"),
        ("home_all_day", "Home All Day", "mdi:home-lightning-bolt-outline"),
        ("vacation_mode", "Vacation Mode", "mdi:airplane"),
    )
    for key, label, icon in toggle_specs:
        if key in ctx.entity_map:
            row_buttons.append(
                {
                    "type": "button",
                    "entity": ctx.entity_map[key],
                    "name": label,
                    "icon": icon,
                    "icon_height": "16px",
                    "show_state": True,
                    "tap_action": {"action": "toggle"},
                }
            )

    if not row_buttons:
        return None

    row_buttons.append(
        {
            "type": "button",
            "name": "Re-Optimize",
            "icon": "mdi:refresh-auto",
            "icon_height": "16px",
            "show_state": False,
            "tap_action": {
                "action": "call-service",
                "service": f"{DOMAIN}.{SERVICE_REOPTIMIZE}",
            },
        }
    )

    return {
        "type": "vertical-stack",
        "grid_options": {"columns": "full"},
        "cards": [
            {
                "type": "markdown",
                "title": "Quick Toggles (Today)",
                "content": "Select one active override for today (mutually exclusive) or re-optimize immediately.",
            },
            {
                "type": "horizontal-stack",
                "cards": row_buttons,
            },
        ],
    }


def build_battery_plan_sections(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build the Lovelace sections for the primary Battery Plan tab."""
    primary_cards: list[dict[str, Any]] = [
        *build_mode_banners(ctx),
        build_status_card(ctx),
        *build_plan_chart_cards(ctx),
    ]
    section_cards: list[dict[str, Any]] = [
        {
            "type": "vertical-stack",
            "grid_options": {"columns": "full"},
            "cards": primary_cards,
        }
    ]

    quick_toggles = build_quick_toggles_card(ctx)
    if quick_toggles is not None:
        section_cards.append(quick_toggles)

    return [
        {
            "type": "grid",
            "column_span": 3,
            "cards": section_cards,
        }
    ]
