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
from .dashboard_plan import (
    DEFAULT_ACTION_ENTITY,
    DEFAULT_CHART_DAY_ENTITY,
    DEFAULT_SHADOW_MODE_ENTITY,
)
from .dashboard_plan import (
    build_battery_plan_sections as _build_battery_plan_sections,
)
from .dashboard_plan import (
    build_mode_banners as _build_mode_banners,
)
from .dashboard_savings import (
    build_euro_savings_sections as _build_euro_savings_sections,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DASHBOARD_URL_PATH = "solix-optimizer"
DASHBOARD_TITLE = "SolixFlow"
DASHBOARD_ICON = "mdi:battery-sync"

__all__ = [
    "DASHBOARD_ICON",
    "DASHBOARD_TABS",
    "DASHBOARD_TITLE",
    "DASHBOARD_URL_PATH",
    "DEFAULT_ACTION_ENTITY",
    "DEFAULT_CHART_DAY_ENTITY",
    "DEFAULT_SHADOW_MODE_ENTITY",
    "DashboardContext",
    "DashboardTab",
    "TabContentBuilder",
    "_build_mode_banners",
    "async_register_dashboard",
    "async_unregister_dashboard",
    "build_dashboard_config",
    "resolve_entry_entity_ids",
]


@dataclass(frozen=True, slots=True)
class DashboardContext:
    """Resolved dashboard parameters shared across all SolixFlow tab builders."""

    entity_map: dict[str, str]
    hard_max_power_w: float = 3500.0
    use_apexcharts: bool = True
    has_tomorrow_prices: bool = True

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
    has_tomorrow_prices: bool = True,
    tabs: Sequence[DashboardTab] | None = None,
) -> dict[str, Any]:
    """Build a complete multi-tab Lovelace dashboard config dict for SolixFlow."""
    ctx = DashboardContext(
        entity_map=entity_map,
        hard_max_power_w=hard_max_power_w,
        use_apexcharts=use_apexcharts,
        has_tomorrow_prices=has_tomorrow_prices,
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
            has_tmr = coord.has_tomorrow_prices() if coord is not None else True
            return build_dashboard_config(
                ent_map,
                hard_max_power_w=hard_max,
                use_apexcharts=has_apex,
                has_tomorrow_prices=has_tmr,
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
