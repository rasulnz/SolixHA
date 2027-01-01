"""Euro Savings tab card builders for the built-in SolixFlow Lovelace dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DOMAIN, SERVICE_NAVIGATE_SAVINGS

if TYPE_CHECKING:
    from .dashboard import DashboardContext


def build_euro_savings_card(
    ctx: DashboardContext, *, columns: str | int = "full"
) -> dict[str, Any] | None:
    """Build the Euro Savings browser card stack, or None if unconfigured."""
    savings_browser_ent = ctx.entity_map.get("savings_browser")
    savings_period_ent = ctx.entity_map.get("savings_browse_period")
    if not (savings_browser_ent and savings_period_ent):
        return None

    period_select_card: dict[str, Any] = {
        "type": "entities",
        "title": "Euro Savings",
        "entities": [
            {
                "entity": savings_period_ent,
                "name": "Browse By",
            }
        ],
    }
    nav_buttons: list[dict[str, Any]] = [
        {
            "type": "button",
            "name": label,
            "icon": icon,
            "icon_height": "14px",
            "show_state": False,
            "tap_action": {
                "action": "call-service",
                "service": f"{DOMAIN}.{SERVICE_NAVIGATE_SAVINGS}",
                "service_data": {"direction": direction},
            },
        }
        for direction, label, icon in (
            ("previous", "Previous", "mdi:chevron-left"),
            ("current", "Current", "mdi:calendar-today"),
            ("next", "Next", "mdi:chevron-right"),
        )
    ]
    nav_row = {
        "type": "horizontal-stack",
        "cards": [
            period_select_card,
            {"type": "horizontal-stack", "cards": nav_buttons},
        ],
    }
    savings_stack: list[dict[str, Any]] = [
        nav_row,
        {
            "type": "markdown",
            "content": (
                f"{{{{ state_attr('{savings_browser_ent}', 'summary_md') "
                "or 'Loading savings history...' }}"
            ),
        },
    ]
    return {
        "type": "vertical-stack",
        "grid_options": {"columns": columns},
        "cards": savings_stack,
    }


def build_euro_savings_sections(ctx: DashboardContext) -> list[dict[str, Any]]:
    """Build the dedicated Euro Savings tab."""
    savings_card = build_euro_savings_card(ctx, columns="full")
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
