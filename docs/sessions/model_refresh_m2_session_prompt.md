# Model Refresh M2 — Code Defaults, Single-Source Model List, New-Model Compat Check

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Series:** M2 of the model-refresh trio
**Estimated effort:** 1 session, single commit
**Predecessor:** M1 (usage pricing integrity) — must be merged first.
**Successor:** M3 — the Engineering Manager session bumps the three Opus agent YAMLs to `claude-opus-4-8` via Desktop Commander after this lands.

---

## Why

`claude-sonnet-4-5-20250929` is still the hardcoded default in seven places, and the GUI's model dropdown is duplicated across two files with a stale list. Current lineup (verified 2026-06-10): `claude-fable-5`, `claude-opus-4-8`, `claude-sonnet-4-6`, `claude-haiku-4-5-20251001`. There is no Sonnet 4.8 — Sonnet 4.6 is current.

## Required reading (in order, before writing any code)

1. `src/agora/core/models.py` — both `model: str = "claude-sonnet-4-5-20250929"` defaults (~:70 and ~:174); confirm what each model class is used for. The doctest near :217 references `claude-opus-4-6`.
2. `src/agora/core/config_manager.py` — `get_available_models()` (~:337) and any other model references.
3. `src/agora/ui/widgets/agent_wizard.py` — the hardcoded `QComboBox` model list (~:203).
4. `src/agora/mcp/admin_server.py` — defaults at ~:196, ~:663, ~:700 and the docstring at ~:723.
5. `src/agora/code/runtime.py` ~:88 — the Claude Agent SDK runtime default.
6. `src/agora/core/database.py` — the `agents` table DDL `model ... DEFAULT` (~:36); plus the two INSERT paths: `registry.py` `register()` and `admin_server.py` ~:642.
7. `src/agora/providers/anthropic_provider.py` — the extended-thinking activation path (`thinking_budget_tokens` → `thinking` + `betas`, temperature omission) — and `pyproject.toml` for the `anthropic` SDK pin.
8. Optional reference if web access is available: https://platform.claude.com/docs/en/about-claude/models/migration-guide (Fable 5 migration notes: always-on adaptive thinking, thinking output).

Confirm in your first response that you understand the scope and the out-of-scope list. Then proceed.

## Scope (one commit)

1. **Default swap** `claude-sonnet-4-5-20250929` → `claude-sonnet-4-6` in: `models.py` (both defaults), `admin_server.py` (three defaults + docstring), `code/runtime.py`, and `database.py` SCHEMA_SQL.
   - **DDL note:** SCHEMA_SQL only shapes fresh databases. Verify every live INSERT into `agents` supplies `model` explicitly — `registry.register()` does (`$7 = config.model`); check the admin-server path. If all writers supply it, no migration for existing DBs is needed; state that verification result in your report. If any writer relies on the column default, fix that writer rather than ALTERing the table.
   - The `models.py` doctest near :217 may be updated to a current model string only if it stays trivially green.

2. **Single source for the model list.** `get_available_models()` returns `["claude-fable-5", "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5-20251001"]`, and `agent_wizard.py` consumes it instead of carrying its own copy. Smallest mechanism wins: a module-level constant (in `config_manager` or `models.py`) that both read is acceptable if plumbing a `ConfigManager` instance into the wizard is awkward. Exactly one definition must remain.

3. **New-model provider compatibility — investigate and report; minimal code.** Static analysis only. No live API calls (spend requires operator approval in-session).
   - (a) Confirm the pinned `anthropic` SDK treats model IDs as opaque strings (no client-side enum/validation) for `claude-opus-4-8` and `claude-fable-5`.
   - (b) Fable 5 has always-on adaptive thinking and thinking output. Trace what `AnthropicProvider` would do for `claude-fable-5`: (i) with no thinking config; (ii) with `thinking_budget_tokens` set — do the `thinking`/`betas` params or the temperature-omission rule conflict with adaptive thinking? (iii) Does the streaming path (`text_stream`) skip thinking blocks safely, and does the **blocking** path's content-block parsing survive a `thinking` block?
   - (c) Same quick pass for `claude-opus-4-8` (expected drop-in; confirm).
   - (d) If a clearly-needed minimal guard emerges (e.g., suppressing a stale beta flag for `claude-fable-5`), implement it small. Otherwise, write the findings into your report verbatim — they feed PROVIDERS.md in the upcoming doc wave.

4. **Tests.** Fix any test asserting the old default string; add a test pinning the model list's single-sourcing if practical.

## Out of scope

Agent YAML model fields (M3, applied by the EM session). `usage.py` (M1, already merged). Any provider restructuring. Documentation files (doc wave follows) — but DO update docstrings you directly touch. Known pre-existing failures: `test_attachments`, `test_consolidator`, `test_tick_daemon` (plus `test_usage` if M1 deferred it) — note if seen, do not fix.

**Backlog flag, do not fix:** the wizard's max-tokens `QSpinBox` caps at 32768, which predates 128k-output models. Add it to your report as a cleanup flag.

## Verification

- Full `pytest tests/` — same failure set as your pre-commit baseline, minus anything you fixed.
- `grep -rn "claude-sonnet-4-5-20250929" src/` returns nothing.
- GUI smoke is NOT required (Alton exercises the wizard in normal use).

## Commit

One discrete commit, conventional style, e.g.:
`chore(models): default to sonnet-4-6, single-source model list, fable-5/opus-4-8 compat notes`

## Report back

Changed-file summary; the DDL/INSERT verification result; the compat findings (a–c) in enough detail to paste into PROVIDERS.md later; test results; new cleanup flags.
