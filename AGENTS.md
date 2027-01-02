# AGENTS.md — SolixFlow Architecture & Invariants

**SolixFlow** (`custom_components/solix_optimizer/`, domain `solix_optimizer`) is a hardware-agnostic Home Assistant Custom Integration (HACS) for home batteries on dynamic tariffs (Nord Pool 15-min, EB, 21% BTW, saldering, PV), running primarily on **Raspberry Pi 4 / HA OS (SD card, Alpine `musl`)**.

---

## 1. Non-Negotiable Invariants

### A. Zero External Python / C Dependencies
- Keep `manifest.json` `"requirements": []`. All runtime modules under `custom_components/solix_optimizer/` must be 100% pure Python stdlib (+ HA Core / `voluptuous`). `scipy` is dev-only in `tests/test_optimizer.py` (HiGHS LP cross-checks).

### B. Raspberry Pi 4 & SD-Card Wear Protection
- **`_unrecorded_attributes` (`sensor.py`, `switch.py`)**: Keep all large arrays (`schedule`, `forecast_24h`), per-tick transient fields (`daily_totals`, `status_note`, `solve_time_ms`, `battery_temperature_c`, `terminal_soc_pct`, `terminal_price_eur_kwh`, `average_buy_price`, `average_sell_price`, `total_observations`, `timestamp`, `date`), and breakdown/rollup dicts (`SolixReconstructedLoadSensor`, `SolixExpectedSavingsSensor`, `SolixSavingsBrowserSensor`) in `_unrecorded_attributes = frozenset(...)`.
- **Deferred `.storage/` Writes (`coordinator.py`, `const.py`)**: `_habit_store`, `_savings_store`, and `_history_store` flush ONLY via single-shot `Store.async_delay_save(..., STORAGE_SAVE_DELAY_SECONDS)` (`10800` s = 3 h, guarded by `_*_save_pending`) + dirty-only `EVENT_HOMEASSISTANT_STOP` flush. Never call `async_save` on 1-min or 15-min ticks.
- **In-RAM Telemetry & O(1) UI (`coordinator.py`, `sensor.py`, `switch.py`, `select.py`)**: 60 s samples, `chart_day_offset`, and savings browser state stay in RAM. `SolixReconstructedLoadSensor` overrides `_handle_coordinator_update` as no-op (`>= 25 W` AND `>= 300 s` throttle). UI-only entities (`SolixChartDay*Switch`, `SolixSavingsPeriodSelect`, `SolixChartDaySelect`) inherit plain entity bases (not `CoordinatorEntity`); dashboard nav buttons call domain services directly (zero `button.*` entities).

### C. Hardware Guardrails & Live Dispatch (`models.py`, `controller.py`, `coordinator.py`)
- Ceiling: `hard_max_power_w = connection_groups * max_power_per_unit_w` (default `3,500 W`/16A group). `split_and_clamp_power` splits evenly and clamps each unit `<= max_power_per_unit_w`.
- **Shadow Mode (`shadow_mode=True` default)** must never call `hass.services.async_call` on battery controls.
- **Sequential Live Dispatch**: Strict `blocking=True` order (`Operating Mode → Grid Flow → Power Control → Reserve SoC`), up to 15 s (0.5 s poll) wait for dependent entities to leave `unavailable`, pure solar-only charge (`grid_charge_w < 50 W`) → `Self-Consumption Mode`, 60 s override settling grace, clean exception recovery (resets applied state & cooldown timestamp).
- **Cold Derating**: Applies strictly to the LP planner; live commands send un-derated ceilings so the hardware BMS ramps in real time.

### D. LP Mathematical Consistency (`optimizer.py`)
- Exact Convex Piecewise-Linear DP (~2–5 ms for 192 slots). Any stage-cost rule (e.g. `ignore_trickle_self_consumption` in Vacation Mode) MUST match identically in `_build_stage_cost_g` (backward) and forward extraction.
- Terminal value uses last-24h mean price minus `cycle_cost`: `max(0, terminal_price - cycle_cost) * eta_d`.
- Anti-chatter (`min_switch_gain_eur`, default `€0.03`): eliminates isolated `<= 30 min` blips across all 4 modes via exact Bellman continuation $V_{t+1}(e)$ (`0.0` for pure LP equivalence).

