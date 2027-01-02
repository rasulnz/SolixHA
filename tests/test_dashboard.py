"""Unit tests for the auto-registered built-in SolixFlow Lovelace dashboard."""

from __future__ import annotations

from custom_components.solix_optimizer.dashboard import (
    DASHBOARD_ICON,
    DASHBOARD_TABS,
    DASHBOARD_TITLE,
    DashboardContext,
    DashboardTab,
    _build_mode_banners,
    build_dashboard_config,
)


def test_dashboard_config_with_apexcharts_and_dual_group_scaling() -> None:
    """Generates fixed 24h Chart Day ApexCharts dashboard with action-based nav buttons."""
    ent_map = {
        "action": "sensor.attic_SolixFlow_battery_optimizer_optimizer_action",
        "chart_day": "select.attic_solixflow_chart_day",
        "no_cooking_tonight": "switch.attic_SolixFlow_battery_optimizer_no_cooking_tonight_takeout",
        "away_today": "switch.attic_SolixFlow_battery_optimizer_away_low_usage_today",
        "home_all_day": "switch.attic_SolixFlow_battery_optimizer_home_all_day_high_load",
        "vacation_mode": "switch.attic_SolixFlow_battery_optimizer_vacation_mode_profit_arbitrage",
        "savings_browser": "sensor.solixflow_savings_browser",
        "savings_browse_period": "select.solixflow_savings_browse_period",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=7000.0, use_apexcharts=True)

    view = cfg["views"][0]
    assert view["type"] == "sections"
    assert view["max_columns"] == 3
    stack_cards = view["sections"][0]["cards"][0]["cards"]
    # Shadow Mode banner, Live Mode banner, and Current Status card at the top
    assert stack_cards[0]["type"] == "conditional"
    assert stack_cards[0]["conditions"][0]["state"] == "on"
    assert "Shadow Mode" in stack_cards[0]["card"]["content"]
    assert stack_cards[1]["type"] == "conditional"
    assert stack_cards[1]["conditions"][0]["state"] == "off"
    assert "Live Mode" in stack_cards[1]["card"]["content"]
    assert stack_cards[2]["type"] == "markdown"
    assert stack_cards[2]["title"] == "Current Status"
    # Chart Day navigation row (dropdown + service-backed Prev/Today/Next buttons)
    nav_row = stack_cards[3]
    assert nav_row["type"] == "horizontal-stack"
    assert nav_row["cards"][0]["entities"][0]["entity"] == ent_map["chart_day"]
    chart_nav_btns = nav_row["cards"][1]["cards"]
    assert [b["tap_action"]["service"] for b in chart_nav_btns] == [
        "solix_optimizer.navigate_chart",
        "solix_optimizer.navigate_chart",
        "solix_optimizer.navigate_chart",
    ]
    assert [b["tap_action"]["service_data"]["direction"] for b in chart_nav_btns] == [
        "previous",
        "today",
        "next",
    ]
    # Daily Totals (kWh) strip right below nav bar (index 4)
    totals_card = stack_cards[4]
    assert totals_card["type"] == "markdown"
    assert "daily_totals" in totals_card["content"]
    assert "solar_charge_kwh" in totals_card["content"]
    assert "grid_charge_kwh" in totals_card["content"]
    assert "self_consumption_kwh" in totals_card["content"]
    assert "export_kwh" in totals_card["content"]
    assert "grid_import_kwh" in totals_card["content"]

    # Conditional card for Tomorrow (index 5) and Today (index 6)
    tmr_cond = stack_cards[5]
    assert tmr_cond["type"] == "conditional"
    assert tmr_cond["conditions"][0]["state"] == "Tomorrow"
    tmr_charts = tmr_cond["card"]["cards"]  # [battery_card, timeline, price_card]
    assert tmr_charts[0]["graph_span"] == "24h"
    assert tmr_charts[0]["span"]["offset"] == "+1d"
    assert tmr_charts[2]["span"]["offset"] == "+1d"

    today_cond = stack_cards[6]
    assert today_cond["type"] == "conditional"
    assert today_cond["conditions"][0]["state"] == "Today"
    today_charts = today_cond["card"]["cards"]
    assert today_charts[0]["graph_span"] == "24h"
    assert today_charts[0]["yaxis"][0]["max"] == 8000
    assert today_charts[0]["series"][0]["entity"] == ent_map["action"]
    assert [s["unit"] for s in today_charts[0]["series"]] == [
        " W",
        " W",
        " W",
        " W",
        " W",
        "%",
    ]
    assert today_charts[2]["graph_span"] == "24h"
    assert [s["unit"] for s in today_charts[2]["series"]] == [
        " €/kWh",
        " €/kWh",
        " €/kWh",
        " €/kWh",
    ]
    # Average Buy / Sell read directly from action sensor attributes (no extra entities)
    assert today_charts[2]["series"][2]["entity"] == ent_map["action"]
    assert today_charts[2]["series"][2]["attribute"] == "average_buy_price"
    assert today_charts[2]["series"][3]["entity"] == ent_map["action"]
    assert today_charts[2]["series"][3]["attribute"] == "average_sell_price"

    # Quick Toggles (titled card + compact single-row horizontal-stack with all 4 toggles + Re-Optimize)
    toggles_stack = view["sections"][0]["cards"][1]
    assert toggles_stack["type"] == "vertical-stack"
    assert toggles_stack["grid_options"]["columns"] == "full"
    assert toggles_stack["cards"][0]["title"] == "Quick Toggles (Today)"
    toggles_row = toggles_stack["cards"][1]
    assert toggles_row["type"] == "horizontal-stack"
    assert len(toggles_row["cards"]) == 5
    assert all(c["type"] == "button" and c["icon_height"] == "16px" for c in toggles_row["cards"])
    assert any(c["entity"] == ent_map["home_all_day"] for c in toggles_row["cards"])
    reopt_btn = toggles_row["cards"][-1]
    assert "entity" not in reopt_btn
    assert reopt_btn["tap_action"]["action"] == "call-service"
    assert reopt_btn["tap_action"]["service"] == "solix_optimizer.reoptimize"
    assert len(view["sections"][0]["cards"]) == 2

    savings_view = cfg["views"][1]
    assert savings_view["path"] == "savings"
    assert savings_view["title"] == "Euro Savings"
    savings_stack = savings_view["sections"][0]["cards"][0]
    assert savings_stack["type"] == "vertical-stack"
    assert savings_stack["grid_options"]["columns"] == "full"
    # Contains single-row horizontal stack (Period selector + Prev/Current/Next buttons) and Markdown browser
    assert len(savings_stack["cards"]) == 2
    nav_row = savings_stack["cards"][0]
    assert nav_row["type"] == "horizontal-stack"
    assert nav_row["cards"][0]["title"] == "Euro Savings"
    assert nav_row["cards"][0]["entities"][0]["entity"] == ent_map["savings_browse_period"]
    savings_nav_btns = nav_row["cards"][1]["cards"]
    assert len(savings_nav_btns) == 3
    assert all(b["icon_height"] == "14px" for b in savings_nav_btns)
    assert [b["tap_action"]["service"] for b in savings_nav_btns] == [
        "solix_optimizer.navigate_savings",
        "solix_optimizer.navigate_savings",
        "solix_optimizer.navigate_savings",
    ]
    assert savings_stack["cards"][1]["type"] == "markdown"
    assert ent_map["savings_browser"] in savings_stack["cards"][1]["content"]


