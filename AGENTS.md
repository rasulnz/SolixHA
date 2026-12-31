# AGENTS.md — SolixFlow Context & Architecture Guide for AI Agents

**SolixFlow** (`custom_components/solix_optimizer/`, domain `solix_optimizer`) is a hardware-agnostic Home Assistant Custom Integration (HACS) that manages one or more **home batteries** (via standard HA `sensor.*`, `select.*`, and `number.*` entities) on Dutch/European dynamic electricity contracts (**Nord Pool** 15-minute prices + Energy Provider fees, *energiebelasting*, 21% BTW, and *saldering*).

It runs primarily on **Home Assistant OS on a Raspberry Pi 4 with an SD card**. Every architectural choice below exists to protect that hardware and preserve mathematical optimality — **do not violate the invariants below**.

---

## 1. Non-Negotiable Invariants

### A. Zero External Python / C Dependencies (`manifest.json` -> `"requirements": []`)
- Home Assistant OS runs on Alpine Linux (`musl` libc, ARM64 on Raspberry Pi 4). Compiled scientific packages (`scipy`, `numpy`, `highspy`, `pulp` CBC binaries) frequently fail to install or break across HA Core Python upgrades.
- **Rule**: Keep all runtime modules under `custom_components/solix_optimizer/` 100% pure Python stdlib (+ `homeassistant` / `voluptuous` shipped by HA Core). `scipy` is allowed **only** as an optional dev dependency in `tests/test_optimizer.py` to cross-verify LP mathematical optimality against HiGHS.

### B. Raspberry Pi 4 & SD-Card Wear Prevention
1. **`_unrecorded_attributes` on Sensors (`sensor.py`)**:
   - Any large array (`schedule`, `forecast_24h`), per-tick transient attribute (`daily_totals`, `status_note`, `solve_time_ms`, `battery_temperature_c`, `terminal_soc_pct`, `terminal_price_eur_kwh`, `average_buy_price`, `average_sell_price`, `total_observations`, `timestamp`), **or** secondary breakdown/rollup dict (`SolixReconstructedLoadSensor`, `SolixExpectedSavingsSensor`, `SolixSavingsBrowserSensor` including `today_eur`/`week_eur`/`month_eur`/`year_eur`/`total_eur`) **MUST** stay in `_unrecorded_attributes = frozenset(...)`.
   - Lovelace / ApexCharts reads `extra_state_attributes` live from RAM, while HA Recorder skips writing new `state_attributes` JSON rows to `home-assistant_v2.db` on the SD card.
2. **Deferred `.storage/` Writes (`coordinator.py`, `const.py`)**:
   - `_habit_store` (~100 KB including `_base_dow`, 7-day `_recent_days`, and `_day_flags`), `_savings_store` (~45 KB for 400 daily buckets + ~1.3 KB/year for permanent `"YYYY-MM"` monthly rollups), and `_history_store` (~150 KB max for 7-day chart history + `backfill_version` + `day_flags`) **MUST** flush via single-shot `Store.async_delay_save(..., STORAGE_SAVE_DELAY_SECONDS)` (`10800`s = 3 hours, guarded by `_habit_save_pending` / `_savings_save_pending` / `_history_save_pending` so 15-minute updates never reset the timer and `is_dirty` stays `True` until disk write) plus `EVENT_HOMEASSISTANT_STOP` dirty-only shutdown flush (`_async_flush_stores_now(force=False)`). Never call `async_save` on 1-minute or 15-minute ticks.
