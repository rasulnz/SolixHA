<p align="center">
  <img src="custom_components/solix_optimizer/brand/icon.png" alt="SolixFlow Logo" width="140" height="140" />
</p>

<h1 align="center">SolixFlow — Deterministic LP Battery Optimizer & 7-Day Habit Forecaster</h1>

A hardware-agnostic **Home Assistant Custom Integration** (installable via **Home Assistant Marketplace** or manually) for **any Home Assistant-connected home battery** (single or multi-unit setups) on dynamic electricity contracts (**Nord Pool**, ENTSO-E, EnergyZero/ANWB, Tibber, Zonneplan, or any dynamic Energy Provider) with PV solar integration.

## Highlights

- **Pure-Python Exact Deterministic LP Optimizer (Zero C Dependencies)**: Solves 15-minute and 60-minute horizons (24–48h) to exact LP optimality in milliseconds — installs cleanly on **Raspberry Pi / Home Assistant OS (Alpine/`musl`)** with no `scipy`/`highspy` wheel issues.
- **Profitable Grid-Export Arbitrage**: Prioritizes upcoming household demand first, then actively sells surplus energy back to the grid (`discharge_export`) whenever the feed-in spread exceeds round-trip efficiency loss, cycle degradation, and optional extra profit margin.
- **4-Mode Supervisory Control**: Lets your battery's native fast local meter loop handle second-by-second variable appliances (`self_consumption`), holds SoC (`idle`), AC-charges in cheap/negative slots (`charge`), and exports at peak spikes (`discharge_export`).
- **Connection-Group Power Guardrails & Seamless 1 → 2+ Battery Scaling**: Separate configurable **Max Charge Power (W)** and **Max Discharge Power (W)** variables, bounded by `connection_groups × max_power_per_unit_w` (default `3,500 W` per 16A connection group; scales to `7,000 W` for 2 batteries on 2 separate connection groups with automatic per-unit splitting & clamping).
- **Hierarchical 7-Day-of-Week Habit Forecaster**: Learns individual 15-minute load curves for **Monday through Sunday** (7 × 96 slots) from your P1 meter while subtracting live & historical battery AC charge/discharge power and AC-coupled PV. Configurable rolling window (default **4 weeks / 28 days**).
- **Event & Vacation Toggles**: Built-in **No Cooking Tonight (Takeout / Uber Eats / Thuisbezorgd)** and **Away / Low Usage Today** switches auto-reset at midnight, **Home All Day (High Load)** boosts daytime (`08:00–22:00`) forecasted demand for heavy baking/laundry days (auto-resetting at midnight, or tomorrow midnight when toggled at/after `18:00` so cheap overnight charging buffers extra energy), and **Vacation Mode (Profit Arbitrage)** stays ON until manually cancelled (survives reboots), expects a low flat baseload across today & tomorrow, skips pointless low-wattage trickle discharges (< 300 W), collects solar/cheap power, and exports at profitable peaks — all mutually exclusive and pausing habit learning so your 7-day baseline stays clean.
- **Anti-Chatter Relay Protection & Planner-Only Cold Derating**: Bellman-guided anti-chatter smoothing eliminates unprofitable 15-minute mode blips (default `< €0.03`) while preserving high-value spikes. Optional outdoor LFP cold-weather derating applies strictly to the LP planner for realistic timing/capacity estimates while letting your battery's own hardware BMS ramp live power smoothly as cells warm up.
- **Multi-Period Euro Savings Tracker & Browser**: Persisted realized savings for **Today, This Week, This Month, This Year, and Lifetime Total (€)** plus Shadow Mode simulated savings, interactive Day/Week/Month/Year browser, 400-day daily retention, and automatic permanent `"YYYY-MM"` monthly rollups.
- **7-Day Persisted Chart History, Recorder Backfill & Retroactive Past-Day Flagging**: Browse **Tomorrow**, **Today**, **Yesterday**, and up to **7 days ago** directly in the sidebar dashboard. Combines SolixFlow's persisted 15-minute telemetry with automatic read-only Home Assistant Recorder backfill (Long-Term Statistics with automatic state-history fallback for P1, battery power/SoC, PV, and price sensors). Forgot to flip a toggle? Retroactively mark any of the past 7 days as **Away** or **No Cooking** right above that day's chart to exclude outlier days from your 7-day habit baseline. Dates with no SolixFlow or Recorder history are omitted from `Chart Day` and clamped by navigation buttons.
- **Raspberry Pi SD-Card Wear Protection**: Uses `_unrecorded_attributes` across all large arrays, transient per-tick fields, and breakdown dicts so HA Recorder never writes them to SQLite; single-shot 3-hour deferred `.storage/` flushes + dirty-only shutdown flushes; RAM-only telemetry & UI navigation.
- **One-Click Backup & UI Restore**: Download your 7-day habit profiles + euro savings history via HA Diagnostics or `button.solixflow_export_habits_savings_backup`, and restore directly in the Home Assistant UI (**Settings → Devices & Services → SolixFlow → Configure → Restore Backup**) or via `solix_optimizer.restore_backup`.

---

## Zero-Risk Testing on Windows (Docker Sandbox)

