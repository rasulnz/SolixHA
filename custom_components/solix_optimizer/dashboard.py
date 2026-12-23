"""Auto-registered built-in Home Assistant Lovelace sidebar dashboard for SolixHA.

Registers a dedicated 'SolixHA' panel in the HA sidebar automatically on setup:
- Dynamically resolves exact entity IDs from HA's Entity Registry (works regardless
  of whether the user assigned the device to an Area like 'Attic' or 'Garage').
- Automatically uses the full-width 2-panel ApexCharts 4-state graph when
  apexcharts-card is registered in Lovelace resources, or falls back gracefully to
  HA's built-in Markdown 4-state schedule table so it never shows a missing-card error.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DASHBOARD_URL_PATH = "solix-optimizer"
DASHBOARD_TITLE = "SolixHA"
DASHBOARD_ICON = "mdi:battery-sync"


def resolve_entry_entity_ids(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """Map logical SolixHA keys (e.g. 'action', 'shadow_mode') to live HA entity_ids."""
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


def build_dashboard_config(
    entity_map: dict[str, str],
    hard_max_power_w: float = 3500.0,
    use_apexcharts: bool = True,
) -> dict[str, Any]:
    """Build a complete Lovelace dashboard config dict for SolixHA."""
    action_ent = entity_map.get("action", "sensor.solixha_battery_optimizer_optimizer_action")
    axis_limit = int(max(3500, round(hard_max_power_w / 500.0) * 500))

    cards: list[dict[str, Any]] = []

    if use_apexcharts:
        cards.append(
            {
                "type": "custom:apexcharts-card",
                "header": {
                    "show": True,
                    "title": "SolixHA — Today & Tomorrow Battery Plan (4 States + SoC)",
                    "show_states": True,
                },
                "graph_span": "48h",
                "span": {"start": "day"},
                "now": {"show": True, "label": "Now"},
                "apex_config": {
                    "chart": {"height": 300, "stacked": False},
                    "legend": {"position": "top"},
                    "grid": {"borderColor": "rgba(255,255,255,0.08)"},
                    "tooltip": {"shared": True, "x": {"format": "ddd HH:mm"}},
                },
                "yaxis": [
                    {
                        "id": "power",
                        "min": -axis_limit,
                        "max": axis_limit,
                        "decimals": 0,
                        "apex_config": {"tickAmount": 7, "title": {"text": "Power (W)"}},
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
                        "name": "Charge (Grid/PV)",
                        "type": "area",
                        "curve": "stepline",
                        "yaxis_id": "power",
                        "color": "#2ecc71",
                        "opacity": 0.45,
                        "stroke_width": 2,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.charge_w]);"
                        ),
                    },
                    {
                        "entity": action_ent,
                        "name": "Self-Consumption (Home)",
                        "type": "area",
                        "curve": "stepline",
                        "yaxis_id": "power",
                        "color": "#3498db",
                        "opacity": 0.45,
                        "stroke_width": 2,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.self_consumption_w]);"
                        ),
                    },
                    {
                        "entity": action_ent,
                        "name": "Grid Export (Sell)",
                        "type": "area",
                        "curve": "stepline",
                        "yaxis_id": "power",
                        "color": "#f39c12",
                        "opacity": 0.50,
                        "stroke_width": 2,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.export_w]);"
                        ),
                    },
                    {
                        "entity": action_ent,
                        "name": "Planned SoC (%)",
                        "type": "line",
                        "curve": "smooth",
                        "yaxis_id": "soc",
                        "color": "#e0e0e0",
                        "stroke_width": 2.5,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.soc_pct]);"
                        ),
                    },
                ],
            }
        )
        cards.append(
            {
                "type": "custom:apexcharts-card",
                "header": {
                    "show": True,
                    "title": "Dynamic Electricity Prices (Buy vs. Sell)",
                    "show_states": True,
                },
                "graph_span": "48h",
                "span": {"start": "day"},
                "now": {"show": True, "label": "Now"},
                "apex_config": {
                    "chart": {"height": 180},
                    "legend": {"position": "top"},
                    "grid": {"borderColor": "rgba(255,255,255,0.08)"},
                    "tooltip": {"shared": True, "x": {"format": "ddd HH:mm"}},
                },
                "yaxis": [
                    {
                        "id": "price",
                        "decimals": 4,
                        "apex_config": {"title": {"text": "€/kWh"}},
                    }
                ],
                "series": [
                    {
                        "entity": action_ent,
                        "name": "Buy Price (€/kWh)",
                        "type": "area",
                        "curve": "stepline",
                        "yaxis_id": "price",
                        "color": "#e74c3c",
                        "opacity": 0.25,
                        "stroke_width": 2,
                        "float_precision": 5,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.buy_price]);"
                        ),
                    },
                    {
                        "entity": action_ent,
                        "name": "Sell / Feed-In (€/kWh)",
                        "type": "line",
                        "curve": "stepline",
                        "yaxis_id": "price",
                        "color": "#1abc9c",
                        "stroke_width": 2,
                        "float_precision": 5,
                        "data_generator": (
                            "return (entity.attributes.schedule || [])"
                            ".map(s => [new Date(s.start).getTime(), s.sell_price]);"
                        ),
                    },
                ],
            }
        )
    else:
        cards.append(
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
                    "{{ '%.2f'|format(s.buy_price) }} | {{ '%.2f'|format(s.sell_price) }} |\n"
                    "{% endfor %}"
                ),
            }
        )

    control_keys = (
        "action",
        "target_power",
        "reconstructed_load",
        "habit_load_forecast",
        "last_command",
        "shadow_mode",
        "allow_grid_export",
        "no_cooking_tonight",
        "away_today",
        "vacation_mode",
        "max_charge_power",
        "max_discharge_power",
        "min_soc",
        "degradation_cost",
        "reoptimize",
        "export_backup",
    )
    savings_keys = (
        "expected_savings_today",
        "savings_today",
        "savings_week",
        "savings_month",
        "savings_year",
        "savings_total",
    )

    bottom_row: list[dict[str, Any]] = []
    control_ents = [entity_map[k] for k in control_keys if k in entity_map]
    if control_ents:
        bottom_row.append(
            {
                "type": "entities",
                "title": "Controls & Event Toggles",
                "entities": control_ents,
            }
        )
    savings_ents = [entity_map[k] for k in savings_keys if k in entity_map]
    if savings_ents:
        bottom_row.append(
            {
                "type": "entities",
                "title": "Euro Savings Summary",
                "entities": savings_ents,
            }
        )

    if bottom_row:
        cards.append({"type": "horizontal-stack", "cards": bottom_row})

    return {
        "title": DASHBOARD_TITLE,
        "views": [
            {
                "title": "Battery Plan",
                "path": "plan",
                "icon": DASHBOARD_ICON,
                "panel": True,
                "cards": [
                    {
                        "type": "vertical-stack",
                        "cards": cards,
                    }
                ],
            }
        ],
    }


async def async_register_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register the built-in SolixHA sidebar dashboard in Home Assistant Lovelace."""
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
        """Dynamic LovelaceConfig provider resolving live SolixHA entity IDs."""

        def __init__(self, ha: HomeAssistant, url_path: str, cfg: dict[str, Any]) -> None:
            super().__init__(ha, url_path, cfg)

        @property
        def mode(self) -> str:
            return "yaml"

        async def async_get_info(self) -> dict[str, Any]:
            return {
                "mode": "yaml",
                "resources": 0,
                "views": 1,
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
    _LOGGER.info("Registered built-in SolixHA sidebar dashboard at /%s", DASHBOARD_URL_PATH)


async def async_unregister_dashboard(hass: HomeAssistant) -> None:
    """Remove the built-in SolixHA sidebar dashboard on integration unload."""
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
