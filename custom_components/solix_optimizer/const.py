"""Constants and defaults for the SolixFlow integration."""

from __future__ import annotations

DOMAIN = "solix_optimizer"
PLATFORMS: tuple[str, ...] = ("sensor", "switch", "number", "select")

# Storage keys (saved under /config/.storage/ via HA Store with deferred 3h writes for SD safety)
STORAGE_VERSION = 1
STORAGE_KEY_HABITS = f"{DOMAIN}_habits"
STORAGE_KEY_SAVINGS = f"{DOMAIN}_savings"
STORAGE_KEY_CHART_HISTORY = f"{DOMAIN}_chart_history"
STORAGE_SAVE_DELAY_SECONDS = 10800  # 3 hours — minimizes Raspberry Pi SD card flash writes
CHART_HISTORY_RETENTION_DAYS = 7  # Keep up to 7 past days (~150 KB JSON, ~1.2 MB/day SD writes)
CHART_HISTORY_BACKFILL_VERSION = 2  # Bump when chart backfill coverage improves (e.g. state-history fallback)
MAX_GAP_INTERPOLATION_SLOTS = 4  # Interpolate short HA outages up to 60 min (4 x 15-min slots)

# Backup schema
BACKUP_SCHEMA_VERSION = 1
DEFAULT_BACKUP_FILENAME = "solix_optimizer_backup.json"

# Sampling & optimization cadence
TELEMETRY_SAMPLE_INTERVAL_SECONDS = 60  # In-RAM 60s sampling for accurate 15-min averages
RECONSTRUCTED_LOAD_PUBLISH_MIN_DELTA_W = 25.0  # Avoid HA Recorder state spam on tiny noise
RECONSTRUCTED_LOAD_PUBLISH_INTERVAL_SECONDS = 300  # Publish at most every 5 min if changed
DEFAULT_SLOT_MINUTES = 15
SLOTS_PER_DAY_15M = 96

# ---------------------------------------------------------------------------
# Home Battery Hardware Defaults & Connection-Group Guardrails
# ---------------------------------------------------------------------------
DEFAULT_CAPACITY_KWH = 7.0
DEFAULT_CONNECTION_GROUPS = 1
MIN_CONNECTION_GROUPS = 1
MAX_CONNECTION_GROUPS = 6

# Standard 16A AC circuit allows up to 3,500 W per independent connection group.
# With 2 separate batteries on 2 separate connection groups, the guardrail scales to 7,000 W.
DEFAULT_MAX_POWER_PER_UNIT_W = 3500.0
DEFAULT_MAX_CHARGE_POWER_W = 3000.0
DEFAULT_MAX_DISCHARGE_POWER_W = 3000.0

DEFAULT_ROUND_TRIP_EFFICIENCY = 0.88  # AC-AC round-trip efficiency (eta_c = eta_d = sqrt(0.88))
DEFAULT_MIN_SOC_PCT = 5.0
DEFAULT_MAX_SOC_PCT = 100.0
DEFAULT_DEGRADATION_COST_EUR_KWH = 0.025  # €0.025/kWh per leg (€0.05/kWh round-trip for 6k-cycle LFP)
DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH = 0.0
DEFAULT_MIN_SWITCH_GAIN_EUR = 0.03  # Suppress 15-min relay/mode blips worth < 3 cents