def test_dashboard_config_fallback_without_apexcharts() -> None:
    """Falls back cleanly to built-in Markdown card when apexcharts-card is not installed."""
    ent_map = {"action": "sensor.solix_action"}
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=False)
    stack_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    assert stack_cards[3]["type"] == "markdown"
    assert "sensor.solix_action" in stack_cards[3]["content"]


def test_dashboard_config_with_7day_chart_browser() -> None:
    """Renders Chart Day selector, compact Prev/Today/Next buttons, and -7d..+1d conditional views."""
    ent_map = {
        "action": "sensor.solixflow_optimizer_action",
        "chart_day": "select.solixflow_chart_day",
        "chart_prev_day": "button.solixflow_chart_previous_day",
        "chart_today": "button.solixflow_chart_today",
        "chart_next_day": "button.solixflow_chart_next_day",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=True)
    stack_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    # Index 3 = single-row horizontal-stack (Chart Day select left + 3 compact nav buttons right)
    nav_row = stack_cards[3]
    assert nav_row["type"] == "horizontal-stack"
    assert nav_row["cards"][0]["type"] == "entities"
    assert nav_row["cards"][0]["entities"][0]["entity"] == ent_map["chart_day"]
    nav_btns = nav_row["cards"][1]["cards"]
    assert len(nav_btns) == 3
    assert all(b["icon_height"] == "14px" for b in nav_btns)
    # Index 4 = compact Daily Totals (kWh) strip; Indices 5..13 = 9 conditional day views
    assert stack_cards[4]["type"] == "markdown"
    assert "daily_totals" in stack_cards[4]["content"]
    day_conds = stack_cards[5:]
    assert len(day_conds) == 9
    assert day_conds[0]["conditions"][0]["state"] == "Tomorrow"
    tmr_bat_card = day_conds[0]["card"]["cards"][0]
    assert tmr_bat_card["header"]["show_states"] is False
    assert tmr_bat_card["apex_config"]["legend"]["show"] is True
    tmr_bat_series = tmr_bat_card["series"]
    assert all(
        s["show"]["in_header"] is False and s["show"]["legend_value"] is False
        for s in tmr_bat_series
    )
    today_bat_card = day_conds[1]["card"]["cards"][0]
    assert today_bat_card["header"]["show_states"] is True
    assert today_bat_card["apex_config"]["legend"]["show"] is False
    today_bat_series = today_bat_card["series"]
    assert all(
        s["show"]["in_header"] == "before_now" and s["show"]["legend_value"] is False
        for s in today_bat_series
    )
    assert day_conds[1]["conditions"][0]["state"] == "Today"
    assert day_conds[2]["conditions"][0]["state"] == "Yesterday"
    assert day_conds[2]["card"]["cards"][0]["span"]["offset"] == "-1d"
    past_bat_card = day_conds[2]["card"]["cards"][0]
    assert past_bat_card["header"]["show_states"] is False
    assert all(
        s["show"]["in_header"] is False and s["show"]["legend_value"] is False
        for s in past_bat_card["series"]
    )
    # Also verify oldest past day (-7d) hides values in both header and legend
    oldest_bat_card = day_conds[8]["card"]["cards"][0]
    assert oldest_bat_card["header"]["show_states"] is False
    assert all(
        s["show"]["in_header"] is False and s["show"]["legend_value"] is False
        for s in oldest_bat_card["series"]
    )
    # Price chart headers: Today shows live before_now + averages; Tomorrow & Past days show only averages
    today_price_series = day_conds[1]["card"]["cards"][2]["series"]
    assert today_price_series[0]["show"]["in_header"] == "before_now"
    assert today_price_series[1]["show"]["in_header"] == "before_now"
    assert today_price_series[2]["attribute"] == "average_buy_price"
    assert today_price_series[3]["attribute"] == "average_sell_price"
    for non_today_idx, price_idx in ((0, 2), (2, 2)):  # Tomorrow & Yesterday (price at 2)
        p_series = day_conds[non_today_idx]["card"]["cards"][price_idx]["series"]
        assert p_series[0]["show"]["in_header"] is False
        assert p_series[0]["show"]["legend_value"] is False
        assert p_series[1]["show"]["in_header"] is False
        assert p_series[1]["show"]["legend_value"] is False
        assert p_series[2]["attribute"] == "average_buy_price"
        assert p_series[2]["show"]["in_header"] == "raw"
        assert p_series[3]["attribute"] == "average_sell_price"
        assert p_series[3]["show"]["in_header"] == "raw"
    assert day_conds[8]["conditions"][0]["state"] == "7 days ago"
    assert day_conds[8]["card"]["cards"][0]["span"]["offset"] == "-7d"


