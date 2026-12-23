# SolixHA — Home Assistant Lovelace Dashboards

## Built-In Auto-Registered Dashboard (Zero Manual Setup!)

When you install **SolixHA Battery Optimizer**, it **automatically registers a dedicated `SolixHA` dashboard right in your Home Assistant sidebar** (`/solix-optimizer`):
- Automatically resolves your exact entity IDs (even if you assigned the device to an Area like *Attic* or *Garage*).
- Automatically scales the power axis to your configured connection-group guardrail (`±3,500 W` for 1 battery, `±7,000 W` for 2 batteries).
- Automatically renders the **full-width 2-panel ApexCharts graph** if [ApexCharts Card](https://github.com/RomRider/apexcharts-card) is installed via HACS, or falls back cleanly to a built-in Markdown 4-state schedule table until you install ApexCharts Card.

---

## Optional: Manual Card YAML (for Custom Dashboards)

If you prefer embedding SolixHA cards into your own custom Lovelace dashboard instead of using the built-in sidebar panel, copy any of the cards below.

> **Note on Entity IDs**: Replace `solixha_battery_optimizer_` below if Home Assistant prefixed your entities with an area name (for example, `attic_solixha_battery_optimizer_`).

---

## Prerequisites for the Interactive Chart

Install **[ApexCharts Card](https://github.com/RomRider/apexcharts-card)** via **HACS → Frontend → Explore & Download Repositories** and refresh your browser.

For the cleanest full-width view:
1. Go to **Settings → Dashboards → + Add Dashboard → New dashboard from scratch** (name it `SolixHA`).
2. Open the **SolixHA** dashboard → click the **pencil icon** (Edit) → edit the section and set **Column span** to **4** (or switch the view type to **Panel**).
3. Click **+ Add Card → Manual** and paste any of the cards below.

---

## 1. Today & Tomorrow 4-State Battery Plan + Prices (2-Panel Chart)

Plots **Charge** (green), **Self-Consumption** (blue), and **Grid Export / Sell** (orange) as solid shaded stepline blocks, overlaid with a smooth **Planned SoC (%)** curve, plus a synchronized **Buy vs. Sell Price (€/kWh)** chart underneath.

```yaml
type: vertical-stack
grid_options:
  columns: full
cards:
  - type: custom:apexcharts-card
    header:
      show: true
      title: SolixHA — Today & Tomorrow Battery Plan (4 States + SoC)
      show_states: true
    graph_span: 48h
    span:
      start: day
    now:
      show: true
      label: Now
    apex_config:
      chart:
        height: 300
        stacked: false
      legend:
        position: top
      grid:
        borderColor: "rgba(255,255,255,0.08)"
      tooltip:
        shared: true
        x:
          format: "ddd HH:mm"
    yaxis:
      - id: power
        min: -3500
        max: 3500
        decimals: 0
        apex_config:
          tickAmount: 7
          title:
            text: Power (W)
      - id: soc
        opposite: true
        min: 0
        max: 100
        decimals: 0
        apex_config:
          tickAmount: 5
          title:
            text: SoC (%)
    series:
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Charge (Grid/PV)
        type: area
        curve: stepline
        yaxis_id: power
        color: "#2ecc71"
        opacity: 0.45
        stroke_width: 2
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.charge_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Self-Consumption (Home)
        type: area
        curve: stepline
        yaxis_id: power
        color: "#3498db"
        opacity: 0.45
        stroke_width: 2
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.self_consumption_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Grid Export (Sell)
        type: area
        curve: stepline
        yaxis_id: power
        color: "#f39c12"
        opacity: 0.50
        stroke_width: 2
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.export_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Planned SoC (%)
        type: line
        curve: smooth
        yaxis_id: soc
        color: "#e0e0e0"
        stroke_width: 2.5
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.soc_pct]);

  - type: custom:apexcharts-card
    header:
      show: true
      title: Dynamic Electricity Prices (Buy vs. Sell)
      show_states: true
    graph_span: 48h
    span:
      start: day
    now:
      show: true
      label: Now
    apex_config:
      chart:
        height: 180
      legend:
        position: top
      grid:
        borderColor: "rgba(255,255,255,0.08)"
      tooltip:
        shared: true
        x:
          format: "ddd HH:mm"
    yaxis:
      - id: price
        decimals: 4
        apex_config:
          title:
            text: €/kWh
    series:
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Buy Price (€/kWh)
        type: area
        curve: stepline
        yaxis_id: price
        color: "#e74c3c"
        opacity: 0.25
        stroke_width: 2
        float_precision: 5
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.buy_price]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Sell / Feed-In (€/kWh)
        type: line
        curve: stepline
        yaxis_id: price
        color: "#1abc9c"
        stroke_width: 2
        float_precision: 5
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.sell_price]);
```

*(Tip: If you expand to 2 Anker SOLIX batteries on 2 separate connection groups, change `min: -3500` / `max: 3500` to `-7000` / `7000`.)*

---

## 2. Controls, Daily Event Toggles & Vacation Mode Card

```yaml
type: entities
title: SolixHA — Controls & Event Toggles
entities:
  - entity: sensor.solixha_battery_optimizer_optimizer_action
  - entity: sensor.solixha_battery_optimizer_target_battery_power
  - entity: sensor.solixha_battery_optimizer_reconstructed_household_load
  - entity: sensor.solixha_battery_optimizer_habit_load_forecast
  - entity: sensor.solixha_battery_optimizer_last_controller_command
  - entity: switch.solixha_battery_optimizer_shadow_mode_dry_run
  - entity: switch.solixha_battery_optimizer_allow_grid_export_arbitrage
  - entity: switch.solixha_battery_optimizer_no_cooking_tonight_takeout
  - entity: switch.solixha_battery_optimizer_away_low_usage_today
  - entity: switch.solixha_battery_optimizer_vacation_mode_profit_arbitrage
  - entity: number.solixha_battery_optimizer_max_charge_power
  - entity: number.solixha_battery_optimizer_max_discharge_power
  - entity: button.solixha_battery_optimizer_re_optimize_now
  - entity: button.solixha_battery_optimizer_export_habits_savings_backup
```

---

## 3. Multi-Period Euro Savings Card

```yaml
type: entities
title: SolixHA — Euro Savings Summary
entities:
  - entity: sensor.solixha_battery_optimizer_expected_savings_horizon
  - entity: sensor.solixha_battery_optimizer_savings_today
  - entity: sensor.solixha_battery_optimizer_savings_this_week
  - entity: sensor.solixha_battery_optimizer_savings_this_month
  - entity: sensor.solixha_battery_optimizer_savings_this_year
  - entity: sensor.solixha_battery_optimizer_savings_total
```

---

## 4. Zero-Install Fallback (Built-in Markdown Table)

If you don't want to install ApexCharts Card yet, you can use Home Assistant's built-in Markdown card:

```yaml
type: markdown
title: Today & Tomorrow 4-State Plan (Next 24h)
content: |
  | Time | Action | Power | SoC | Buy € | Sell € |
  | :--- | :--- | ---: | ---: | ---: | ---: |
  {% for s in state_attr('sensor.solixha_battery_optimizer_optimizer_action', 'schedule')[:24] %}
  | {{ s.start[11:16] }} | {% if s.action == 'charge' %}🟢 Charge{% elif s.action == 'discharge_export' %}🟠 Export{% elif s.action == 'self_consumption' %}🔵 Self-Cons{% else %}⚪ Idle{% endif %} | {{ s.target_w }} W | {{ s.soc_pct }}% | {{ "%.2f"|format(s.buy_price) }} | {{ "%.2f"|format(s.sell_price) }} |
  {% endfor %}
```
