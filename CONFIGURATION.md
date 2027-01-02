# SolixFlow — Complete Configuration Guide

This guide explains **every field** in SolixFlow's setup wizard and **Configure** menu, what it does, and recommended values for Dutch/European dynamic electricity contracts.

> **Safe by Default:** SolixFlow always starts in **Shadow Mode (Dry-Run)** — it observes your meters, learns your 7-day household habits, and computes optimal battery plans **without sending any commands to your battery** until you explicitly verify the charts and turn Shadow Mode OFF.

---

## Quick Overview: Setup vs. Configure

- **Initial Setup (*Add Integration*):** A guided **3-step wizard** asking only for the essentials:
  1. **Step 1 of 3:** Smart Meter & Battery Sensors
  2. **Step 2 of 3:** Dynamic Electricity Prices & Solar
  3. **Step 3 of 3:** Battery Size & Power Guardrails
- **Reconfigure (*Settings → Devices & Services → SolixFlow → Configure*):** A direct **7-item menu** where you can edit any category, return to the menu automatically after each section (tracking what you updated), and click **`✅ Save & Apply Changes`** once at the end to reload cleanly.

---

## 1. Smart Meter & Battery Sensors

SolixFlow reconstructs your **true gross household demand** by stripping out battery charging/discharging and AC-coupled solar from your P1 smart meter:

$$P_{\text{load}} = \max(0,\; P_{\text{P1,net}} + P_{\text{PV,AC}} - P_{\text{batt,AC}})$$

### Main Fields

| Field | Required? | What it is & How to set it |
| :--- | :---: | :--- |
| **P1 Meter Net Grid Power Sensor** | Yes* | Your smart meter's net power sensor in `W` or `kW` (positive = importing from grid, negative = exporting). *(\*If your meter only provides separate Import and Export sensors, leave this blank and fill in **Alternative Sensor Layouts** below.)* |
| **Battery State of Charge (SoC) Sensor(s)** | Yes | Battery charge level (`%`). Select multiple sensors if you run 2+ battery units; SolixFlow averages them automatically. |
| **Battery Charging Power Sensor(s)** | Recommended | Positive-only Charging Power (`W`). Use this if your battery integration provides separate **Charging Power** and **Discharging Power** sensors (e.g., Anker SOLIX Official). |
| **Battery Discharging Power Sensor(s)** | Recommended | Positive-only Discharging Power (`W`). Pair with **Battery Charging Power** above. |
| **Battery Temperature Sensor** | Optional | Internal battery cell temperature (`°C` or `°F`). Recommended for outdoor batteries so winter schedules account for LFP cold-weather charging limits. |

### Collapsed: Alternative Sensor Layouts

Only expand this section if your hardware uses one of these layouts:

| Field | What it is & How to set it |
| :--- | :--- |
| **Battery AC Power Sensor(s) (Single Signed +/- W)** | Use **only** if your battery exposes one combined AC power sensor instead of separate Charge/Discharge sensors (`+W` = charging, `-W` = discharging). |
| **Invert Signed Battery Power Sign** | Turn **ON** only if your single signed battery sensor reports **negative** Watts while charging. |
| **P1 Grid Import Power Sensor** | Positive-only grid import sensor (used only if **P1 Net Grid Power** is blank). |
| **P1 Grid Export Power Sensor** | Positive-only grid export sensor (used only if **P1 Net Grid Power** is blank). |

---

## 2. Electricity Prices, Fees & Taxes

Turns your electricity price sensor into exact all-in **Buy** and **Sell / Feed-In** prices (`€/kWh`) for every 15-minute interval.