# ---------------------------------------------------------------------------
# Rolling Habit Forecaster Defaults
# ---------------------------------------------------------------------------
# Why 4 weeks (28 days) by default?
# At habit_window_weeks = 4, the per-day-of-week EWMA decay factor alpha is ~0.20:
# ~60% of the forecast weight comes from the most recent 4 occurrences of each weekday
# (28 days) and ~85% from the last 8 weeks. This is the seasonal sweet spot in the
# Netherlands: long enough to smooth out noisy weeks while still adapting smoothly to
# seasonal shifts (dark winter evenings/heating vs. bright summer evenings).
DEFAULT_HABIT_WINDOW_WEEKS = 4
MIN_HABIT_WINDOW_WEEKS = 2
MAX_HABIT_WINDOW_WEEKS = 12
DEFAULT_BOOTSTRAP_DAYS = 28
DEFAULT_HISTORY_FALLBACK_DAYS = 14  # Bounded raw Recorder state-history fallback if LTS missing
MIN_HABIT_BOOTSTRAP_OBSERVATIONS = SLOTS_PER_DAY_15M * 7  # < 1 full week triggers startup backfill
DEFAULT_OUTLIER_SIGMA_K = 2.5
DEFAULT_SHRINKAGE_N0 = 2.0
DEFAULT_NOWCAST_WEIGHT_0 = 0.60
DEFAULT_NOWCAST_TAU_HOURS = 1.0
DEFAULT_FALLBACK_LOAD_W = 450.0

# Daily one-shot event toggle defaults (auto-reset at local midnight)
DEFAULT_NO_COOKING_START_HOUR = 17
DEFAULT_NO_COOKING_END_HOUR = 19
DEFAULT_NO_COOKING_REDUCTION_W = 650.0  # 650 W x 2 h = 1.3 kWh evening cooking reduction
DEFAULT_AWAY_SCALE_FACTOR = 0.45  # Scale forecasted load to 45% (floored at baseload) when away
DEFAULT_HOME_ALL_DAY_START_HOUR = 8
DEFAULT_HOME_ALL_DAY_END_HOUR = 22
DEFAULT_HOME_ALL_DAY_SCALE_FACTOR = 2.0  # Scale daytime (08:00-22:00) load to 200% on busy days
DEFAULT_HOME_ALL_DAY_EVENING_CUTOFF_HOUR = 18  # Toggling >= 18:00 covers Today & Tomorrow

# Persistent Vacation Mode defaults (stays ON until manually cancelled)
DEFAULT_VACATION_BASELOAD_W = 250.0  # Flat standby baseload (fridge, router, HA Pi, cameras)
DEFAULT_VACATION_MIN_DISCHARGE_W = 300.0  # Skip <300W trickle discharge to avoid wear/low-load loss

# Outdoor LFP Cold-Weather Derating Defaults (LFP BMS + self-heating envelope; adjustable in Step 3)
DEFAULT_COLD_DERATING_START_C = 15.0  # Temperature (°C) below which BMS throttling/heating starts
DEFAULT_COLD_CHARGE_FACTOR_5C = 0.50  # Max charge speed multiplier at 5°C (50%)
DEFAULT_COLD_CHARGE_FACTOR_0C = 0.25  # Max charge speed multiplier at 0°C (25%, with self-heating film)
DEFAULT_COLD_DISCHARGE_FACTOR_0C = 0.80  # Max discharge speed multiplier at 0°C (80%, LFP tolerates cold discharge)
DEFAULT_COLD_CAPACITY_FACTOR_0C = 0.88  # Usable LFP capacity multiplier at 0°C (88% of 25°C nominal)

# ---------------------------------------------------------------------------
# Dynamic Tariff & Energy Provider / Dutch Tax Defaults
# ---------------------------------------------------------------------------
PRICING_MODE_SEPARATE_ALL_IN = "separate_all_in"
PRICING_MODE_BUY_ALL_IN_DERIVED_SELL = "buy_all_in_derived_sell"
PRICING_MODE_SPOT_FORMULA = "spot_formula"
PRICING_MODES = (
    PRICING_MODE_SPOT_FORMULA,
    PRICING_MODE_BUY_ALL_IN_DERIVED_SELL,
    PRICING_MODE_SEPARATE_ALL_IN,
)

