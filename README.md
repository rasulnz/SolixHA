<p align="center">
  <img src="custom_components/solix_optimizer/brand/icon.png" alt="SolixFlow Logo" width="140" height="140" />
</p>

<h1 align="center">SolixFlow — Deterministic LP Battery Optimizer & 7-Day Habit Forecaster</h1>

A hardware-agnostic **Home Assistant Custom Integration** (installable via **Home Assistant Marketplace** or manually) for **any Home Assistant-connected home battery** (single or multi-unit setups) on dynamic electricity contracts (**Nord Pool**, ENTSO-E, EnergyZero/ANWB, Tibber, Zonneplan, or any dynamic Energy Provider) with PV solar integration.

## Screenshots

### Battery Plan, Dynamic Electricity Prices & Battery Mode Timeline
*Auto-registered sidebar dashboard showing live Current Status, 7-day chart navigation, split **Daily Totals** & **Projected Daily Totals**, compact single-row **Quick Toggles**, full **Solar (PV) / Battery Charge / Self-Consumption / Grid Export / Grid Consumption / Battery SoC (%)** chart, 15-minute Buy vs. Sell prices, and pixel-aligned **Battery Mode Timeline**.*

![SolixFlow Battery Plan, Dynamic Electricity Prices & Battery Mode Timeline](docs/images/dashboard-planner.png)

## Highlights