| Field | Default (NL 2027) | What it is & How to set it |
| :--- | :---: | :--- |
| **Electricity Price Sensor** | *(Required)* | **Recommended:** Home Assistant's built-in **Nord Pool** integration (`sensor.nord_pool_*_current_price`) — SolixFlow detects Nord Pool automatically and calls its native `get_price_indices_for_date` / `get_prices_for_date` actions to fetch full **15-minute Today & Tomorrow prices**. Also works with any dynamic provider sensor (Tibber, ENTSO-E, EnergyZero/ANWB, Zonneplan). |
| **Pricing Calculation Mode** | `spot_formula` | **`spot_formula`**: Use for raw wholesale Nord Pool sensors — SolixFlow adds Energy Tax (EB), provider fees, and VAT automatically.<br>**`buy_all_in_derived_sell`**: Use if your buy sensor is already all-in (incl. EB, fees, VAT) and you want SolixFlow to derive the sell price.<br>**`separate_buy_sell`**: Use if your provider gives both a Buy sensor and a dedicated Sell sensor (configure below). |
| **VAT / BTW Rate** | `0.21` | Decimal tax rate (`0.21` = 21% Dutch BTW). |
| **Energy Tax (EB) ex VAT (€/kWh)** | `0.08802` | Statutory government electricity tax excluding VAT. |
| **Provider Buy Surcharge ex VAT (€/kWh)** | `0.015` | Your energy provider's purchasing markup per kWh, excluding VAT. |
| **Provider Feed-In Fee ex VAT (€/kWh)** | `0.0105` | Feed-in fee deducted by your provider on exported kWh, excluding VAT. |
| **Apply VAT (BTW) to Feed-In Price** | `OFF` | Keep OFF for post-saldering (2027+) residential contracts where feed-in is paid ex-BTW; turn ON only if your provider credits VAT on exported energy. |
| **Saldering Enabled** | `OFF` | Turn **ON** if net metering (*saldering*) refunds Energy Tax on exported kWh. Keep **OFF** for post-saldering / non-net-metered feed-in contracts. |

### Collapsed: Separate Feed-In / Sell Price Sensor (Optional)

| Field | What it is & How to set it |
| :--- | :--- |
| **Separate Feed-In / Sell Price Sensor** | Dedicated feed-in price entity (only used when **Pricing Calculation Mode** is `separate_buy_sell`). |
| **Sell Sensor Excludes VAT** | Turn ON if the separate sell sensor reports prices without VAT. |
| **Extra Feed-In Fee Deduction (€/kWh)** | Optional extra fee deducted from the separate sell sensor. |

---

## 3. Solar Panels & Forecast