def test_default_tab_registry_contains_primary_battery_plan_tab() -> None:
    """Default DASHBOARD_TABS exposes Battery Plan and Euro Savings tabs."""
    assert len(DASHBOARD_TABS) == 2
    assert [tab.path for tab in DASHBOARD_TABS] == ["plan", "savings"]
    assert [tab.title for tab in DASHBOARD_TABS] == [
        "Battery Plan",
        "Euro Savings",
    ]
    first_tab = DASHBOARD_TABS[0]
    assert first_tab.icon == DASHBOARD_ICON
    assert first_tab.view_type == "sections"
    assert first_tab.max_columns == 3
    assert len({tab.path for tab in DASHBOARD_TABS}) == len(DASHBOARD_TABS)

    cfg = build_dashboard_config({"action": "sensor.solix_action"})
    assert cfg["title"] == DASHBOARD_TITLE
    assert len(cfg["views"]) == len(DASHBOARD_TABS)
    view = cfg["views"][0]
    assert view["title"] == "Battery Plan"
    assert view["path"] == "plan"
    assert view["icon"] == DASHBOARD_ICON
    assert view["type"] == "sections"
    assert view["max_columns"] == 3


def test_multi_tab_dashboard_renders_additional_views_with_shared_context() -> None:
    """Adding new DashboardTab entries produces multiple native Lovelace views in order."""
    ent_map = {
        "action": "sensor.solix_action",
        "shadow_mode": "switch.solix_shadow_mode",
    }

    def _build_diagnostics_sections(ctx: DashboardContext) -> list[dict[str, object]]:
        return [
            {
                "type": "grid",
                "column_span": 2,
                "cards": [
                    *_build_mode_banners(ctx),
                    {
                        "type": "markdown",
                        "title": "Axis Limit",
                        "content": f"{ctx.axis_limit} W",
                    },
                ],
            }
        ]

    def _build_panel_cards(ctx: DashboardContext) -> list[dict[str, object]]:
        return [{"type": "markdown", "content": ctx.entity("action", "fallback")}]

    custom_tabs = (
        *DASHBOARD_TABS,
        DashboardTab(
            path="diagnostics",
            title="Diagnostics",
            icon="mdi:chart-box-outline",
            builder=_build_diagnostics_sections,
            max_columns=2,
        ),
        DashboardTab(
            path="raw",
            title="Raw",
            icon="mdi:code-json",
            builder=_build_panel_cards,
            view_type="panel",
        ),
    )

    cfg = build_dashboard_config(
        ent_map,
        hard_max_power_w=7000.0,
        use_apexcharts=True,
        tabs=custom_tabs,
    )

    assert len(cfg["views"]) == 4
    assert [v["path"] for v in cfg["views"]] == [
        "plan",
        "savings",
        "diagnostics",
        "raw",
    ]
    assert [v["title"] for v in cfg["views"]] == [
        "Battery Plan",
        "Euro Savings",
        "Diagnostics",
        "Raw",
    ]

    diag_view = cfg["views"][2]
    assert diag_view["type"] == "sections"
    assert diag_view["max_columns"] == 2
    diag_cards = diag_view["sections"][0]["cards"]
    assert diag_cards[0]["conditions"][0]["entity"] == ent_map["shadow_mode"]
    assert diag_cards[2]["content"] == "8000 W"

    panel_view = cfg["views"][3]
    assert panel_view["type"] == "panel"
    assert "sections" not in panel_view
    assert "max_columns" not in panel_view
    assert panel_view["cards"][0]["content"] == ent_map["action"]