3. **In-RAM Telemetry & Throttled State Pushes (`coordinator.py`, `sensor.py`, `switch.py`, `select.py`)**:
   - 60-second telemetry (`_bucket_samples`), Chart Day browser navigation (`chart_day_offset`), and Euro Savings browser navigation (`savings_browse_period`, `savings_browse_offset`) live strictly in RAM.
   - `SolixReconstructedLoadSensor` overrides `_handle_coordinator_update` as a no-op so 15-minute solves & UI toggles never bypass its `>= 25 W` AND `>= 300 s` state-write throttle, and excludes all 7 `LoadBreakdown` keys (including `battery_net_w`) in `_unrecorded_attributes`.
   - UI-only controls (`SolixChartDayAwaySwitch`, `SolixChartDayNoCookingSwitch`, `SolixChartDayHomeAllDaySwitch`, `SolixSavingsPeriodSelect`, and `SolixChartDaySelect`) inherit their plain entity base (NOT `CoordinatorEntity`) to avoid 15-minute fan-out broadcasts (`O(1)` updates via targeted listeners). Dashboard navigation buttons invoke `solix_optimizer.navigate_chart`, `solix_optimizer.navigate_savings`, and `solix_optimizer.reoptimize` services directly (zero `button.*` entities). `_BaseChartDayFlagSwitch` excludes `"date"` in `_unrecorded_attributes`.

### C. Hardware Power Guardrails (`models.py`, `controller.py`, `config_flow.py`)
- A single 16A AC battery circuit allows at most **`3,500 W`** (`max_power_per_unit_w`, user-configurable).
- Total system ceiling is `hard_max_power_w = connection_groups * max_power_per_unit_w` (e.g., `3,500 W` for 1 group; `7,000 W` for 2 batteries on 2 independent connection groups).
- When dispatching across `N` units, `SolixController.split_and_clamp_power` splits wattage evenly and clamps **each individual unit** to `<= max_power_per_unit_w`.
- **Shadow Mode (`shadow_mode=True` by default)** must **never** call `hass.services.async_call` on battery control entities.
- **Sequential Live Dispatch & Safety (`controller.py`, `coordinator.py`)**: Live service calls execute strictly sequentially (`blocking=True`: `Operating Mode → Grid Flow → Power Control → Reserve SoC`), wait up to 15 s (0.5 s non-blocking poll, returning immediately once ready) for dependent entities to leave `unavailable` after mode switches, route pure solar-only charging (`grid_charge_w < 50 W`) to `Self-Consumption Mode`, enforce a 60 s settling grace window before manual-override detection, and catch transient service exceptions cleanly (resetting applied state & switch cooldown timestamp for immediate retry without making sensors unavailable).
- **Cold-Weather Derating (`models.py`, `coordinator.py`)**: Cold-weather LFP derating applies **strictly to the LP planner** (`optimize_schedule`) for realistic timing/capacity estimation; live full-speed charge/discharge commands pass the un-derated configured ceiling so the battery's own hardware BMS ramps smoothly in real time as self-heating warms the cells.

### D. LP Mathematical Consistency (`optimizer.py`)
- `optimizer.py` solves the deterministic multi-period battery LP to exact global optimality (~2–5 ms for 192 slots) via **Exact Convex Piecewise-Linear Dynamic Programming** (infimal convolution of convex Bellman value functions $V_t(e)$ over 1D SoC state $e \in [E_{\min}, E_{\max}]$).
- **Backward/Forward Consistency**: Any stage-cost rule (such as `ignore_trickle_self_consumption` in Vacation Mode when `net_load_w < min_useful_discharge_w`) **MUST** be applied identically in both `_build_stage_cost_g` (backward pass) and the forward greedy extraction pass — mismatches cause 15-minute pulsing chatter.
- **Terminal Valuation**: Terminal stored energy at horizon end $T$ is valued using the **last-24h mean price minus `cycle_cost`** (`max(0, terminal_price - cycle_cost) * eta_d`) so midnight energy never receives an artificial degradation-free subsidy over evening peak discharge.
- **Anti-Chatter Smoothing (`min_switch_gain_eur`, default `€0.03`)**: After exact forward extraction, isolated 1-slot short intervals (`<= 30 min`, across all 4 battery modes: `idle`, `charge`, `self_consumption`, `export` where `"export"` requires `>= 20%` of `max_discharge_power_w` so tiny partial-export notches are also caught) are evaluated via the exact Bellman continuation $V_{t+1}(e)$. If eliminating the blip/gap costs `< min_switch_gain_eur`, the slot is locked and forward extraction re-runs from $t$ onward so SoC/power bounds remain 100% feasible while preventing unprofitable 15-minute relay/cloud mode-switch chatter. Set `min_switch_gain_eur=0.0` for pure LP equivalence (e.g., SciPy HiGHS cross-checks).