Want to try SolixFlow before touching your Raspberry Pi? Run the included disposable Home Assistant sandbox with simulated P1, Home Battery, and Solar entities (pair with Home Assistant's built-in **Nord Pool** integration for real live 15-minute prices):

```powershell
docker compose -f dev/docker-compose.yml up
```

1. Open `http://localhost:8123` and finish HA onboarding.
2. Add the official **Nord Pool** integration (*Settings → Devices & Services → + Add Integration → Nord Pool*, area `NL`, currency `EUR`).
3. Go to **Settings → Devices & Services → + Add Integration → SolixFlow** and pick `sensor.mock_p1_net_power`, `sensor.mock_battery_soc`, `sensor.mock_battery_ac_power`, `sensor.mock_solar_power`, and `sensor.nord_pool_nl_current_price`.
4. Explore the Today/Tomorrow schedule, test **No Cooking Tonight**, and test Backup/Restore.
5. When done, stop and delete the container with `docker compose -f dev/docker-compose.yml down`.

---

## Installation in Home Assistant (Raspberry Pi / HA OS)

### Prerequisites
- Home Assistant `2024.6.0` or newer.
- Existing HA entities for your **P1 Meter**, **Home Battery integration** (SoC, AC charge/discharge power, optional mode/power controls), and **Nord Pool** (built into HA Core — auto-fetches 15-minute prices!) or another dynamic Energy Provider tariff integration.
- *(Optional, recommended)* **Forecast.Solar** (built into HA Core — no inverter Modbus needed) or **Solcast**, or any HA `weather.*` entity as fallback.
- *(Optional, for the Today/Tomorrow 4-state graph)* **ApexCharts Card** installed via Home Assistant Marketplace / Frontend.

### Option A: Install via Home Assistant Marketplace (Recommended)
1. In Home Assistant, open **Settings → Devices & Services → Marketplace** (or **Add-ons / Extensions Marketplace** → **⋮** → **Custom repositories**).
2. Add the public repository URL:
   ```text
   https://github.com/rasulnz/SolixHA
   ```
   with type **Integration**.
3. Search for **SolixFlow** → **Install / Download** → **Restart Home Assistant**.

### Option B: Manual Installation
1. Copy `custom_components/solix_optimizer/` into your Home Assistant config directory at:
   ```text
   /config/custom_components/solix_optimizer/
   ```
2. Restart Home Assistant (**Settings → System → Restart**).

### Initial Configuration (UI Setup Wizard)
1. Go to **Settings → Devices & Services → Add Integration** → search **SolixFlow**.
2. **Step 1 (Meters & Tariff)**: Select your P1 power sensor, battery SoC & AC power sensor(s), and Nord Pool NL current price sensor (with `spot_formula` default). Enter your Energy Provider's buy/sell fees, Dutch *energiebelasting* (EB), 21% BTW, and *saldering* mode.
3. **Step 2 (Solar & Forecast)**: Select your live solar power sensor (`pv_coupling_mode = ac_coupled` if your roof inverter is on a separate circuit), plus Forecast.Solar / Solcast (or fallback `weather.*` entity + panel kWp).
4. **Step 3 (Battery, Guardrails & Habit Window)**: Set capacity (`7.0 kWh`), connection groups (`1` = 3,500 W max; `2` = 7,000 W max), max charge/discharge power (`3,000 W`), RTE (`0.88`), min/max SoC (`5–100%`), degradation cost (`€0.025/kWh`), and habit rolling window (`4 weeks` default).
5. **Step 4 (Control Mapping — Optional during Shadow Mode)**: Leave blank to run purely in Shadow Mode while building history, or map your battery's mode `select.*` and output `number.*` entities. **Shadow Mode starts ON by default.**

---

## Built-In Sidebar Dashboard

SolixFlow **automatically registers a dedicated 3-tab `SolixFlow` dashboard in your Home Assistant sidebar** (`/solix-optimizer`) built on a modular native Lovelace tabs architecture (`DASHBOARD_TABS`) — no manual YAML setup required:
- **Battery Plan** (`/solix-optimizer/plan`): Auto-resolves your exact entity IDs (even if assigned to an Area), auto-scales the power axis (`±4,500 W` for 1 group, `±8,000 W` for 2 groups, with `+1,000 W` headroom), shows the **Battery Plan / History** and **15-Minute Dynamic Electricity Prices** charts with a **7-Day Chart Day Browser**, plus a compact single-row **Quick Toggles** bar.
- **Past Days & Habits** (`/solix-optimizer/habits`): Browse past days (`Yesterday` .. `7 days ago`) with a focused **Battery History** chart and mutually exclusive retroactive exclusion toggles (**Exclude: Away**, **Exclude: No Cooking**, **Exclude: Home All Day**) to keep outlier days out of your 7-day habit baseline.
- **Euro Savings** (`/solix-optimizer/savings`): Dedicated interactive **Euro Savings Browser** (`Day / Week / Month / Year` with `Previous / Current / Next` navigation and permanent monthly rollups).
- Install **[ApexCharts Card](https://github.com/RomRider/apexcharts-card)** via Home Assistant Marketplace / Frontend for the interactive charts (falls back cleanly to a built-in Markdown schedule table until installed).

---

## Backup & Restore (SD-Card Safety)

- **Export**: Press `button.solixflow_export_habits_savings_backup` (writes `/config/solix_optimizer_backup.json`) **or** go to *Settings → Devices & Services → SolixFlow → ⋮ → Download Diagnostics* to download directly in your browser.
- **Restore**: Go to *Settings → Devices & Services → SolixFlow → Configure → Restore Backup* and upload your JSON (or Diagnostics) file directly in the UI — or run `solix_optimizer.restore_backup` in *Developer Tools → Actions*. Both your 7-day habit profiles and multi-period euro savings history resume immediately!

---

## Running Unit Tests Locally

```powershell
pip install -e ".[dev]"
pytest -v
ruff check custom_components tests
```