def test_dashboard_config_past_day_retroactive_flag_toggles() -> None:
    """Battery Plan tab includes retroactive exclusion note on Tomorrow/Today and flag bar + charts on past days."""
    ent_map = {
        "action": "sensor.solix_action",
        "average_buy_price": "sensor.solix_avg_buy",
        "average_sell_price": "sensor.solix_avg_sell",
        "chart_day": "select.solix_chart_day",
        "chart_prev_day": "button.solix_chart_prev",
        "chart_today": "button.solix_chart_today",
        "chart_next_day": "button.solix_chart_next",
        "chart_day_away": "switch.solix_selected_past_day_away",
        "chart_day_no_cooking": "switch.solix_selected_past_day_no_cooking",
        "chart_day_home_all_day": "switch.solix_selected_past_day_home_all_day",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=True)

    plan_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    plan_day_conds = [
        c
        for c in plan_cards
        if c.get("type") == "conditional"
        and c["conditions"][0].get("entity") == "select.solix_chart_day"
    ]
    assert len(plan_day_conds) == 9

    # Tomorrow and Today show battery card + timeline + price card = 3 cards (no redundant past-day hint)
    for idx, expected_state in ((0, "Tomorrow"), (1, "Today")):
        assert plan_day_conds[idx]["conditions"][0]["state"] == expected_state
        sub_cards = plan_day_conds[idx]["card"]["cards"]
        assert len(sub_cards) == 3
        assert sub_cards[0]["type"] == "custom:apexcharts-card"
        assert sub_cards[1]["type"] == "custom:apexcharts-card"
        assert sub_cards[1]["header"]["title"] == "Battery Mode Timeline"
        assert sub_cards[2]["type"] == "custom:apexcharts-card"

    # Yesterday .. 7 days ago show compact 3-button toggle row + battery card + timeline + price card = 4 cards
    for idx, expected_state in (
        (2, "Yesterday"),
        (3, "2 days ago"),
        (8, "7 days ago"),
    ):
        assert plan_day_conds[idx]["conditions"][0]["state"] == expected_state
        sub_cards = plan_day_conds[idx]["card"]["cards"]
        assert len(sub_cards) == 4
        flag_row = sub_cards[0]
        assert flag_row["type"] == "horizontal-stack"
        btns = flag_row["cards"]
        assert [b["entity"] for b in btns] == [
            "switch.solix_selected_past_day_away",
            "switch.solix_selected_past_day_no_cooking",
            "switch.solix_selected_past_day_home_all_day",
        ]
        assert all(
            b["type"] == "button"
            and b["icon_height"] == "14px"
            and b["show_state"] is True
            and b["tap_action"] == {"action": "toggle"}
            for b in btns
        )
        assert sub_cards[1]["type"] == "custom:apexcharts-card"
        assert sub_cards[2]["type"] == "custom:apexcharts-card"
        assert sub_cards[2]["header"]["title"] == "Battery Mode Timeline"
        assert sub_cards[3]["type"] == "custom:apexcharts-card"