### E. Battery- & PV-Aware Habit Learning (`forecaster.py`, `coordinator.py`)
- P1 smart meters measure **net grid exchange**, not household consumption. Always reconstruct gross household load via `reconstruct_gross_load`:
  $$P_{\text{load}} = \max(0,\; P_{\text{p1,net}} + P_{\text{pv,ac}} - P_{\text{batt,ac}})$$
  in **both** live 60s sampling and 2-tier read-only Recorder backfills (`async_bootstrap_habits` for 28-day habits + `async_backfill_chart_history` for 7-day chart history + bounded `async_backfill_chart_gaps` for post-outage 15-min gap repair with up to 60-min `MAX_GAP_INTERPOLATION_SLOTS = 4` interpolation). Backfills are strictly idempotent, never overwrite live SolixFlow telemetry, and backfilled/interpolated/missing slots never feed into `HabitForecaster.observe()`.
- **Smart Feed-In Reactive Solar Curtailment (`solar_adapter.py`, `price_adapter.py`, `optimization_pipeline.py`)**: Optional `smart_feed_in_enabled` (default `False`) detects probable provider inverter curtailment during `<= €0.00/kWh` bare spot prices and stops `apply_live_solar_nowcast` from dragging down upcoming positive-price solar forecast slots.
- If `pv_coupling_mode == "dc_coupled_in_battery"`, omit $P_{\text{pv}}$ from the P1 equation because DC solar going to the home is already included in the battery's AC port power.
- **Local-Timezone Alignment, Overrides & Retroactive Past-Day Flags**: `HabitForecaster.forecast_interval` converts UTC Nord Pool slot timestamps to `now`'s local timezone before 7-day habit lookups and event windows (`17:00–19:00`), and live 15-min bucket timestamps are normalized to local time before `observe()` / `record_interval()`. Overrides (`no_cooking_tonight`, `away_today` — auto-reset at midnight; `home_all_day` — smart one-shot `08:00–22:00` high-load multiplier, covers Today & Tomorrow when toggled `>= 18:00`, persisted via `RestoreEntity`; `vacation_mode` — persistent via `RestoreEntity` until cancelled) are **mutually exclusive**, pause EWMA habit updates (`pause_habit_learning=True`), and enforce realistic `min_load_w` baseload floors (`>= max(200 W, vacation_baseload_w)` for `no_cooking_tonight`; `>= vacation_baseload_w` for `away_today`). Raw 15-min observations for the last 7 days (`_recent_days`) sit on top of permanent `_base_dow` stats so users can retroactively toggle `Away` / `No Cooking` on any of the past 7 days (`_day_flags`) and cleanly rebuild the habit baseline on demand.

