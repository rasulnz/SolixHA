# SolixHA Project Context

- Home Assistant custom integration (`custom_components/solix_optimizer`, 100% pure Python stdlib, `requirements: []`).
- Follow existing code structure, typing, and Home Assistant patterns (zero vendor names in `.py` files; sync `strings.json` → `translations/en.json`).
- Keep every runtime source file under `custom_components/solix_optimizer/` strictly under 1,500 lines (`tests/` exempt; see `AGENTS.md`).
- Protect Raspberry Pi 4 SD card: keep large/transient attributes in `_unrecorded_attributes`, flush `.storage/` only via 3h `async_delay_save` + shutdown flush.
- Make minimal, targeted changes—avoid unrequested refactors.
- Never commit secrets, tokens, API keys, or personal network/tariff details.
- Never modify `.github/workflows/` unless explicitly requested by `rasulnz`.
- Before opening a PR, run `ruff check custom_components tests && pytest -q`.

## Module Map (`custom_components/solix_optimizer/`)
- `optimizer.py`: Exact Convex Piecewise-Linear DP LP solver + anti-chatter smoothing.
- `controller.py`: 4-mode supervisory battery controller, Grid Flow, clamping, cooldowns, 60s override grace.
- `forecaster.py`: 7-day × 96-slot EWMA habit load forecaster, gross load reconstruction, retroactive day flags.
- `price_adapter.py` / `solar_adapter.py`: Nord Pool/tariff EB+BTW+saldering math; Forecast.Solar/weather fallback + Smart Feed-In curtailment.
- `savings.py`: Realized vs counterfactual Euro Savings tracker & Month/Year/Years browser + permanent monthly rollups.
- `chart_history.py` / `backfill.py`: Pure-Python 7-day chart history, daily totals/avg prices, gap detection, Recorder bucketing & interpolation.
- `backfill_runner.py` / `recorder_bridge.py`: Async Recorder backfill orchestration & read-only HA Recorder/Nord Pool/weather queries.
- `optimization_pipeline.py` / `telemetry.py`: Market input fetching, LP solve prep, 60s sensor sampling & SD-card publish throttling.
- `coordinator.py` / `chart_view.py` / `storage_manager.py`: `DataUpdateCoordinator` lifecycle, timers, runtime toggles; chart-day schedule/totals/past-day flags/15-min bucket accounting; 3h deferred `.storage/` saves & backup/restore.
- `dashboard.py` / `dashboard_plan.py` / `dashboard_savings.py` / `dashboard_charts.py`: Lovelace sidebar registration & tab registry; Battery Plan tab cards; Euro Savings tab cards; ApexCharts 24h & Mode Timeline builders.
- `config_flow.py` / `config_schemas.py` / `config_factory.py`: 3-step setup wizard, 7-item Configure menu, Voluptuous schemas & dataclass factories.
- `sensor.py`, `switch.py`, `number.py`, `select.py`, `__init__.py`, `backup.py`, `status_presenter.py`, `models.py`, `const.py`, `diagnostics.py`: HA entities, services, backup, status notes, dataclasses & constants.

## Common HA Gotchas
- **Markdown cards**: HA `<ha-markdown>` uses DOMPurify, which **strips inline `style="..."` / `bgcolor` attributes** (never build styled `<div>`/`<table>` charts in Markdown cards — use `custom:apexcharts-card`); also never indent HTML tags by 4+ spaces (renders as `<pre><code>`).
- **Lovelace Jinja**: Always guard `state_attr(...)` with `or {}` / `or []`, cast numbers with `| float(0)` / `| int(0)`, and handle `'unavailable'`/`'unknown'` states cleanly.
- **Translations**: Edit `strings.json` only, then sync via `cp custom_components/solix_optimizer/strings.json custom_components/solix_optimizer/translations/en.json`.
- **SD-card safety**: Put all large or per-tick sensor attributes in `_unrecorded_attributes = frozenset(...)`; never call `Store.async_save()` on periodic ticks.
- **Tests**: Always add or update a focused unit test covering the exact bug/feature and edge cases before running `pytest`.
