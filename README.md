# SolixHA — Deterministic LP Battery Optimizer & 7-Day Habit Forecaster

A native **Home Assistant Custom Integration (HACS)** for the **Anker SOLIX Solarbank Max AC** (and multi-unit setups) on dynamic electricity contracts (**Frank Energie**, Nord Pool, ENTSO-E, EnergyZero/ANWB, Tibber, Zonneplan) with PV solar integration.

## Highlights

- **Pure-Python Exact Deterministic LP Optimizer (Zero C Dependencies)**: Solves 15-minute and 60-minute horizons (24–48h) to exact LP optimality in milliseconds — installs cleanly on **Raspberry Pi / Home Assistant OS (Alpine/`musl`)** with no `scipy`/`highspy` wheel issues.
- **Profitable Grid-Export Arbitrage**: Prioritizes upcoming household demand first, then actively sells surplus energy back to the grid (`discharge_export`) whenever the feed-in spread exceeds round-trip efficiency loss, cycle degradation, and optional extra profit margin.
- **4-Mode Supervisory Control**: Lets your Anker SOLIX's native fast local meter loop handle second-by-second variable appliances (`self_consumption`), holds SoC (`idle`), AC-charges in cheap/negative slots (`charge`), and exports at peak spikes (`discharge_export`).
- **Connection-Group Power Guardrails & Seamless 1 → 2+ Battery Scaling**: Separate configurable **Max Charge Power (W)** and **Max Discharge Power (W)** variables, bounded by `connection_groups × max_power_per_unit_w` (default `3,500 W` per Anker Max AC group; scales to `7,000 W` for 2 batteries on 2 separate connection groups with automatic per-unit splitting & clamping).
- **Hierarchical 7-Day-of-Week Habit Forecaster**: Learns individual 15-minute load curves for **Monday through Sunday** (7 × 96 slots) from your P1 meter while subtracting live & historical Anker battery AC charge/discharge power and AC-coupled PV. Configurable rolling window (default **4 weeks / 28 days**).
- **Event & Vacation Toggles**: Built-in **No Cooking Tonight (Takeout / Uber Eats / Thuisbezorgd)** and **Away / Low Usage Today** switches auto-reset at midnight, while **Vacation Mode (Profit Arbitrage)** stays ON until manually cancelled (survives reboots), expects a low flat baseload across today & tomorrow, skips pointless low-wattage trickle discharges (< 300 W), collects solar/cheap power, and exports at profitable peaks — all while pausing habit learning so your 7-day baseline stays clean.
- **Multi-Period Euro Savings Tracker**: Persisted realized savings for **Today, This Week, This Month, This Year, and Lifetime Total (€)** plus Shadow Mode simulated savings.
- **Raspberry Pi SD-Card Wear Protection**: Uses Home Assistant's `_unrecorded_attributes` so large schedule JSON arrays are **never** written to SQLite, plus 3-hour deferred `.storage/` flushes (< 0.5 MB/day).
- **One-Click Backup & Restore**: Download your full 7-day habit profiles + euro savings history via HA Diagnostics or `button.solix_optimizer_export_backup`, and restore instantly after a reinstall or SD card swap via `solix_optimizer.restore_backup`.

---

## Zero-Risk Testing on Windows (Docker Sandbox)

Want to try SolixHA before touching your Raspberry Pi? Run the included disposable Home Assistant sandbox with simulated P1, Anker SOLIX, Frank Energie (48h 15-min prices), and Solar entities:

```powershell
docker compose -f dev/docker-compose.yml up
```

1. Open `http://localhost:8123` and finish HA onboarding.
2. Go to **Settings → Devices & Services → Add Integration → SolixHA Battery Optimizer**.
3. Pick the pre-configured `mock_*` sensors (`sensor.mock_p1_net_power`, `sensor.mock_anker_soc`, `sensor.mock_anker_ac_power`, `sensor.mock_anker_solar_power`, `sensor.mock_frank_buy_price`).
4. Explore the Today/Tomorrow schedule, test **No Cooking Tonight**, and test Backup/Restore.
5. When done, stop and delete the container with `docker compose -f dev/docker-compose.yml down`.

---

## Installation in Home Assistant (Raspberry Pi / HA OS)

### Prerequisites
- Home Assistant `2024.6.0` or newer.
- Existing HA entities for your **P1 Meter**, **official Anker SOLIX integration** (SoC, AC charge/discharge power, solar power), and a **dynamic electricity tariff integration** (e.g., Frank Energie).
- *(Optional, recommended)* **Forecast.Solar** (built into HA Core — no inverter Modbus needed) or **Solcast**, or any HA `weather.*` entity as fallback.
- *(Optional, for the Today/Tomorrow 4-state graph)* **ApexCharts Card** installed via HACS Frontend.

### Option A: Install via HACS (Recommended)
1. Open **HACS** → **⋮** menu (top right) → **Custom repositories**.
2. Add your `SolixHA` GitHub repository URL with category **Integration**.
3. Search for **SolixHA Battery Optimizer** → **Download** → **Restart Home Assistant**.