### F. Config Flow, HACS & Hassfest Hygiene (`config_flow.py`, `manifest.json`, `hacs.json`)
- Optional/advanced setup fields in `config_flow.py` live inside collapsed `homeassistant.data_entry_flow.section(..., {"collapsed": True})` blocks (`alt_sensors`, `tariff_options`, `sell_sensor`, `weather_fallback`, `smart_feed_in`, `economics`, `cold_derating`, `control_entities`, `control_options`) and are flattened via `_flatten_input()` into flat `entry.data` / `entry.options` keys. Initial setup is a guided 3-step wizard (Meters & Battery → Prices & Solar → Battery Size & Guardrails, Shadow Mode ON); Options Flow (`Configure`) is a direct 7-item menu (`meters`, `tariff`, `solar`, `battery`, `control`, `habits`, `restore_backup`).
- **Translation Parity**: Whenever editing `strings.json` (including section keys under `step.<id>.sections.<section_key>`), **always** copy `strings.json` verbatim to `translations/en.json`.
- **Manifest, Brand Assets & HACS**: Keep `manifest.json` keys in strict Hassfest order (`domain`, `name`, then alphabetical) with `"after_dependencies": ["file_upload", "lovelace"]`, `"categories": ["energy"]`, `"dependencies": ["recorder"]`, and `"requirements": []`; keep local brand icons at `custom_components/solix_optimizer/brand/icon.png` (256×256) and `icon@2x.png` (512×512) for HA 2026.3+ & HACS validation; keep `hacs.json` limited to valid HACS keys (`name`, `render_readme`, `homeassistant`); keep `[tool.setuptools.packages.find]` `include = ["custom_components*"]` in `pyproject.toml`.

### G. Code Modularity & 1,500-Line Source File Limit
- **Hard Line Limit (`<= 1,500` lines)**: Every runtime source file under `custom_components/solix_optimizer/` **MUST** remain strictly under **`1,500` lines** (prefer `< 1,000` lines when adding new features). **Unit test files under `tests/` are explicitly exempt** from this line limit.
- **Decompose Into Focused Modules**: Do not accumulate unrelated responsibilities in `coordinator.py`, `forecaster.py`, `config_flow.py`, or `dashboard.py`. Extract cohesive logic into dedicated modules by role:
  - **Factories** (e.g., `config_factory.py`): map flat config dicts into typed dataclasses and active modifiers.
  - **Pure-Python Domain & Data Helpers** (e.g., `backfill.py`, `chart_history.py`, `savings.py`, `optimizer.py`): keep math, Recorder bucketing, serialization, and state transitions pure Python (zero `homeassistant` runtime imports) so they stay readable and directly unit-testable.
  - **Services & Pipelines** (e.g., `optimization_pipeline.py`, `telemetry.py`): encapsulate multi-step workflows such as market price/solar ingestion, LP solve + cold-safe dispatch prep, and live telemetry sampling/throttling.
  - **External & HA Bridges** (e.g., `recorder_bridge.py`): isolate Home Assistant Recorder queries, external service calls (Nord Pool, weather), and reinstall `.storage/` recovery behind thin async functions with lazy HA imports.
  - **Presenters & View Builders** (e.g., `status_presenter.py`, `dashboard.py`): keep human-readable formatting and Lovelace tab/card assembly separate from orchestration logic.
- **Acyclic Dependency Flow**: Maintain one-way imports (`const`/`models` → pure helpers/factories/presenters → hybrid services/bridges → `coordinator` & entity platforms) to prevent circular imports.

---

## 2. Module Map

