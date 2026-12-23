"""Unit tests for the auto-registered built-in SolixHA Lovelace dashboard."""

from __future__ import annotations

from custom_components.solix_optimizer.dashboard import build_dashboard_config


def test_dashboard_config_with_apexcharts_and_dual_group_scaling() -> None:
    """Generates full-width 2-panel ApexCharts dashboard with dynamic entity IDs & 7 kW axis."""
    ent_map = {
        "action": "sensor.attic_solixha_battery_optimizer_optimizer_action",
        "shadow_mode": "switch.attic_solixha_battery_optimizer_shadow_mode_dry_run",
        "vacation_mode": "switch.attic_solixha_battery_optimizer_vacation_mode_profit_arbitrage",
        "savings_today": "sensor.attic_solixha_battery_optimizer_savings_today",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=7000.0, use_apexcharts=True)

    view = cfg["views"][0]
    assert view["panel"] is True
    stack_cards = view["cards"][0]["cards"]
    assert stack_cards[0]["type"] == "custom:apexcharts-card"
    assert stack_cards[0]["yaxis"][0]["max"] == 7000
    assert stack_cards[0]["yaxis"][0]["min"] == -7000
    assert stack_cards[0]["series"][0]["entity"] == ent_map["action"]
    assert stack_cards[1]["type"] == "custom:apexcharts-card"
    assert stack_cards[2]["type"] == "horizontal-stack"


def test_dashboard_config_fallback_without_apexcharts() -> None:
    """Falls back cleanly to built-in Markdown card when apexcharts-card is not installed."""
    ent_map = {"action": "sensor.solix_action"}
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=False)
    stack_cards = cfg["views"][0]["cards"][0]["cards"]
    assert stack_cards[0]["type"] == "markdown"
    assert "sensor.solix_action" in stack_cards[0]["content"]