def test_dashboard_mobile_chart_readability_defaults() -> None:
    """Charts use compact titles, auto-scaled negative power Y-axis, HH:mm ticks, and translucent areas."""
    ent_map = {
        "action": "sensor.solix_action",
        "chart_day": "select.solix_chart_day",
    }
    cfg = build_dashboard_config(ent_map, hard_max_power_w=3500.0, use_apexcharts=True)
    plan_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    day_conds = {
        c["conditions"][0]["state"]: c["card"]["cards"]
        for c in plan_cards
        if c.get("type") == "conditional"
        and c["conditions"][0].get("entity") == "select.solix_chart_day"
    }

    # 1. Shortened chart header titles across Today, Tomorrow, Yesterday, and older past days
    assert day_conds["Today"][0]["header"]["title"] == "Today's Battery Plan"
    assert day_conds["Today"][2]["header"]["title"] == "Today's Electricity Prices"
    assert day_conds["Tomorrow"][0]["header"]["title"] == "Tomorrow's Battery Plan"
    assert day_conds["Tomorrow"][2]["header"]["title"] == "Tomorrow's Electricity Prices"
    assert day_conds["Yesterday"][0]["header"]["title"] == "Yesterday's Battery History"
    assert day_conds["Yesterday"][2]["header"]["title"] == "Yesterday's Electricity Prices"
    assert day_conds["2 days ago"][0]["header"]["title"] == "2 days ago — Battery History"
    assert day_conds["2 days ago"][2]["header"]["title"] == "2 days ago — Electricity Prices"

    battery_card = day_conds["Today"][0]
    price_card = day_conds["Today"][2]

    # 2. Power Y-axis auto-scales negative bound with padding + nice scale and adds 0 W baseline
    power_axis = battery_card["yaxis"][0]
    assert power_axis["id"] == "power"
    assert power_axis["min"] == "|-250|"
    assert power_axis["max"] == 4500
    assert power_axis["apex_config"]["forceNiceScale"] is True
    zero_annotations = battery_card["apex_config"]["annotations"]["yaxis"]
    assert len(zero_annotations) == 1
    assert zero_annotations[0]["y"] == 0
    assert zero_annotations[0]["yAxisIndex"] == 0

    # 3. Compact local-time HH:mm X-axis labels on both Battery Plan and Electricity Prices charts
    expected_xaxis = {
        "labels": {
            "format": "HH:mm",
            "datetimeUTC": False,
            "hideOverlappingLabels": True,
            "rotate": 0,
        }
    }
    assert battery_card["apex_config"]["xaxis"] == expected_xaxis
    assert price_card["apex_config"]["xaxis"] == expected_xaxis
    assert battery_card["apex_config"]["xaxis"] is not price_card["apex_config"]["xaxis"]

    # 4. Translucent area fills + thin strokes for Self-Consumption and Grid Consumption; colors preserved
    series_by_name = {s["name"]: s for s in battery_card["series"]}
    self_cons = series_by_name["Self-Consumption (Home)"]
    assert self_cons["type"] == "area"
    assert self_cons["color"] == "#3498db"
    assert self_cons["opacity"] == 0.35
    assert self_cons["stroke_width"] == 1.2

    grid_import = series_by_name["Grid Consumption (Import)"]
    assert grid_import["type"] == "area"
    assert grid_import["color"] == "#ff6b6b"
    assert grid_import["opacity"] == 0.22
    assert grid_import["stroke_width"] == 1.2

    assert series_by_name["Solar (PV)"]["color"] == "#f1c40f"
    assert "s.solar_w" in series_by_name["Solar (PV)"]["data_generator"]
    assert series_by_name["Battery Charge"]["color"] == "#2ecc71"
    assert "s.charge_w" in series_by_name["Battery Charge"]["data_generator"]
    assert series_by_name["Grid Export (Sell)"]["color"] == "#e67e22"
    assert "s.grid_export_w" in series_by_name["Grid Export (Sell)"]["data_generator"]
    assert series_by_name["Current / Planned SoC (%)"]["color"] == "#e0e0e0"