| File | Responsibility | HA Dependency? |
| :--- | :--- | :---: |
| `const.py` | Domain constants, defaults, battery guardrails, config keys | Pure Python |
| `models.py` | Dataclasses (`BatteryConfig`, `ColdDeratingConfig`, `ScheduleSlot`, etc.) & LFP cold derating | Pure Python |
| `optimizer.py` | Exact Convex Piecewise-Linear DP LP solver | Pure Python |
| `forecaster.py` | 7-day-of-week × 96-slot EWMA habit model, gross load reconstruction, & 7-day retroactive `Away`/`No Cooking`/`Home All Day` flags | Pure Python |
| `backfill.py` | 2-tier Recorder history/statistics bucketing, gross-load sample reconstruction, & 7-day chart history backfill/merge helpers | Pure Python |
| `chart_history.py` | 7-day chart history serialization/pruning, day-offset browser math, exclusive day-flag transitions, & past-day/future schedule assembly | Pure Python |
| `config_factory.py` | Flat config-entry dict factories for `BatteryConfig`, `ColdDeratingConfig`, `ControllerConfig`, `TariffConfig`, & active `LoadModifier`s | Pure Python |
| `status_presenter.py` | Plain-English `build_status_note` generator (action summary, active override badges, cold-derating telemetry note) | Pure Python |
| `price_adapter.py` | Nord Pool (15-min `get_price_indices_for_date` EUR/MWh→EUR/kWh) & generic provider tariff/EB/BTW/saldering math | Pure Python |
| `solar_adapter.py` | Forecast.Solar / Solcast alignment, 3D tilted/azimuth `weather.*` fallback, live solar nowcast | Pure Python |
| `controller.py` | 4-mode battery supervisor (`self_consumption`, `idle`, `charge`, `discharge_export`), dual-select `Grid Flow`, smart solar-only self-consumption routing, multi-unit clamping, cooldowns, 60 s override grace, & error recovery | Pure Python |
| `savings.py` | Realized vs counterfactual euro savings (`today`, `week`, `month`, `year`, `total`), 400-day daily + permanent `"YYYY-MM"` monthly compaction, & Day/Week/Month/Year browser | Pure Python |
| `backup.py` | Versioned JSON export & atomic restore (also unwraps HA Diagnostics downloads) | Pure Python |
| `dashboard.py` | Auto-registered modular 2-tab `/solix-optimizer` sidebar Lovelace dashboard (`plan` with integrated retroactive past-day toggles & dynamic Tomorrow unavailable placeholder + `savings`; `DASHBOARD_TABS`, `DashboardContext`, `build_dashboard_config` pure Python) | Hybrid |
| `dashboard_charts.py` | Pure-Python ApexCharts 24h Battery Plan & Dynamic Electricity Prices card builders | Pure Python |
| `backfill_runner.py` | Async Recorder backfill orchestration for 28-day habit bootstrap, 7-day chart history, and bounded post-outage gap repair | HA Core |
| `telemetry.py` | Live HA sensor Watt/SoC/temp readers, gross-load sampling, 15-min bucket averaging, SD-card load throttle & solar-surplus trigger checks | Hybrid |
| `optimization_pipeline.py` | Market price/solar ingestion (`async_fetch_market_inputs`) & LP solve + cold-safe live dispatch preparation (`solve_battery_schedule`) | Hybrid |
| `recorder_bridge.py` | Read-only 2-tier HA Recorder fetcher (`async_fetch_recorder_backfill_data`), weather/Nord Pool service bridges, & reinstall `.storage/` recovery | HA Core |
| `coordinator.py` | `DataUpdateCoordinator`, `build_device_info`, timers, single-shot 3-hour deferred `.storage/` flushes, fast `<15ms` toggle re-solve cache, & runtime controls | HA Core |
| `config_flow.py` | Guided 3-step Config Flow + direct 7-item Options Flow menu (`strings.json` == `translations/en.json`) | HA Core |
| `config_schemas.py` | Voluptuous form schemas, collapsible `section()` definitions, input flattener & battery guardrail validator | HA Core |
| `sensor.py`, `switch.py`, `number.py`, `select.py`, `diagnostics.py`, `__init__.py` | HA entity platforms (14 active + 11 optional config/diagnostic entities disabled by default), services (`navigate_chart`, `navigate_savings`, `reoptimize`, `export_backup`, `restore_backup`, `bootstrap_habits`), & Diagnostics download | HA Core |

---

## 3. Verification Commands

Run unit tests (including 30 randomized cross-checks against `scipy.optimize.linprog(method="highs")`) and linting before finishing any change:

```powershell
ruff check custom_components tests
pytest -v
```

*(Note: `tests/conftest.py` stubs the `custom_components.solix_optimizer` namespace package so all pure-Python modules test cleanly without installing `homeassistant` locally.)*

For UI / Config Flow / ApexCharts testing in the disposable Windows Docker Home Assistant sandbox (`http://localhost:8123/solix-optimizer`):

```powershell
docker compose -f dev/docker-compose.yml up -d
docker restart solixha-test-ha
```

---

## 4. Release Workflow Rule ("make release" / "do release")