Leave all solar fields blank if you do not have solar panels.

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Live Solar (PV) Power Sensor** | *(Optional)* | Live solar inverter output (`W` or `kW`, e.g. SolarEdge, Enphase, Growatt, HomeWizard kWh meter, or [SolarEdge Lite](https://github.com/rasulnz/SolarEdgeLiteHa)). Ensures SolixFlow separates behind-the-meter solar from true household demand and enables live solar nowcasting. |
| **Solar Forecast Sensor** | *(Optional)* | **Recommended:** Home Assistant's built-in **Forecast.Solar** integration — pick any single sensor (e.g. `Estimated power production - now`) and SolixFlow automatically pulls the full **Today & Tomorrow hourly curve** via Forecast.Solar's cached Energy platform (0 extra API calls) or `forecast_solar.get_forecast`. Also supports **Solcast** (`detailedHourly`). If Forecast.Solar has an outage, SolixFlow automatically falls back to **Weather-Based Solar Fallback** below. |
| **Solar / Battery Coupling Topology** | `ac_coupled` | **`ac_coupled`**: Roof inverter is on a separate AC circuit (most common).<br>**`dc_coupled_in_battery`**: Solar panels plug directly into the battery's DC inputs (prevents double-counting solar in the P1 balance). |

### Collapsed: Weather-Based Solar Fallback (Optional)

If you don't have Forecast.Solar / Solcast — **or if Forecast.Solar goes offline/stale during maintenance** — SolixFlow automatically falls back to your Home Assistant `weather.*` hourly cloud-cover forecast using your roof geometry:

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Weather Entity (Hourly Forecast)** | *(Optional)* | Any HA `weather.*` entity (e.g. `weather.forecast_home`). |
| **Solar Array Peak Power (kWp)** | `0.0` | Total installed PV capacity in kWp (e.g. `4.4`). **Must be `> 0`** for the weather fallback to estimate Watts. |
| **Roof / Panel Tilt (°)** | `35` | Panel tilt angle from horizontal (`0°` = flat roof, `35°` = typical pitched roof). |
| **Panel Compass Azimuth (°)** | `180` | Direction panels face (`90°` = East, `180°` = South, `270°` = West). |

### Collapsed: Smart Feed-In (Slim Terugleveren)

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Enable Smart Feed-In (Slim Terugleveren)** | `OFF` | Turn **ON** if your dynamic provider automatically curtails your solar inverter during zero/negative bare market prices. Prevents depressed `0 W` live PV readings during curtailed slots from dragging down upcoming positive-price solar forecasts. |

---

## 4. Battery Capacity, Power & Economics

### Main Fields

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Total Battery Capacity (kWh)** | `7.0` | Total usable energy across all connected battery units. |
| **Independent 16A AC Connection Groups** | `1` | Hard electrical guardrail: `1` group = **3,500 W** max; `2` batteries on 2 independent 16A circuits = **7,000 W** max (split evenly and clamped per unit). |
| **Max AC Charge Power (W)** | `3000` | Maximum AC charging power (cannot exceed `connection_groups × max_power_per_unit_w`). |
| **Max AC Discharge Power (W)** | `3000` | Maximum AC discharging/export power (cannot exceed `connection_groups × max_power_per_unit_w`). |
| **Minimum Reserve SoC (%)** | `5` | Floor below which SolixFlow will not plan discharge (also synced to **Discharge Limit** in Live Mode). |
| **Allow Profitable Grid Export (Arbitrage)** | `ON` | Allows selling stored energy back to the grid during high-price peaks when profit beats efficiency loss + wear cost. |

### Collapsed: Cycling Economics & Anti-Chatter

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Max Power per 16A Unit (W)** | `3500` | Hard per-unit electrical safety ceiling (16A circuit). |
| **AC-AC Round-Trip Efficiency** | `0.88` | Measured AC-in to AC-out efficiency (`0.85–0.88` for modern AC-coupled LFP units). |
| **Maximum Charge SoC (%)** | `100` | Upper SoC target planned by the optimizer. |
| **Battery Wear / Degradation Cost (€/kWh per leg)** | `0.025` | Wear cost per kWh charged and per kWh discharged (`€0.025` per leg = `€0.05/kWh` round-trip, realistic for 6,000-cycle LFP). |
| **Extra Profit Margin Hurdle (€/kWh)** | `0.0` | Optional extra profit buffer on top of efficiency loss and wear cost. |
| **Anti-Chatter Min Switch Gain (€)** | `0.03` | Suppresses isolated 15-minute mode blips worth less than this amount (prevents unnecessary relay/cloud switching while preserving high-value spikes). |

### Collapsed: Cold-Weather LFP Planner Derating (Outdoor Batteries)

> **Important:** Cold-weather derating applies **strictly to the LP planner** for realistic winter timing/capacity estimates. Live full-speed charge/discharge commands still send your normal ceiling so your battery's own hardware BMS ramps safely in real time as self-heating warms the cells.

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Derating Start Temperature (°C)** | `15` | Cell temperature below which LFP cold derating begins. |
| **Charge Speed Factor at 5°C** | `0.50` | Expected fraction of max charge speed at 5°C (`0.50` = 50%). |
| **Charge Speed Factor at 0°C** | `0.25` | Expected fraction of max charge speed at 0°C (`0.25` = 25%). |
| **Discharge Speed Factor at 0°C** | `0.80` | Expected fraction of max discharge speed at 0°C (`0.80` = 80%). |
| **Usable Capacity Factor at 0°C** | `0.88` | Expected fraction of usable kWh capacity at 0°C (`0.88` = 88%). |

---

## 5. Live Battery Control (Shadow / Live Mode)

Keep **Shadow / Dry-Run Mode** `ON` until you have verified your charts and pricing. When ready for automated control, map your battery's entities here and turn Shadow Mode `OFF`.

### How Shadow Mode Savings (`Shadow €`) Are Calculated
- In **Shadow Mode**, SolixFlow simulates what it *would* have earned on each 15-minute slot using **Mark-to-Market standalone daily P&L**:
  $$\text{Shadow Slot P\&L} = (\text{baseline\_cost} - \text{slot\_cost}) + \Delta E_{\text{dc}} \times \max(0, P_{\text{term}} - c_{\text{deg}}) \times \eta_d$$
- Valuing the planned DC stored-energy change ($\Delta E_{\text{dc}}$) at the LP's reference energy value prevents start/end-of-day SoC drawdowns (e.g. starting at 50% and ending at 30%) or third-party overnight battery charging from artificially inflating `Shadow €`, while cancelling out to `€0.00` across any complete charge + discharge cycle.
- Meanwhile, **`Net €`** always measures your **actual realized P1 + battery cash-flow savings** (net of battery wear), and past intervals on the **Battery Mode Timeline** always reflect what your battery **actually did** according to your live sensors.

### Built-in Live Control Safety
- Enforces **5-minute mode-switch cooldown** and **50 W deadband** to prevent cloud API spam.
- Dispatches in strict hardware-safe order: **1) Operating Mode → 2) Grid Flow → 3) Power Control (W) → 4) Reserve SoC (%)**.
- **Smart Solar-Surplus Charging:** Pure solar-only charging slots (`0 W` planned grid charge) automatically use **`Self-Consumption Mode`** so your battery's 1-second local meter loop soaks up 100% of excess sunshine and never accidentally buys grid power when a cloud passes.
- Automatically **pauses live control** if you manually change your battery's mode in your vendor's app.