def test_dashboard_config_missing_tomorrow_prices() -> None:
    """Displays clean placeholder message and hides Projected Daily Totals & charts when tomorrow's prices are missing."""
    ent_map = {"action": "sensor.solix_action", "chart_day": "select.solix_chart_day"}
    cfg = build_dashboard_config(ent_map, has_tomorrow_prices=False)
    stack_cards = cfg["views"][0]["sections"][0]["cards"][0]["cards"]
    # Daily Totals card (index 4) is wrapped in a conditional hiding it on Tomorrow
    totals_cond = stack_cards[4]
    assert totals_cond["type"] == "conditional"
    assert totals_cond["conditions"][0]["state_not"] == "Tomorrow"
    assert totals_cond["card"]["type"] == "markdown"
    tmr_cond = next(
        c
        for c in stack_cards
        if c.get("type") == "conditional" and c["conditions"][0].get("state") == "Tomorrow"
    )
    tmr_items = tmr_cond["card"]["cards"]
    # Should contain ONLY the placeholder markdown message (no daily totals, no hint, no charts)
    assert len(tmr_items) == 1
    assert tmr_items[0]["type"] == "markdown"
    assert "Tomorrow's prices not available yet" in tmr_items[0]["content"]
    assert "Battery plan unavailable until tomorrow's prices are published" in tmr_items[0]["content"]