DEFAULT_VAT_RATE = 0.21  # 21% Dutch BTW
DEFAULT_ENERGY_TAX_EX_VAT = 0.08802  # 2027 Dutch energiebelasting Schijf 1 (ex BTW), user-editable annually
DEFAULT_BUY_FEE_EX_VAT = 0.015  # Typical Energy Provider purchase fee (ex BTW)
DEFAULT_SELL_FEE_EX_VAT = 0.0105  # Typical Energy Provider feed-in fee (ex BTW)
DEFAULT_APPLY_VAT_TO_SELL = False  # Post-saldering 2027 residential feed-in is ex-BTW
DEFAULT_SALDERING_ENABLED = False  # Dutch salderingsregeling ends Jan 1, 2027

# PV Coupling Modes
PV_COUPLING_AC = "ac_coupled"
PV_COUPLING_DC_BATTERY = "dc_coupled_in_battery"
PV_COUPLING_MODES = (PV_COUPLING_AC, PV_COUPLING_DC_BATTERY)

# Operating Actions (4 Supervisory Modes)
ACTION_CHARGE = "charge"
ACTION_SELF_CONSUMPTION = "self_consumption"
ACTION_DISCHARGE_EXPORT = "discharge_export"
ACTION_IDLE = "idle"

# Controller Guardrails & Hysteresis
DEFAULT_CONTROLLER_COOLDOWN_SECONDS = 180  # 3 min minimum between mode switches
DEFAULT_WATTAGE_DEADBAND_W = 100.0
DEFAULT_OVERRIDE_PAUSE_MINUTES = 60

# ---------------------------------------------------------------------------
# Config Entry & Options Keys
# ---------------------------------------------------------------------------
CONF_P1_NET_POWER_ENTITY = "p1_net_power_entity"
CONF_P1_IMPORT_POWER_ENTITY = "p1_import_power_entity"
CONF_P1_EXPORT_POWER_ENTITY = "p1_export_power_entity"

CONF_BATTERY_SOC_ENTITIES = "battery_soc_entities"
CONF_BATTERY_POWER_ENTITIES = "battery_power_entities"
CONF_BATTERY_CHARGE_POWER_ENTITIES = "battery_charge_power_entities"
CONF_BATTERY_DISCHARGE_POWER_ENTITIES = "battery_discharge_power_entities"
CONF_BATTERY_TEMPERATURE_ENTITY = "battery_temperature_entity"
CONF_INVERT_BATTERY_POWER_SIGN = "invert_battery_power_sign"

CONF_PRICE_BUY_ENTITY = "price_buy_entity"
CONF_PRICE_SELL_ENTITY = "price_sell_entity"
CONF_PRICING_MODE = "pricing_mode"
CONF_VAT_RATE = "vat_rate"
CONF_ENERGY_TAX_EX_VAT = "energy_tax_ex_vat"
CONF_BUY_FEE_EX_VAT = "buy_fee_ex_vat"
CONF_SELL_FEE_EX_VAT = "sell_fee_ex_vat"
CONF_APPLY_VAT_TO_SELL = "apply_vat_to_sell"
CONF_SALDERING_ENABLED = "saldering_enabled"
CONF_SELL_SENSOR_IS_EX_VAT = "sell_sensor_is_ex_vat"
CONF_SELL_SENSOR_EXTRA_FEE = "sell_sensor_extra_fee"

CONF_PV_POWER_ENTITY = "pv_power_entity"
CONF_PV_COUPLING_MODE = "pv_coupling_mode"
CONF_SOLAR_FORECAST_ENTITY = "solar_forecast_entity"
CONF_WEATHER_FALLBACK_ENTITY = "weather_fallback_entity"
CONF_PV_PEAK_KWP = "pv_peak_kwp"
CONF_PV_TILT_DEG = "pv_tilt_deg"
CONF_PV_AZIMUTH_DEG = "pv_azimuth_deg"
CONF_SMART_FEED_IN_ENABLED = "smart_feed_in_enabled"

DEFAULT_PV_TILT_DEG = 35.0  # Typical Dutch pitched roof tilt
DEFAULT_PV_AZIMUTH_DEG = 180.0  # 180° = due South (90° = East, 270° = West)
DEFAULT_SMART_FEED_IN_ENABLED = False