### 1. Battery Control Entities

| Field | What it is & How to set it |
| :--- | :--- |
| **Operating Mode Select Entity(s)** | Main `select.*` entity that switches battery operating modes (e.g., `select.operating_mode`). |
| **Grid Flow / Direction Select Entity(s) (Optional)** | Secondary `select.*` entity for batteries that use one external-control mode plus a separate direction selector (e.g., `select.grid_flow`). Leave blank if your battery has distinct modes for Charge and Export in a single `select.*`. |
| **Discharge / Output Power Control Entity(s) (W)** | `number.*` entity in Watts for Grid Export and Idle (`0 W`). |
| **Charge Power Control Entity(s) (W)** | `number.*` entity in Watts for AC Grid Charging (can be the exact same shared **Power Control** entity). |
| **Discharge Limit / Reserve SoC Entity(s) (%)** | `number.*` entity for the hardware minimum SoC floor (e.g., `number.discharge_limit`). |

### 2. Mode & Flow Option Names

> **Tip:** Select your entities in section 1, click **Submit** (returns to menu), then reopen **5. Live Battery Control** — the option dropdowns below will auto-populate with your battery's live option strings!

#### Example Mapping (Dual-Select Hardware, e.g. Anker SOLIX Official)

| SolixFlow Field | Exact Option String |
| :--- | :--- |
| **Mode: Self-Consumption** | `Self-Consumption Mode` |
| **Mode: Idle / Hold SoC (0 W)** | `Third-Party Controlled` |
| **Mode: AC Grid Charging** | `Third-Party Controlled` |
| **Mode: Grid Export / Sell** | `Third-Party Controlled` |
| **Grid Flow: Charge from Grid** | `Grid-to-Battery Charge Power` |
| **Grid Flow: Discharge / Export to Grid** | `On-Grid Port Output Power` |
| **Grid Flow: Idle / Standby** | *(leave blank — SolixFlow sets `Power Control = 0 W`)* |

---

## 6. Habits & Quick Toggle Tuning

SolixFlow learns your household load per weekday (`Monday..Sunday × 96` quarter-hour slots). All Quick Toggles are **mutually exclusive** and automatically pause habit learning while active so unusual days never corrupt your 7-day baseline.

| Field | Default | What it is & How to set it |
| :--- | :---: | :--- |
| **Habit Learning Window (weeks)** | `4` | Rolling EWMA memory per weekday (`4` weeks = 28 days — balances weekly noise smoothing with Dutch seasonal shifts). |
| **'No Cooking Tonight' Start / End Hour** | `17` – `19` | Local start and end hours of your typical evening cooking window (e.g. `17:00–19:00`). |
| **'No Cooking Tonight' Load Reduction (W)** | `650` | Watts subtracted during the cooking window when toggled ON (never drops below your baseload floor). |
| **'Away Today' Load Scale Factor** | `0.45` | Multiplier applied to normal load when away (`0.45` = 45% of normal, floored at your baseload). |
| **'Home All Day' Daytime Scale Factor** | `2.0` | Daytime (`08:00–22:00`) multiplier for high-load days like laundry/baking (`2.0` = 200%). If turned ON at/after `18:00`, automatically covers **Tomorrow** too so overnight charging buffers extra energy. |
| **'Vacation Mode' Flat Baseload (W)** | `250` | Expected flat standby load (W) while on vacation (fridge, router, cameras). Stays ON across days & reboots until manually cancelled. |
| **'Vacation Mode' Min Useful Discharge (W)** | `300` | In Vacation Mode, skips inefficient low-wattage trickle discharge below this threshold and focuses on profitable peak export arbitrage. |

---

## 7. Restore Habits & Savings Backup

- **Export anytime:** Open *Settings → Devices & Services → SolixFlow → ⋮ → Download Diagnostics* (or run `solix_optimizer.export_backup` in *Developer Tools → Actions*).
- **Restore in UI:** Open **7. Restore Habits & Savings Backup**, upload your `.json` file, and click **Submit**. Your 7-day habit baseline and multi-period Euro Savings history are restored immediately and you return to the Settings menu.
- **Changed your mind?** Turn ON **"Go back to menu without restoring"** at the top of the form and click **Submit** to return to the Settings menu without losing any unsaved edits.
- **Reinstall Auto-Recovery:** Even if you delete and re-add SolixFlow without uploading a backup, SolixFlow automatically recovers your newest prior `.storage/` habit, savings, and 7-day chart history files on first startup.