def test_battery_mode_timeline_bar_details() -> None:
    """Battery Mode Timeline renders as a stacked 24h ApexCharts strip with mode colors, Now marker, and aligned X-axis."""
    from custom_components.solix_optimizer.dashboard_charts import build_battery_mode_timeline

    card = build_battery_mode_timeline("sensor.solix_action", day_offset=0)
    assert card["type"] == "custom:apexcharts-card"
    assert card["header"]["title"] == "Battery Mode Timeline"
    assert card["graph_span"] == "24h"
    assert card["now"] == {"show": True, "label": "Now"}
    assert card["apex_config"]["chart"]["stacked"] is True
    assert card["yaxis"][0] == {"id": "mode", "min": 0, "max": 2.6, "show": False}

    series_by_name = {s["name"]: s for s in card["series"]}
    assert series_by_name["Charge"]["color"] == "#2ecc71"
    assert series_by_name["Self-Consumption"]["color"] == "#3498db"
    assert series_by_name["Grid Export"]["color"] == "#e67e22"
    assert series_by_name["Idle"]["color"] == "#64748B"
    assert all(s["type"] == "column" for s in card["series"])

    card_tomorrow = build_battery_mode_timeline("sensor.solix_action", day_offset=1)
    assert card_tomorrow["type"] == "custom:apexcharts-card"
    assert card_tomorrow["span"] == {"start": "day", "offset": "+1d"}
    assert card_tomorrow["now"] == {"show": False}

    card_past = build_battery_mode_timeline("sensor.solix_action", day_offset=-2)
    assert card_past["span"] == {"start": "day", "offset": "-2d"}
    assert card_past["now"] == {"show": False}

    card_tomorrow_no_prices = build_battery_mode_timeline(
        "sensor.solix_action", day_offset=1, has_tomorrow_prices=False
    )
    assert card_tomorrow_no_prices["type"] == "markdown"
    assert "Tomorrow's prices not available yet" in card_tomorrow_no_prices["content"]