### Option B: Manual Installation
1. Copy `custom_components/solix_optimizer/` into your Home Assistant config directory at:
   ```text
   /config/custom_components/solix_optimizer/
   ```
2. Restart Home Assistant (**Settings → System → Restart**).

### Initial Configuration (UI Setup Wizard)
1. Go to **Settings → Devices & Services → Add Integration** → search **SolixHA Battery Optimizer**.
2. **Step 1 (Meters & Tariff)**: Select your P1 power sensor, Anker SOLIX SoC & battery AC power sensor(s), and dynamic buy/sell price sensor(s). Set your Frank Energie buy/sell fees, Dutch *energiebelasting* (EB), 21% BTW, and *saldering* mode.
3. **Step 2 (Solar & Forecast)**: Select your Anker SOLIX solar power sensor (`pv_coupling_mode = ac_coupled` if your roof inverter is on a separate circuit), plus Forecast.Solar / Solcast (or fallback `weather.*` entity + panel kWp).
4. **Step 3 (Battery, Guardrails & Habit Window)**: Set capacity (`7.0 kWh`), connection groups (`1` = 3,500 W max; `2` = 7,000 W max), max charge/discharge power (`3,000 W`), RTE (`0.88`), min/max SoC (`10–100%`), degradation cost (`€0.04/kWh`), and habit rolling window (`4 weeks` default).
5. **Step 4 (Control Mapping — Optional during Shadow Mode)**: Leave blank to run purely in Shadow Mode while building history, or map your Anker mode `select.*` and output `number.*` entities. **Shadow Mode starts ON by default.**

---

## Lovelace Dashboard YAML (Today & Tomorrow 4-State Plan Graph)

Requires [ApexCharts Card](https://github.com/RomRider/apexcharts-card) (via HACS Frontend). Add a Manual card and paste:

```yaml
type: vertical-stack
cards:
  - type: custom:apexcharts-card
    header:
      show: true
      title: SolixHA — Today & Tomorrow Battery Plan (4 States)
      show_states: true
    graph_span: 48h
    span:
      start: day
    now:
      show: true
      label: Now
    yaxis:
      - id: power
        decimals: 0
        apex_config:
          title:
            text: Power (W)
      - id: soc
        opposite: true
        min: 0
        max: 100
        decimals: 0
        apex_config:
          title:
            text: SoC (%)
      - id: price
        opposite: true
        decimals: 2
        show: false
    series:
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Charge (Grid/PV)
        type: column
        yaxis_id: power
        color: "#2ecc71"
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.charge_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Self-Consumption (Home)
        type: column
        yaxis_id: power
        color: "#3498db"
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.self_consumption_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Grid Export (Sell)
        type: column
        yaxis_id: power
        color: "#f39c12"
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.export_w]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Planned SoC (%)
        type: line
        yaxis_id: soc
        color: "#9b59b6"
        stroke_width: 2
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.soc_pct]);
      - entity: sensor.solixha_battery_optimizer_optimizer_action
        name: Buy Price (€/kWh)
        type: line
        yaxis_id: price
        color: "#e74c3c"
        stroke_width: 1.5
        data_generator: |
          return (entity.attributes.schedule || []).map(s => [new Date(s.start).getTime(), s.buy_price]);

  - type: entities
    title: SolixHA Controls & Daily Event Toggles
    entities:
      - entity: switch.solixha_battery_optimizer_shadow_mode_dry_run
      - entity: switch.solixha_battery_optimizer_allow_grid_export_arbitrage
      - entity: switch.solixha_battery_optimizer_no_cooking_tonight_takeout
      - entity: switch.solixha_battery_optimizer_away_low_usage_today
      - entity: switch.solixha_battery_optimizer_vacation_mode_profit_arbitrage
      - entity: number.solixha_battery_optimizer_max_charge_power
      - entity: number.solixha_battery_optimizer_max_discharge_power
      - entity: button.solixha_battery_optimizer_re_optimize_now
      - entity: button.solixha_battery_optimizer_export_habits_savings_backup

  - type: entities
    title: Euro Savings Summary
    entities:
      - entity: sensor.solixha_battery_optimizer_expected_savings_horizon
      - entity: sensor.solixha_battery_optimizer_savings_today
      - entity: sensor.solixha_battery_optimizer_savings_this_week
      - entity: sensor.solixha_battery_optimizer_savings_this_month
      - entity: sensor.solixha_battery_optimizer_savings_this_year
      - entity: sensor.solixha_battery_optimizer_savings_total
```

---

## Backup & Restore (SD-Card Safety)

- **Export**: Press `button.solixha_battery_optimizer_export_habits_savings_backup` (writes `/config/solix_optimizer_backup.json`) **or** go to *Settings → Devices & Services → SolixHA → ⋮ → Download Diagnostics* to download directly in your browser.
- **Restore**: Copy your JSON backup to `/config/solix_optimizer_backup.json` on your fresh Home Assistant install and run the action `solix_optimizer.restore_backup` in *Developer Tools → Actions*. Both your 7-day habit profiles and multi-period euro savings history resume immediately!

---

## Running Unit Tests Locally

```powershell
pip install -e ".[dev]"
pytest -v
ruff check custom_components tests
```
