# Model Refresh M1 — Usage Pricing Integrity

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Series:** M1 of the model-refresh trio (M1 pricing integrity → M2 code defaults → M3 agent YAML bumps; M3 is applied directly by the Engineering Manager session via Desktop Commander, not by Code)
**Estimated effort:** 1 short session, single commit
**Predecessor:** Phase 7 voice merge (`b8e1e17`)
**Blocks:** M3 — agent YAMLs must NOT move to `claude-opus-4-8` until this lands, or the new model string will also fall through to fallback pricing and the budget undercount continues.

---

## The bug you are fixing

`src/agora/core/usage.py` keys `PRICING` by **dated** model strings (`claude-sonnet-4-5-20250929`, `claude-opus-4-6-20260115`, ...), but the agent YAMLs in `config/agents/` use **alias** strings (`claude-opus-4-6`, `claude-sonnet-4-6`). `estimate_cost()` does an exact-match `PRICING.get(model, DEFAULT_PRICING)`, so every alias-named model silently falls back to Sonnet 4.5 rates ($3/$15).

Consequences today:

- The three `claude-opus-4-6` agents are cost-tracked at $3/$15 instead of $5/$25 — a ~40% undercount.
- `UsageTracker` feeds `AgentExecutionManager.daily_cost_for_agent()`, which gates the Dispatcher's daily budget ceiling. Budget enforcement is load-bearing for daemon autonomy; this fallback quietly weakens it.
- `claude-sonnet-4-6` agents are priced correctly only by coincidence (4.6 and 4.5 share rates).

## Required reading (in order, before writing any code)

1. `src/agora/core/usage.py` — whole module (~280 lines). Focus: `PRICING`, `DEFAULT_PRICING`, `estimate_cost()`, `log_usage()`.
2. The usage test module (locate it: `grep -rl "estimate_cost\|PRICING" tests/`). Note: it is on the known pre-existing-failure list — diagnosing it is in scope (Scope item 4).
3. `CLAUDE.md` — repo conventions, commit style.

Confirm in your first response that you understand: (a) the exact-match fallback bug and why budget gating cares; (b) the locked decision below; (c) the out-of-scope list. Then proceed.

## Locked decision (do not relitigate)

**Explicit per-name keys, not prefix normalization.** A prefix matcher (e.g. `startswith("claude-opus-4")`) would silently match deprecated Opus 4.1 ($15/$75) against current Opus pricing, or future models against stale rates — the same class of silent mispricing this commit exists to kill. Add explicit keys; make the fallback loud.

## Scope (one commit)

1. **Add PRICING entries.** Rates verified 2026-06-10 against https://platform.claude.com/docs/en/about-claude/pricing (input / output / cache_read / cache_write, USD per MTok):
   - `claude-opus-4-6`: 5.00 / 25.00 / 0.50 / 6.25
   - `claude-sonnet-4-6`: 3.00 / 15.00 / 0.30 / 3.75
   - `claude-opus-4-8`: 5.00 / 25.00 / 0.50 / 6.25
   - `claude-fable-5`: 10.00 / 50.00 / 1.00 / 12.50

   Keep the existing dated keys — historical `usage_log` rows reference them. Add an inline comment noting that `cache_write` is the **5-minute** cache-write rate; 1-hour writes bill at 2x base input and are not separately modeled.

2. **Loud fallback.** In `estimate_cost()`, when the model key misses `PRICING`, emit a `logger.warning` naming the unknown model — once per model name per process (module-level seen-set), so daemon agents don't spam the log every turn.

3. **Freshen the header comment** (`Updated: February 2026` → June 2026, citing the pricing-page URL as source).

4. **Diagnose the pre-existing `test_usage` failure.** If the root cause lives in `usage.py`/pricing concerns (e.g., a test asserting a stale key or rate), fix it in this commit. If it's unrelated to this module, leave the failure in place and report the root cause in your closing summary — it then goes on the cleanup ticket.

5. **Tests.** New/updated unit tests: each new key prices correctly (one arithmetic spot-check per model); an unknown model falls back AND warns; warn-once behavior holds across repeated calls.

## Out of scope

Model defaults elsewhere in `src/` (that's M2). Agent YAMLs (M3). Provider code. Documentation files (a doc wave follows the M-series). The other known pre-existing failures — `test_attachments`, `test_consolidator`, `test_tick_daemon` — note if seen, do not fix.

## Verification

- `pytest tests/ -k usage` green, or remaining failures explained per Scope item 4.
- REPL sanity: `estimate_cost("claude-opus-4-6", input_tokens=1_000_000)` → `5.0`; `estimate_cost("claude-fable-5", output_tokens=1_000_000)` → `50.0`; an unmapped name (e.g. `"claude-opus-9"`) returns the Sonnet-rate result and produces exactly one warning across two calls.

## Commit

One discrete commit, conventional style, e.g.:
`fix(usage): price model aliases + June 2026 models; warn loudly on pricing fallback`

## Report back

Changed-line summary, test results, the `test_usage` diagnosis (fixed here vs. root cause + deferral), and anything you noticed worth a cleanup flag.