Whenever the user asks to **make a release** or **do a release** (e.g., `"make release"`, `"do release"`, `"release vX.Y.Z"`), ALWAYS execute these steps in order:

1. **Audit & Optimize First**:
   - Review all changes since the previous release tag (`git diff <last_tag>..HEAD`).
   - Check code structure, cleanliness, performance, Raspberry Pi 4 & **SD-card wear** (`_unrecorded_attributes`, 3-hour deferred `.storage/` flushes, dirty-only shutdown flushes, RAM-only navigation/telemetry), and **hardware/battery degradation protection** (anti-chatter, cold derating, guardrails, cooldowns).
   - Apply any worthwhile improvements and ensure unit test coverage is solid.
   - Verify `AGENTS.md` is up to date with the current implementation and run `ruff check`, `compileall`, `pytest`, and Hassfest/HACS checks (`manifest.json` key order, `hacs.json`, `strings.json == translations/en.json`).
2. **Bump Version**:
   - Update `"version"` in `custom_components/solix_optimizer/manifest.json` and `version` in `pyproject.toml` to the new release version (next patch/minor tag unless specified).
3. **Commit, Tag & Push**:
   - Commit all changes cleanly, create the matching Git tag (`vX.Y.Z`), and push both `main` and the new tag to `origin`.
4. **Provide Copy-Paste GitHub Release Notes**:
   - End with a ready-to-copy **Release Title**, **Markdown Release Notes**, and the direct GitHub release link (`https://github.com/rasulnz/SolixHA/releases/new`) so the user can publish the release in one paste.

---

## 5. Global Audit Workflow Rule ("do a global audit" / "global review")

Whenever the user asks to **do a global audit** or **global review** (e.g., `"do a global audit"`, `"global review"`, `"global audit"`), ALWAYS perform a full end-to-end project review covering all of the following:

1. **Correctness, Bugs & Optimization**:
   - Review the entire codebase (`custom_components/solix_optimizer/`, `tests/`, `.github/workflows/`, `manifest.json`, `hacs.json`, `pyproject.toml`, `strings.json`, `translations/en.json`).
   - Check for logic bugs, edge cases, race conditions, timezone/DST hazards, mathematical/LP inconsistencies, hardware safety/degradation issues, and CPU/RAM performance bottlenecks.
2. **Raspberry Pi 4 & SD-Card Wear Protection**:
   - Audit every disk read/write and Home Assistant Recorder/state write path to ensure there are **no unreasonable or avoidable reads/writes**:
     - `_unrecorded_attributes` covers all large arrays, transient per-tick attributes, and secondary breakdown dicts.
     - All `.storage/` files flush strictly via 3-hour deferred `async_delay_save` + dirty-only `EVENT_HOMEASSISTANT_STOP` shutdown flush (never on 1-min or 15-min ticks).
     - UI navigation, 60-second telemetry buckets, and fast toggle re-solves stay strictly in RAM; frequent sensors are properly throttled; UI-only entities avoid unnecessary `CoordinatorEntity` fan-out.
     - Startup Recorder queries (`async_bootstrap_habits`, `async_backfill_chart_history`) remain read-only, bounded, and non-blocking.
3. **Documentation, Comments & Test Coverage**:
   - Check that modules, non-obvious algorithms, and invariants are clearly documented and commented where helpful.
   - Verify unit test coverage across all modules and edge cases, adding missing tests where gaps exist.
   - Confirm **`README.md`** and **`AGENTS.md`** accurately reflect the current state of the project (features, config steps, sensors, architecture, CI/brand assets, and invariants).
4. **Fix, Verify & Report**:
   - Fix confirmed bugs, inefficiencies, SD-card/wear issues, doc drift, and test gaps (or highlight tradeoffs clearly if a change requires a user decision).
   - Run full verification (`ruff check`, `python -m compileall`, `pytest -v`, and Hassfest/HACS manifest/translation parity checks) and present a clear, structured audit summary of findings and changes made.
