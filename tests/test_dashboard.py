"""Unit tests for the auto-registered built-in SolixHA Lovelace dashboard."""

from __future__ import annotations

from custom_components.solix_optimizer.dashboard import build_dashboard_config


def test_dashboard_config_with_apexcharts_and_dual_group_scaling() -> None:
    """Generates fixed 24h Today/Tomorrow toggle ApexCharts dashboard with dynamic entity IDs."""
    ent_map = {
        "action": "sensor.attic_solixha_battery_optimizer_optimizer_action",
        "show_tomorrow": "switch.attic_solixha_battery_optimizer_show_tomorrow_s_plan",
        "savings_today": "sensor.attic_solixha_battery_optimizer_savings_today",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=7000.0, use_apexcharts=True)

    view = cfg["views"][0]
    assert view["type"] == "sections"
    assert view["max_columns"] == 3
    stack_cards = view["sections"][0]["cards"][0]["cards"]
    # Toggle card at top
    assert stack_cards[0]["type"] == "entities"
    # Conditional card for Today (state == off)
    today_cond = stack_cards[1]
    assert today_cond["type"] == "conditional"
    assert today_cond["conditions"][0]["state"] == "off"
    today_charts = today_cond["card"]["cards"]
    assert today_charts[0]["graph_span"] == "24h"
    assert today_charts[0]["yaxis"][0]["max"] == 7000
    assert today_charts[0]["series"][0]["entity"] == ent_map["action"]
    assert today_charts[1]["graph_span"] == "24h"

    # Conditional card for Tomorrow (state == on, offset +1d)
    tmr_cond = stack_cards[2]
    assert tmr_cond["type"] == "conditional"
    assert tmr_cond["conditions"][0]["state"] == "on"
    tmr_charts = tmr_cond["card"]["cards"]
    assert tmr_charts[0]["graph_span"] == "24h"
    assert tmr_charts[0]["span"]["offset"] == "+1d"
    assert tmr_charts[1]["span"]["offset"] == "+1d"

    # Euro Savings card at bottom
    assert stack_cards[3]["type"] == "entities"
    assert stack_cards[3]["title"] == "Euro Savings Summary"


def test_dashboard_config_fallback_without_apexcharts() -> None:
    """Falls back cleanly to built-in Markdown card when apexcharts-card is not installed."""
    ent_map = {"action": "sensor.solix_action"}
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=False)
    stack_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    assert stack_cards[0]["type"] == "markdown"
    assert "sensor.solix_action" in stack_cards[0]["content"]