def _collect_markdown_cards(node: object) -> list[dict[str, object]]:
    """Recursively collect all Lovelace markdown card dicts from a dashboard config."""
    found: list[dict[str, object]] = []
    if isinstance(node, dict):
        if node.get("type") == "markdown" and isinstance(node.get("content"), str):
            found.append(node)
        for value in node.values():
            found.extend(_collect_markdown_cards(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_markdown_cards(item))
    return found


def test_dashboard_markdown_jinja_templates_render_cleanly() -> None:
    """Every Lovelace markdown Jinja template compiles and renders cleanly for both populated and unavailable states."""
    import re
    from datetime import UTC, datetime

    import pytest

    jinja2 = pytest.importorskip("jinja2")

    ent_map = {
        "action": "sensor.solix_action",
        "chart_day": "select.solix_chart_day",
        "shadow_mode": "switch.solix_shadow_mode",
        "savings_browser": "sensor.solix_savings_browser",
        "savings_browse_period": "select.solix_savings_browse_period",
        "no_cooking_tonight": "switch.solix_no_cooking",
        "away_today": "switch.solix_away",
        "home_all_day": "switch.solix_home",
        "vacation_mode": "switch.solix_vacation",
        "chart_day_away": "switch.solix_past_away",
        "chart_day_no_cooking": "switch.solix_past_no_cooking",
        "chart_day_home_all_day": "switch.solix_past_home",
    }

    populated_states = {
        "sensor.solix_action": "self_consumption",
        "select.solix_chart_day": "Today",
        "switch.solix_shadow_mode": "off",
        "sensor.solix_savings_browser": "€1.23",
    }
    populated_attrs = {
        "sensor.solix_action": {
            "status_note": "Self-Consumption active — 380 W.",
            "daily_totals": {
                "solar_charge_kwh": 1.25,
                "grid_charge_kwh": 2.10,
                "self_consumption_kwh": 3.45,
                "export_kwh": 0.50,
                "grid_import_kwh": 4.20,
                "actual_so_far": {
                    "solar_charge_kwh": 0.10,
                    "grid_charge_kwh": 1.00,
                    "self_consumption_kwh": 0.80,
                    "export_kwh": 0.00,
                    "grid_import_kwh": 1.50,
                },
            },
            "schedule": [
                {
                    "start": "2027-01-01T00:00:00+01:00",
                    "action": "charge",
                    "battery_power_w": 2000,
                    "soc_pct": 55.0,
                    "buy_price": 0.18,
                    "sell_price": 0.08,
                },
                {
                    "start": "2027-01-01T12:00:00+01:00",
                    "action": "self_consumption",
                    "battery_power_w": -400,
                    "soc_pct": 70.0,
                    "buy_price": 0.30,
                    "sell_price": 0.12,
                },
            ],
        },
        "sensor.solix_savings_browser": {
            "period_label": "This Month (January 2027)",
            "markdown_table": "Net: €1.23\n\n| Day | Net € |\n|---|---|\n| 2027-01-01 | €1.23 |",
        },
    }

    scenarios = [
        ("populated", populated_states, populated_attrs),
        ("unavailable", {}, {}),
    ]

    configs = [
        build_dashboard_config(ent_map, use_apexcharts=True, has_tomorrow_prices=True),
        build_dashboard_config(ent_map, use_apexcharts=True, has_tomorrow_prices=False),
        build_dashboard_config(ent_map, use_apexcharts=False, has_tomorrow_prices=True),
    ]

    env = jinja2.Environment()
    indented_html_re = re.compile(r"^[ ]{4,}<(?:div|table|tr|td|th|span|p)\b", re.MULTILINE)

    for cfg in configs:
        md_cards = _collect_markdown_cards(cfg)
        assert md_cards, "Expected at least one markdown card in dashboard config"
        for scenario_name, state_map, attr_map in scenarios:
            ctx = {
                "states": lambda eid, _m=state_map: _m.get(eid, "unavailable"),
                "state_attr": lambda eid, attr, _a=attr_map: _a.get(eid, {}).get(attr),
                "is_state": lambda eid, val, _m=state_map: _m.get(eid, "unavailable") == val,
                "now": lambda: datetime(2027, 1, 1, 9, 15, tzinfo=UTC),
            }
            for card in md_cards:
                template = env.from_string(str(card["content"]))
                rendered = template.render(**ctx)
                # Must not leave raw unrendered Jinja tags
                assert "{{" not in rendered, f"Unrendered Jinja in {card.get('title')} ({scenario_name})"
                assert "{%" not in rendered, f"Unrendered Jinja block in {card.get('title')} ({scenario_name})"
                # Guard against 4+ space indented HTML blocks that HA Markdown renders as raw code blocks
                assert not indented_html_re.search(rendered), (
                    f"4-space indented HTML detected in {card.get('title')} ({scenario_name}):\n{rendered[:300]}"
                )



