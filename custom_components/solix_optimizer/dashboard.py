"""Auto-registered built-in Home Assistant Lovelace sidebar dashboard for SolixFlow.

Registers a dedicated 'SolixFlow' panel in the HA sidebar automatically on setup:
- Uses native Lovelace views organized via a declarative ``DASHBOARD_TABS`` registry so
  additional tabs can be added by registering new ``DashboardTab`` entries.
- Dynamically resolves exact entity IDs from HA's Entity Registry (works regardless
  of whether the user assigned the device to an Area like 'Attic' or 'Garage').
- Automatically uses the full-width 2-panel ApexCharts 4-state graph when
  apexcharts-card is registered in Lovelace resources, or falls back gracefully to
  HA's built-in Markdown 4-state schedule table so it never shows a missing-card error.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DASHBOARD_URL_PATH = "solix-optimizer"
DASHBOARD_TITLE = "SolixFlow"
DASHBOARD_ICON = "mdi:battery-sync"

DEFAULT_ACTION_ENTITY = "sensor.solixflow_optimizer_action"
DEFAULT_AVG_BUY_ENTITY = "sensor.solixflow_average_buy_price"
DEFAULT_AVG_SELL_ENTITY = "sensor.solixflow_average_sell_price"
DEFAULT_SHOW_TOMORROW_ENTITY = "switch.solixflow_show_tomorrow_s_plan"
DEFAULT_SHADOW_MODE_ENTITY = "switch.solixflow_shadow_mode_dry_run"


@dataclass(frozen=True, slots=True)
class DashboardContext:
    """Resolved dashboard parameters shared across all SolixFlow tab builders."""

    entity_map: dict[str, str]
    hard_max_power_w: float = 3500.0
    use_apexcharts: bool = True

    @property
    def axis_limit(self) -> int:
        """Compute chart Y-axis power limit with +1,000 W headroom."""
        # Add +1,000 W headroom so Grid Consumption (battery charge + home load) never clips
        return int(max(4500, round((self.hard_max_power_w + 1000.0) / 500.0) * 500))

    def entity(self, key: str, default: str) -> str:
        """Resolve a logical SolixFlow key to its live entity_id or a fallback."""
        return self.entity_map.get(key, default)


TabContentBuilder = Callable[[DashboardContext], list[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class DashboardTab:
    """Declarative specification for a native Lovelace dashboard tab (view)."""

    path: str
    title: str
    icon: str
    builder: TabContentBuilder
    view_type: str = "sections"
    max_columns: int = 3

    def build_view(self, ctx: DashboardContext) -> dict[str, Any]:
        """Render this tab specification into a Lovelace view config dict."""
        view: dict[str, Any] = {
            "title": self.title,
            "path": self.path,
            "icon": self.icon,
            "type": self.view_type,
        }
        if self.view_type == "sections":
            view["max_columns"] = self.max_columns
            view["sections"] = self.builder(ctx)
        else:
            view["cards"] = self.builder(ctx)
        return view


def resolve_entry_entity_ids(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """Map logical SolixFlow keys (e.g. 'action', 'shadow_mode') to live HA entity_ids."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    prefix = f"{entry_id}_"
    mapping: dict[str, str] = {}
    for ent in er.async_entries_for_config_entry(registry, entry_id):
        if ent.unique_id and ent.unique_id.startswith(prefix):
            logical_key = ent.unique_id[len(prefix) :]
            mapping[logical_key] = ent.entity_id
    return mapping


def _has_apexcharts_resource(hass: HomeAssistant) -> bool:
    """Check if apexcharts-card is registered in Home Assistant Lovelace resources."""
    lovelace_data = hass.data.get("lovelace")
    if lovelace_data is None:
        return False
    resources = getattr(lovelace_data, "resources", None)
    if resources is None and isinstance(lovelace_data, dict):
        resources = lovelace_data.get("resources")
    if resources is None:
        return False
    try:
        items = resources.async_items() if hasattr(resources, "async_items") else []
        return any("apexcharts-card" in str(item.get("url", "")).lower() for item in items)
    except Exception:  # noqa: BLE001
        return False