### E. Battery- & PV-Aware Habit Learning (`forecaster.py`, `backfill.py`, `solar_adapter.py`)
- Reconstruct gross load via $P_{\text{load}} = \max(0, P_{\text{p1,net}} + P_{\text{pv,ac}} - P_{\text{batt,ac}})$ (omit $P_{\text{pv}}$ if `dc_coupled_in_battery`) in live 60 s sampling and idempotent read-only Recorder backfills (28-day habits, 7-day chart history, bounded gap repair up to `MAX_GAP_INTERPOLATION_SLOTS = 4`). Backfilled/interpolated/missing slots never feed `HabitForecaster.observe()`.
- Optional `smart_feed_in_enabled` (default `False`) detects probable inverter curtailment during `<= €0.00/kWh` bare spot so live solar nowcast doesn't depress upcoming positive-price slots.
- Convert UTC price slots to local timezone before 7-day lookups/event windows (`17:00–19:00`). Event toggles (`no_cooking_tonight`, `away_today`, `home_all_day` [`>= 18:00` covers Tomorrow], `vacation_mode` [`RestoreEntity`]) are mutually exclusive and pause EWMA updates. Past 7-day `_recent_days` + `_day_flags` allow retroactive exclusions.

### F. Config, HACS, Hassfest & Modularity
- **Hard `< 1,500`-line limit** on every runtime `.py` under `custom_components/solix_optimizer/` (prefer `< 1,000`; `tests/` exempt). Keep acyclic imports (`const`/`models` → pure helpers/factories/presenters → hybrid services/bridges → `coordinator`/platforms). Zero vendor names in `.py` files.
- Collapsible `section()` blocks in `config_schemas.py` flatten via `_flatten_input()`. Always copy `strings.json` verbatim to `translations/en.json`.
- `manifest.json`: strict Hassfest key order (`domain`, `name`, alphabetical), `"after_dependencies": ["file_upload", "forecast_solar", "lovelace"]`, `"categories": ["energy"]`, `"dependencies": ["recorder"]`, `"requirements": []`. Keep `brand/icon.png` (256×256) & `icon@2x.png` (512×512), valid `hacs.json`, and `include = ["custom_components*"]` in `pyproject.toml`.

---

## 2. Module Map (`custom_components/solix_optimizer/`)

- **Pure Python**: `const.py`, `models.py`, `optimizer.py`, `forecaster.py`, `backfill.py`, `chart_history.py`, `config_factory.py`, `status_presenter.py`, `price_adapter.py`, `solar_adapter.py`, `controller.py`, `savings.py`, `backup.py`, `dashboard_charts.py`, `dashboard_plan.py`, `dashboard_savings.py`.
- **Hybrid / HA Core**: `telemetry.py`, `optimization_pipeline.py`, `recorder_bridge.py`, `backfill_runner.py`, `storage_manager.py`, `chart_view.py`, `coordinator.py`, `dashboard.py`, `config_flow.py`, `config_schemas.py`, `sensor.py`, `switch.py`, `number.py`, `select.py`, `diagnostics.py`, `__init__.py`.

---

## 3. Verification Commands

```powershell
ruff check custom_components tests
pytest -v
docker compose -f dev/docker-compose.yml up -d   # Sandbox: http://localhost:8123/solix-optimizer
docker restart solixha-test-ha
```

---

## 4. Release Workflow ("make release" / "do release")
1. **Audit**: Review `git diff <last_tag>..HEAD` for correctness, RPi4/SD-card wear, battery safety, `AGENTS.md` accuracy; run `ruff check`, `compileall`, `pytest`, and Hassfest/HACS checks (`manifest.json` order, `hacs.json`, `strings.json == translations/en.json`, `< 1,500`-line limit).
2. **Bump**: Update `"version"` in `manifest.json` and `pyproject.toml`.
3. **Ship**: Commit cleanly, tag `vX.Y.Z`, push `main` and tag to `origin`.
4. **Release Notes**: Output ready-to-copy Release Title, Markdown Release Notes, and `https://github.com/rasulnz/SolixHA/releases/new?tag=vX.Y.Z`.

---

## 5. Global Audit Workflow ("do a global audit" / "global review")
1. **Correctness & Safety**: Audit runtime, tests, manifests, and translations for bugs, edge cases, DST/timezone hazards, LP consistency, hardware safety, and performance.
2. **RPi4 & SD-Card Wear**: Verify `_unrecorded_attributes`, 3-hour deferred `.storage/` saves + dirty-only shutdown flush, RAM-only nav/telemetry, throttled sensors, and bounded read-only Recorder queries.
3. **Docs & Tests**: Verify comments, test coverage, `README.md`, `CONFIGURATION.md`, and `AGENTS.md` parity.
4. **Fix & Verify**: Fix confirmed issues, run `ruff check`, `compileall`, `pytest -v`, and Hassfest/HACS checks, and present a structured audit report.