# Smart Feed-In (Slim Terugleveren) reactive curtailment detection thresholds
CURTAILMENT_MIN_EXPECTED_SOLAR_W = 300.0
CURTAILMENT_MAX_ACTUAL_RATIO = 0.15
CURTAILMENT_MIN_ACTUAL_FLOOR_W = 50.0

CONF_CAPACITY_KWH = "capacity_kwh"
CONF_CONNECTION_GROUPS = "connection_groups"
CONF_MAX_POWER_PER_UNIT_W = "max_power_per_unit_w"
CONF_MAX_CHARGE_POWER_W = "max_charge_power_w"
CONF_MAX_DISCHARGE_POWER_W = "max_discharge_power_w"
CONF_ROUND_TRIP_EFFICIENCY = "round_trip_efficiency"
CONF_MIN_SOC_PCT = "min_soc_pct"
CONF_MAX_SOC_PCT = "max_soc_pct"
CONF_DEGRADATION_COST = "degradation_cost_eur_kwh"
CONF_MIN_PROFIT_MARGIN = "min_profit_margin_eur_kwh"
CONF_MIN_SWITCH_GAIN_EUR = "min_switch_gain_eur"
CONF_HABIT_WINDOW_WEEKS = "habit_window_weeks"

CONF_NO_COOKING_START_HOUR = "no_cooking_start_hour"
CONF_NO_COOKING_END_HOUR = "no_cooking_end_hour"
CONF_NO_COOKING_REDUCTION_W = "no_cooking_reduction_w"
CONF_AWAY_SCALE_FACTOR = "away_scale_factor"
CONF_HOME_ALL_DAY_SCALE_FACTOR = "home_all_day_scale_factor"
CONF_VACATION_BASELOAD_W = "vacation_baseload_w"
CONF_VACATION_MIN_DISCHARGE_W = "vacation_min_discharge_w"
CONF_COLD_DERATING_START_C = "cold_derating_start_c"
CONF_COLD_CHARGE_FACTOR_5C = "cold_charge_factor_5c"
CONF_COLD_CHARGE_FACTOR_0C = "cold_charge_factor_0c"
CONF_COLD_DISCHARGE_FACTOR_0C = "cold_discharge_factor_0c"
CONF_COLD_CAPACITY_FACTOR_0C = "cold_capacity_factor_0c"
CONF_CUSTOM_LOAD_MODIFIERS = "custom_load_modifiers"

CONF_BATTERY_MODE_SELECT_ENTITIES = "battery_mode_select_entities"
CONF_BATTERY_FLOW_SELECT_ENTITIES = "battery_flow_select_entities"
CONF_BATTERY_DISCHARGE_NUMBER_ENTITIES = "battery_discharge_number_entities"
CONF_BATTERY_CHARGE_NUMBER_ENTITIES = "battery_charge_number_entities"
CONF_BATTERY_RESERVE_SOC_ENTITIES = "battery_reserve_soc_entities"

CONF_MODE_SELF_CONSUMPTION = "mode_self_consumption"
CONF_MODE_IDLE = "mode_idle"
CONF_MODE_CHARGE = "mode_charge"
CONF_MODE_DISCHARGE_EXPORT = "mode_discharge_export"

CONF_FLOW_CHARGE = "flow_charge"
CONF_FLOW_DISCHARGE = "flow_discharge"
CONF_FLOW_IDLE = "flow_idle"

CONF_SHADOW_MODE = "shadow_mode"
CONF_ALLOW_GRID_EXPORT = "allow_grid_export"

# Services
SERVICE_REOPTIMIZE = "reoptimize"
SERVICE_BOOTSTRAP_HABITS = "bootstrap_habits"
SERVICE_EXPORT_BACKUP = "export_backup"
SERVICE_RESTORE_BACKUP = "restore_backup"
SERVICE_NAVIGATE_CHART = "navigate_chart"
SERVICE_NAVIGATE_SAVINGS = "navigate_savings"
