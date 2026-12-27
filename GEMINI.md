# SolixHA Project Context

- Home Assistant custom integration (`custom_components/solix_optimizer`).
- Follow existing code structure, typing, and Home Assistant patterns.
- Keep every runtime source file under `custom_components/solix_optimizer/` strictly under 1,500 lines by separating cohesive logic into focused services, factories, bridges, presenters, or helpers (`tests/` files are exempt; see `AGENTS.md`).
- Make minimal, targeted changes—avoid unrequested refactors.
- Never commit secrets, tokens, API keys, or personal network/tariff details.
- Never modify `.github/workflows/` unless explicitly requested by `rasulnz`.
- Before opening a PR, run any configured tests/linters (e.g., `pytest` if present).