def _build_apex_chart_pair(
    action_ent: str,
    avg_buy_ent: str,
    avg_sell_ent: str,
    axis_limit: int,
    day_label: str,
    day_offset: int = 0,
) -> list[dict[str, Any]]:
    """Build a fixed 24h Battery Plan + Dynamic Prices ApexCharts pair for any day offset."""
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
            "title": f"SolixFlow — {title_prefix} Battery {plan_noun} (4 States + SoC)",
            "show_states": True,
        },
        "graph_span": "24h",
        "span": span_cfg,
        "now": now_cfg,
        "apex_config": {
            "chart": {"height": 300, "stacked": False},
            "legend": {"position": "top"},
            "grid": {"borderColor": "rgba(255,255,255,0.08)"},
            "tooltip": {"shared": True, "intersect": False, "x": {"format": "ddd HH:mm"}},
        },
        "yaxis": [
            {
                "id": "power",
                "min": -axis_limit,
                "max": axis_limit,
                "decimals": 0,
                "apex_config": {"tickAmount": 6, "title": {"text": "Power (W)"}},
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
                    ".map(s => [new Date(s.start).getTime(), s.solar_charge_w || 0]);"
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
                    ".map(s => [new Date(s.start).getTime(), s.grid_charge_w || 0]);"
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
                "opacity": 0.45,
                "stroke_width": 2,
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
                "type": "line",
                "curve": "stepline",
                "yaxis_id": "power",
                "color": "#ff6b6b",
                "stroke_width": 1.8,
                "show": {"in_header": price_header_mode},
                "data_generator": (
                    "return (entity.attributes.schedule || [])"
                    ".map(s => [new Date(s.start).getTime(), s.grid_import_w || 0]);"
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
            "show": {"in_header": price_header_mode},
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
            "show": {"in_header": price_header_mode},
            "data_generator": (
                "return (entity.attributes.schedule || [])"
                ".map(s => [new Date(s.start).getTime(), s.sell_price]);"
            ),
        },
    ]
    if not is_past:
        price_series.extend(
            [
                {
                    "entity": avg_buy_ent,
                    "name": "Average Buy (€/kWh)",
                    "yaxis_id": "price",
                    "color": "#e67e22",
                    "float_precision": 5,
                    "show": {"in_header": "raw", "in_chart": False, "legend_value": False},
                },
                {
                    "entity": avg_sell_ent,
                    "name": "Average Sell (€/kWh)",
                    "yaxis_id": "price",
                    "color": "#16a085",
                    "float_precision": 5,
                    "show": {"in_header": "raw", "in_chart": False, "legend_value": False},
                },
            ]
        )

    price_card: dict[str, Any] = {
        "type": "custom:apexcharts-card",
        "header": {
            "show": True,
            "title": f"{title_prefix} Dynamic Electricity Prices (Buy vs. Sell)",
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


def _build_mode_banners(ctx: DashboardContext) -> list[dict[str, Any]]:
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


def _build_status_card(ctx: DashboardContext) -> dict[str, Any]:
    """Build the Current Status markdown card."""
    action_ent = ctx.entity("action", DEFAULT_ACTION_ENTITY)
    return {
        "type": "markdown",
        "title": "Current Status",
        "content": f"{{{{ state_attr('{action_ent}', 'status_note') or 'Calculating current status...' }}}}",
    }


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


def _build_chart_day_nav_card(ctx: DashboardContext) -> dict[str, Any] | None:
    """Build the single-row Chart Day dropdown + compact Previous / Today / Next buttons."""
    chart_day_ent = ctx.entity_map.get("chart_day")
    if not chart_day_ent:
        return None
    chart_prev_ent = ctx.entity_map.get("chart_prev_day")
    chart_today_ent = ctx.entity_map.get("chart_today")
    chart_next_ent = ctx.entity_map.get("chart_next_day")

    day_select_card: dict[str, Any] = {
        "type": "entities",
        "entities": [{"entity": chart_day_ent, "name": "Chart Day"}],
    }
    chart_nav: list[dict[str, Any]] = []
    for ent_id, label, icon in (
        (chart_prev_ent, "Previous", "mdi:chevron-left"),
        (chart_today_ent, "Today", "mdi:calendar-today"),
        (chart_next_ent, "Next", "mdi:chevron-right"),
    ):
        if ent_id:
            chart_nav.append(
                {
                    "type": "button",
                    "entity": ent_id,
                    "name": label,
                    "icon": icon,
                    "icon_height": "14px",
                    "show_state": False,
                    "tap_action": {
                        "action": "call-service",
                        "service": "button.press",
                        "target": {"entity_id": ent_id},
                    },
                }
            )
    if chart_nav:
        return {
            "type": "horizontal-stack",
            "cards": [
                day_select_card,
                {"type": "horizontal-stack", "cards": chart_nav},
            ],
        }
    return day_select_card


def _build_retroactive_flag_bar(ctx: DashboardContext) -> dict[str, Any] | None:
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


def _build_plan_chart_cards(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build either the interactive ApexCharts day browser or Markdown fallback table."""
    action_ent = ctx.entity("action", DEFAULT_ACTION_ENTITY)
    avg_buy_ent = ctx.entity("average_buy_price", DEFAULT_AVG_BUY_ENTITY)
    avg_sell_ent = ctx.entity("average_sell_price", DEFAULT_AVG_SELL_ENTITY)
    show_tomorrow_ent = ctx.entity("show_tomorrow", DEFAULT_SHOW_TOMORROW_ENTITY)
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

    cards: list[dict[str, Any]] = []
    chart_day_ent = ctx.entity_map.get("chart_day")
    nav_card = _build_chart_day_nav_card(ctx)

    if chart_day_ent and nav_card is not None:
        cards.append(nav_card)
        for label, offset in _DAY_SPECS:
            cards.append(
                {
                    "type": "conditional",
                    "conditions": [
                        {"condition": "state", "entity": chart_day_ent, "state": label}
                    ],
                    "card": {
                        "type": "vertical-stack",
                        "cards": _build_apex_chart_pair(
                            action_ent, avg_buy_ent, avg_sell_ent, axis_limit, label, offset
                        ),
                    },
                }
            )
        return cards

    cards.append(
        {
            "type": "entities",
            "entities": [
                {
                    "entity": show_tomorrow_ent,
                    "name": "View Tomorrow (OFF = Today, ON = Tomorrow)",
                }
            ],
        }
    )
    cards.append(
        {
            "type": "conditional",
            "conditions": [
                {"condition": "state", "entity": show_tomorrow_ent, "state": "off"}
            ],
            "card": {
                "type": "vertical-stack",
                "cards": _build_apex_chart_pair(
                    action_ent, avg_buy_ent, avg_sell_ent, axis_limit, "Today", 0
                ),
            },
        }
    )
    cards.append(
        {
            "type": "conditional",
            "conditions": [
                {"condition": "state", "entity": show_tomorrow_ent, "state": "on"}
            ],
            "card": {
                "type": "vertical-stack",
                "cards": _build_apex_chart_pair(
                    action_ent, avg_buy_ent, avg_sell_ent, axis_limit, "Tomorrow", 1
                ),
            },
        }
    )
    return cards


def _build_quick_toggles_card(ctx: DashboardContext) -> dict[str, Any] | None:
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

    if "reoptimize" in ctx.entity_map:
        ent_id = ctx.entity_map["reoptimize"]
        row_buttons.append(
            {
                "type": "button",
                "entity": ent_id,
                "name": "Re-Optimize",
                "icon": "mdi:refresh-auto",
                "icon_height": "16px",
                "show_state": False,
                "tap_action": {
                    "action": "call-service",
                    "service": "button.press",
                    "target": {"entity_id": ent_id},
                },
            }
        )

    if not row_buttons:
        return None

    return {
        "type": "vertical-stack",
        "grid_options": {"columns": "full"},
        "cards": [
            {
                "type": "markdown",
                "title": "Quick Toggles",
                "content": "Select one active override (mutually exclusive) or re-optimize immediately.",
            },
            {
                "type": "horizontal-stack",
                "cards": row_buttons,
            },
        ],
    }


def _build_euro_savings_card(
    ctx: DashboardContext, *, columns: str | int = "full"
) -> dict[str, Any] | None:
    """Build the Euro Savings browser card stack, or None if unconfigured."""
    savings_browser_ent = ctx.entity_map.get("savings_browser")
    savings_period_ent = ctx.entity_map.get("savings_browse_period")
    if not (savings_browser_ent and savings_period_ent):
        return None

    savings_prev_ent = ctx.entity_map.get("savings_prev")
    savings_curr_ent = ctx.entity_map.get("savings_current")
    savings_next_ent = ctx.entity_map.get("savings_next")

    savings_stack: list[dict[str, Any]] = [
        {
            "type": "entities",
            "title": "Euro Savings",
            "entities": [
                {
                    "entity": savings_period_ent,
                    "name": "Browse By",
                }
            ],
        }
    ]
    nav_buttons: list[dict[str, Any]] = []
    for ent_id, label, icon in (
        (savings_prev_ent, "Previous", "mdi:chevron-left"),
        (savings_curr_ent, "Current", "mdi:calendar-today"),
        (savings_next_ent, "Next", "mdi:chevron-right"),
    ):
        if ent_id:
            nav_buttons.append(
                {
                    "type": "button",
                    "entity": ent_id,
                    "name": label,
                    "icon": icon,
                    "icon_height": "14px",
                    "show_state": False,
                    "tap_action": {
                        "action": "call-service",
                        "service": "button.press",
                        "target": {"entity_id": ent_id},
                    },
                }
            )
    if nav_buttons:
        savings_stack.append(
            {
                "type": "horizontal-stack",
                "cards": nav_buttons,
            }
        )
    savings_stack.append(
        {
            "type": "markdown",
            "content": (
                f"{{{{ state_attr('{savings_browser_ent}', 'summary_md') "
                "or 'Loading savings history...' }}"
            ),
        }
    )
    return {
        "type": "vertical-stack",
        "grid_options": {"columns": columns},
        "cards": savings_stack,
    }


def _build_battery_plan_sections(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build the Lovelace sections for the primary Battery Plan tab."""
    primary_cards: list[dict[str, Any]] = [
        *_build_mode_banners(ctx),
        _build_status_card(ctx),
        *_build_plan_chart_cards(ctx),
    ]
    section_cards: list[dict[str, Any]] = [
        {
            "type": "vertical-stack",
            "grid_options": {"columns": "full"},
            "cards": primary_cards,
        }
    ]

    quick_toggles = _build_quick_toggles_card(ctx)
    if quick_toggles is not None:
        section_cards.append(quick_toggles)

    return [
        {
            "type": "grid",
            "column_span": 3,
            "cards": section_cards,
        }
    ]


def _build_past_days_habits_sections(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build the Past Days & Habits tab: single Battery History chart + retroactive toggles."""
    action_ent = ctx.entity("action", DEFAULT_ACTION_ENTITY)
    avg_buy_ent = ctx.entity("average_buy_price", DEFAULT_AVG_BUY_ENTITY)
    avg_sell_ent = ctx.entity("average_sell_price", DEFAULT_AVG_SELL_ENTITY)
    axis_limit = ctx.axis_limit
    chart_day_ent = ctx.entity_map.get("chart_day")
    nav_card = _build_chart_day_nav_card(ctx)
    flag_bar = _build_retroactive_flag_bar(ctx)

    cards: list[dict[str, Any]] = []
    if nav_card is not None:
        cards.append(nav_card)

    if chart_day_ent:
        for label, offset in _DAY_SPECS:
            day_cards: list[dict[str, Any]] = []
            if offset < 0:
                if flag_bar is not None:
                    day_cards.append(flag_bar)
            else:
                day_cards.append(
                    {
                        "type": "markdown",
                        "content": (
                            "Select a past day (**Yesterday** .. **7 days ago**) using **Previous** "
                            "or **Chart Day** above to retroactively exclude outlier days from your "
                            "7-day habit baseline."
                        ),
                    }
                )
            if ctx.use_apexcharts:
                # Battery History chart only (no price chart on the Past Days & Habits tab)
                battery_only_card = _build_apex_chart_pair(
                    action_ent, avg_buy_ent, avg_sell_ent, axis_limit, label, offset
                )[0]
                day_cards.append(battery_only_card)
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
    elif flag_bar is not None:
        cards.append(flag_bar)
    else:
        cards.append(
            {
                "type": "markdown",
                "title": "Past Days & Habits",
                "content": "Past-day chart navigation will appear once SolixFlow records history.",
            }
        )

    return [
        {
            "type": "grid",
            "column_span": 3,
            "cards": [
                {
                    "type": "vertical-stack",
                    "grid_options": {"columns": "full"},
                    "cards": cards,
                }
            ],
        }
    ]


def _build_euro_savings_sections(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build the dedicated Euro Savings tab."""
    savings_card = _build_euro_savings_card(ctx, columns="full")
    if savings_card is None:
        savings_card = {
            "type": "markdown",
            "title": "Euro Savings",
            "content": "Euro savings history will appear once SolixFlow completes its first interval.",
            "grid_options": {"columns": "full"},
        }
    return [
        {
            "type": "grid",
            "column_span": 3,
            "cards": [savings_card],
        }
    ]


# Ordered registry of native Lovelace dashboard tabs (views).
# To add a new tab, implement a sections/cards builder and append a DashboardTab entry here.
DASHBOARD_TABS: tuple[DashboardTab, ...] = (
    DashboardTab(
        path="plan",
        title="Battery Plan",
        icon=DASHBOARD_ICON,
        builder=_build_battery_plan_sections,
    ),
    DashboardTab(
        path="habits",
        title="Past Days & Habits",
        icon="mdi:calendar-edit",
        builder=_build_past_days_habits_sections,
    ),
    DashboardTab(
        path="savings",
        title="Euro Savings",
        icon="mdi:currency-eur",
        builder=_build_euro_savings_sections,
    ),
)


def build_dashboard_config(
    entity_map: dict[str, str],
    hard_max_power_w: float = 3500.0,
    use_apexcharts: bool = True,
    tabs: Sequence[DashboardTab] | None = None,
) -> dict[str, Any]:
    """Build a complete multi-tab Lovelace dashboard config dict for SolixFlow."""
    ctx = DashboardContext(
        entity_map=entity_map,
        hard_max_power_w=hard_max_power_w,
        use_apexcharts=use_apexcharts,
    )
    active_tabs = DASHBOARD_TABS if tabs is None else tabs
    return {
        "title": DASHBOARD_TITLE,
        "views": [tab.build_view(ctx) for tab in active_tabs],
    }


async def async_register_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register the built-in SolixFlow sidebar dashboard in Home Assistant Lovelace."""
    try:
        from homeassistant.components import frontend
        from homeassistant.components.lovelace.dashboard import LovelaceConfig
    except ImportError:
        _LOGGER.debug("Lovelace/frontend components unavailable; skipping auto-dashboard")
        return

    lovelace_data = hass.data.get("lovelace")
    if lovelace_data is None:
        _LOGGER.debug("Lovelace data not initialized; skipping auto-dashboard")
        return

    dashboards = getattr(lovelace_data, "dashboards", None)
    if dashboards is None and isinstance(lovelace_data, dict):
        dashboards = lovelace_data.get("dashboards")
    if not isinstance(dashboards, dict):
        return

    class _SolixLovelaceDashboard(LovelaceConfig):
        """Dynamic LovelaceConfig provider resolving live SolixFlow entity IDs."""

        def __init__(self, ha: HomeAssistant, url_path: str, cfg: dict[str, Any]) -> None:
            super().__init__(ha, url_path, cfg)

        @property
        def mode(self) -> str:
            return "yaml"

        async def async_get_info(self) -> dict[str, Any]:
            return {
                "mode": "yaml",
                "resources": 0,
                "views": len(DASHBOARD_TABS),
            }

        async def async_load(self, force: bool) -> dict[str, Any]:
            ent_map = resolve_entry_entity_ids(self.hass, entry.entry_id)
            coord = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            hard_max = coord.battery.hard_max_power_w if coord is not None else 3500.0
            has_apex = _has_apexcharts_resource(self.hass)
            return build_dashboard_config(
                ent_map,
                hard_max_power_w=hard_max,
                use_apexcharts=has_apex,
            )

        async def async_json(self, force: bool) -> Any:
            from homeassistant.helpers.json import json_dumps, json_fragment

            return json_fragment(json_dumps(await self.async_load(force)))

        async def async_save(self, config: dict[str, Any]) -> None:
            return None

        async def async_delete(self) -> None:
            return None

    dashboard_cfg = {
        "mode": "yaml",
        "title": DASHBOARD_TITLE,
        "icon": DASHBOARD_ICON,
        "show_in_sidebar": True,
        "require_admin": False,
    }

    dashboards[DASHBOARD_URL_PATH] = _SolixLovelaceDashboard(
        hass, DASHBOARD_URL_PATH, dashboard_cfg
    )

    frontend.async_register_built_in_panel(
        hass,
        component_name="lovelace",
        sidebar_title=DASHBOARD_TITLE,
        sidebar_icon=DASHBOARD_ICON,
        frontend_url_path=DASHBOARD_URL_PATH,
        config={"mode": "yaml"},
        require_admin=False,
        update=True,
    )
    _LOGGER.info("Registered built-in SolixFlow sidebar dashboard at /%s", DASHBOARD_URL_PATH)


async def async_unregister_dashboard(hass: HomeAssistant) -> None:
    """Remove the built-in SolixFlow sidebar dashboard on integration unload."""
    try:
        from homeassistant.components import frontend
    except ImportError:
        return

    lovelace_data = hass.data.get("lovelace")
    if lovelace_data is not None:
        dashboards = getattr(lovelace_data, "dashboards", None)
        if dashboards is None and isinstance(lovelace_data, dict):
            dashboards = lovelace_data.get("dashboards")
        if isinstance(dashboards, dict):
            dashboards.pop(DASHBOARD_URL_PATH, None)

    with contextlib.suppress(Exception):
        frontend.async_remove_panel(hass, DASHBOARD_URL_PATH)