- **Pure-Python Exact Deterministic LP Optimizer (Zero C Dependencies)**: Solves 15-minute and 60-minute horizons (24–48h) to exact LP optimality in milliseconds — installs cleanly on **Raspberry Pi / Home Assistant OS (Alpine/`musl`)** with no `scipy`/`highspy` wheel issues.
- **Profitable Grid-Export Arbitrage**: Prioritizes upcoming household demand first, then actively sells surplus energy back to the grid (`discharge_export`) whenever the feed-in spread exceeds round-trip efficiency loss, cycle degradation, and optional extra profit margin.
- **4-Mode Supervisory Control & Smart Solar Charging**: Lets your battery's native fast local meter loop handle second-by-second variable appliances and pure solar-surplus charging (`self_consumption`), holds SoC (`idle`), AC-charges in cheap/negative slots (`charge`), and exports at peak spikes (`discharge_export`). Supports both single-select and dual-select (`Operating Mode` + `Grid Flow` + shared `Power Control`) battery hardware with strict sequential `blocking=True` dispatch.
- **Connection-Group Power Guardrails & Seamless 1 → 2+ Battery Scaling**: Separate configurable **Max Charge Power (W)** and **Max Discharge Power (W)** variables, bounded by `connection_groups × max_power_per_unit_w` (default `3,500 W` per 16A connection group; scales to `7,000 W` for 2 batteries on 2 separate connection groups with automatic per-unit splitting & clamping).
- **Hierarchical 7-Day-of-Week Habit Forecaster**: Learns individual 15-minute load curves for **Monday through Sunday** (7 × 96 slots) from your P1 meter while subtracting live & historical battery AC charge/discharge power and AC-coupled PV. Configurable rolling window (default **4 weeks / 28 days**).
- **Event & Vacation Toggles**: Built-in **No Cooking Tonight (Takeout / Uber Eats / Thuisbezorgd)** and **Away / Low Usage Today** switches auto-reset at midnight, **Home All Day (High Load)** boosts daytime (`08:00–22:00`) forecasted demand for heavy baking/laundry days (auto-resetting at midnight, or tomorrow midnight when toggled at/after `18:00` so cheap overnight charging buffers extra energy), and **Vacation Mode (Profit Arbitrage)** stays ON until manually cancelled (survives reboots), expects a low flat baseload across today & tomorrow, skips pointless low-wattage trickle discharges (< 300 W), collects solar/cheap power, and exports at profitable peaks — all mutually exclusive and pausing habit learning so your 7-day baseline stays clean.
- **Anti-Chatter Relay Protection & Planner-Only Cold Derating**: Bellman-guided anti-chatter smoothing eliminates unprofitable 15-minute mode blips (default `< €0.03`) while preserving high-value spikes. Optional outdoor LFP cold-weather derating applies strictly to the LP planner for realistic timing/capacity estimates while letting your battery's own hardware BMS ramp live power smoothly as cells warm up.
- **Multi-Period Euro Savings Tracker & Mark-to-Market Shadow P&L**: Persisted realized savings for **Today, This Week, This Month, This Year, and Lifetime Total (€)** plus **Mark-to-Market Shadow P&L** (values planned DC stored-energy changes at the LP's reference stored-energy value so start/end-of-day SoC drawdowns and third-party overnight charging never inflate daily `Shadow €` numbers, while cancelling out identically over a full cycle). Includes an interactive **Month / Year / Years** browser, 400-day daily retention, and automatic permanent `"YYYY-MM"` monthly rollups.
- **7-Day Persisted Chart History, Split Daily Totals & Battery Mode Timeline**: Browse **Tomorrow**, **Today**, **Yesterday**, and up to **7 days ago** directly in the sidebar dashboard, with split **Daily Totals** (actual so far) & **Projected Daily Totals** (full 24h) covering total **Solar (PV)**, **Battery Charge** (solar + grid), **Self-Consumption**, **Grid Export** (solar surplus + battery export), and **Grid Consumption**, plus a pixel-aligned **Battery Mode Timeline** (sensor-derived past modes + planned future modes). Combines SolixFlow's persisted 15-minute telemetry with automatic read-only Home Assistant Recorder backfill and bounded short-outage interpolation (up to 60 min). Forgot to flip a toggle? Retroactively mark any of the past 7 days as **Away**, **No Cooking**, or **Home All Day** right above that day's chart to exclude outlier days from your 7-day habit baseline.
- **Raspberry Pi SD-Card Wear Protection**: Uses `_unrecorded_attributes` across all large arrays, transient per-tick fields, and breakdown dicts so HA Recorder never writes them to SQLite; single-shot 3-hour deferred `.storage/` flushes + dirty-only shutdown flushes; RAM-only telemetry & UI navigation.
- **One-Click Backup & UI Restore**: Download your 7-day habit profiles + euro savings history via HA Diagnostics or `solix_optimizer.export_backup`, and restore directly in the Home Assistant UI (**Settings → Devices & Services → SolixFlow → Configure → Restore Backup**) or via `solix_optimizer.restore_backup`.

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

### Prerequisites & Recommended Home Assistant Integrations
SolixFlow has **zero external pip dependencies** (`"requirements": []`) and only requires HA Core's `recorder`. To feed it live market, solar, and meter data, install/configure:
- **Home Assistant `2024.6.0` or newer**
- **P1 Smart Meter & Home Battery entities** (SoC, AC charge/discharge power, optional mode/power controls)
- **Dynamic Electricity Prices (Required):**
  - **Recommended:** Home Assistant's built-in **Nord Pool** integration (*Settings → Devices & Services → Add Integration → Nord Pool*). Selecting its current price sensor lets SolixFlow automatically fetch **15-minute Today & Tomorrow prices** via Nord Pool's native `get_price_indices_for_date` / `get_prices_for_date` actions.
  - *Alternatives:* ENTSO-E, EnergyZero/ANWB, Tibber, Zonneplan, or any dynamic price sensor.
- **Solar Forecast & Live PV (Optional, recommended if you have solar panels):**
  - **Recommended:** Home Assistant's built-in **Forecast.Solar** integration — select any single Forecast.Solar sensor (e.g. `Estimated power production - now`) and SolixFlow automatically pulls the full **Today & Tomorrow hourly curve** via Forecast.Solar's cached Energy platform (`async_get_solar_forecast`, 0 extra API calls) or `forecast_solar.get_forecast`.
  - **Automatic Outage Fallback:** Configure **Weather-Based Solar Fallback** (`weather.*` hourly forecast + your array's `kWp`, tilt, azimuth) so SolixFlow automatically keeps generating Today & Tomorrow solar curves even if Forecast.Solar has an outage.
  - *Alternatives:* **Solcast** (`detailedHourly` attribute) and any live PV inverter sensor (e.g. SolarEdge, Enphase, Growatt, Shelly EM, HomeWizard kWh meter, or [SolarEdge Lite](https://github.com/rasulnz/SolarEdgeLiteHa)).
- **Dashboard Charts (Optional, recommended):** **ApexCharts Card** installed via Home Assistant Marketplace / Frontend for the interactive 24h charts & Battery Mode Timeline.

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
> **Full field-by-field guide:** See **[CONFIGURATION.md](CONFIGURATION.md)** for detailed explanations and recommended values for every setting.

1. Go to **Settings → Devices & Services → Add Integration** → search **SolixFlow**.
2. **Step 1 of 3 (Smart Meter & Battery Sensors)**: Select your P1 Net Power sensor, Battery SoC sensor(s), and separate Charging/Discharging Power sensors (or expand *Alternative Sensor Layouts* for a single signed battery sensor / split P1).
3. **Step 2 of 3 (Dynamic Electricity Prices & Solar)**: Select your Nord Pool / dynamic provider price sensor (pre-filled with NL 2027 taxes & fees), plus optional live Solar Power & Solar Forecast sensors.
4. **Step 3 of 3 (Battery Size & Power Guardrails)**: Set capacity (`7.0 kWh`), connection groups (`1` = 3,500 W max; `2` = 7,000 W max), max charge/discharge power (`3,000 W`), min SoC (`5%`), and grid export toggle. **Shadow Mode starts ON by default.**
5. **Reconfigure anytime (`Configure`)**: Opens a direct **7-item Settings menu** (*Meters*, *Prices & Taxes*, *Solar*, *Battery & Economics*, *Live Battery Control*, *Habits & Toggles*, *Restore Backup*) — edit as many sections as you like and click **`✅ Save & Apply Changes`** once at the end.

---

## Built-In Sidebar Dashboard

SolixFlow **automatically registers a dedicated 2-tab `SolixFlow` dashboard in your Home Assistant sidebar** (`/solix-optimizer`) built on a modular native Lovelace tabs architecture (`DASHBOARD_TABS`) — no manual YAML setup required:
- **Battery Plan** (`/solix-optimizer/plan`): Auto-resolves your exact entity IDs, auto-scales the power axis, shows live **Current Status**, **7-Day Chart Day Browser**, split **Daily Totals / Projected Daily Totals (kWh)**, compact single-row **Quick Toggles** right above **Today's Battery Plan**, **15-Minute Dynamic Electricity Prices**, and the pixel-aligned **Battery Mode Timeline** (plus retroactive outlier exclusion toggles on past days).
- **Euro Savings** (`/solix-optimizer/savings`): Dedicated interactive **Euro Savings Browser** (`Month / Year / Years` with single-row `Previous / Current / Next` navigation and permanent monthly rollups).
- Install **[ApexCharts Card](https://github.com/RomRider/apexcharts-card)** via Home Assistant Marketplace / Frontend for the interactive charts (falls back cleanly to a built-in Markdown schedule table until installed).

---

## Backup & Restore (SD-Card Safety)

- **Export**: Go to *Settings → Devices & Services → SolixFlow → ⋮ → Download Diagnostics* to download directly in your browser (or run `solix_optimizer.export_backup` in *Developer Tools → Actions* to write `/config/solix_optimizer_backup.json`).
- **Restore**: Go to *Settings → Devices & Services → SolixFlow → Configure → 7. Restore Habits & Savings Backup* and upload your JSON (or Diagnostics) file directly in the UI — or run `solix_optimizer.restore_backup` in *Developer Tools → Actions*. Both your 7-day habit profiles and multi-period euro savings history resume immediately!
- **Automatic Reinstall Recovery**: Reinstalling SolixFlow with a new config entry automatically recovers your newest prior `.storage/` habit, savings, and 7-day chart history files before falling back to Recorder backfill.

---

## Running Unit Tests Locally

```powershell
pip install -e ".[dev]"
pytest -v
ruff check custom_components tests
```
