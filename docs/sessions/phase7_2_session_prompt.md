# Phase 7.2 — Voice Mode System Prompt Update

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.2 of the Phase 7 voice redesign
**Estimated effort:** ~0.5 session (pure prompt engineering plus light validation)

---

## Required reading (in order)

1. `docs/phase7_voice_redesign.md` section 5 (System Prompt Design) — contains the new `VOICE_MODE_INSTRUCTIONS` block content. Use this as the basis, with the cleanup-flag #7 fix noted below.
2. `docs/phase7_voice_redesign.md` section 4 (The Three Voice Tags) — tag semantics and word-count limits.
3. `docs/phase7_voice_redesign.md` section 13 (Cleanup Flags), flag #7 — example tags in the prompt should be rendered in backticks to avoid the LLM seeing literal tag syntax and emitting it spuriously. **Resolve this flag in this sub-phase.**
4. `src/agora/core/runtime.py` — current `VOICE_MODE_INSTRUCTIONS` constant (~lines 101–123 as of Phase 7.1). This is what you are replacing.
5. `src/agora/voice/streaming.py` — Phase 7.1 streaming parser. Your example outputs in the new prompt should be parseable by this.
6. `docs/VOICE.md` — current voice documentation. You will update one section, not the whole doc.

After reading, confirm in your first response that you understand the three tags, their word limits, and the backtick-rendering requirement for examples. Then implement.

---

## Goal

Replace the `VOICE_MODE_INSTRUCTIONS` constant with the three-tag version. Update the section of `docs/VOICE.md` that describes voice-mode prompt instructions. Add unit tests verifying the prompt's structure and that its embedded example outputs round-trip correctly through `StreamingVoiceParser`. Provide a standalone smoke test script for manual post-session verification against real agents.

---

## Out of scope (do NOT touch)

- The injection mechanism for `VOICE_MODE_INSTRUCTIONS` in `assemble_system_prompt()` (or wherever it lives) — that stays as-is. The per-request refactor of `voice_mode` is sub-phase 7.3.
- Any content in `docs/VOICE.md` beyond the prompt-instructions section. Broader voice architecture rewrites are a later cleanup pass.
- Agent YAML configs in `config/agents/` — no voice config additions in this sub-phase.
- The shim, GUI, and audio service — all later sub-phases.
- `parse_voice_summary` and `StreamingVoiceParser` — frozen as of 7.1.

---

## Deliverables

### 1. Modified `src/agora/core/runtime.py`

Replace the existing `VOICE_MODE_INSTRUCTIONS` constant with the three-tag version per §5 of the design doc.

**Required content (verbatim specifications):**
- `voice_ack`: under 25 words, **mandatory**, emitted before any tool calls, conversational, tells the user what the agent is about to do
- `voice_progress`: under 20 words, **optional**, between major tool rounds when work takes more than ~10 seconds; may appear multiple times in one response
- `voice_summary`: under 50 words, **mandatory** unless the full response is under 60 words (then skip the tag entirely); spoken as a curated takeaway, not a literal reading of the screen

**Cleanup flag #7 fix:** In the design doc's example block, the tag examples are written with bare angle brackets like `<voice_ack>...</voice_ack>`. In the production constant, render them in markdown-style backticks instead — e.g., `` `<voice_ack>Right, let me check the deployment status.</voice_ack>` ``. This prevents the LLM from interpreting the examples as literal tag emissions during prompt processing.

Include at least one full multi-tag example output in the prompt (showing voice_ack → tool work → voice_summary in a realistic structure) so the model has a concrete reference. This example will be used by the parser-roundtrip tests below.

### 2. Modified `docs/VOICE.md`

Update only the section that describes the voice-mode prompt instructions. Replace the description of the single `voice_summary` tag with descriptions of all three tags, their roles, and their word-count limits. Keep all other sections of the doc unchanged. If the existing section doesn't have a clear boundary, add a clear heading like `## Voice Mode Tags` for the new content.

### 3. New `tests/unit/test_voice_mode_prompt.py`

Test cases:

**Structural assertions:**
- `VOICE_MODE_INSTRUCTIONS` is importable from `agora.core.runtime` and is a non-empty string
- Contains the literal substrings `voice_ack`, `voice_progress`, `voice_summary`
- Contains the word-count limits as numeric strings: `25`, `20`, `50`
- Example tags appear inside backticks (the substring `` `<voice_ack>`` ` `` `<voice_progress>`` ` and `` `<voice_summary>`` ` are present; bare `<voice_ack>` not followed by a backtick is rejected via a regex check)
- The 60-word skip-tag exception for short responses is mentioned

**Parser-roundtrip assertions:**
- Extract the example output(s) embedded in the prompt (recommend: mark them with HTML comments like `<!-- EXAMPLE_START -->` and `<!-- EXAMPLE_END -->` for unambiguous extraction, or hardcode a copy in the test file that must match what's in the prompt)
- Feed each example through `StreamingVoiceParser` via `feed()` + `finalize()`
- Verify the expected event sequence: at minimum `ack_open` → some `ack_text` events → `ack_close` → some `display_text` events → `summary_open` → some `summary_text` events → `summary_close`
- This validates that the prompt's examples are themselves valid, which transitively means an agent obeying the prompt produces parseable output

Minimum 10 test cases combining structural and roundtrip checks.

### 4. New `scripts/voice_mode_smoke_test.py`

A standalone Python script (not a pytest test) for manual post-session verification.

**Behavior:**
- Requires `ANTHROPIC_API_KEY` in the environment; prints an instructive error if missing
- Invokes three agents (`agora-engineering-manager`, `programmer`, `marketing-manager`) with `voice_mode=True`
- Sends a short test prompt to each — recommend something work-relevant but token-frugal, e.g., *"In one paragraph, describe what you would do if I asked you to review a pull request."*
- Sets `max_tokens` to a reasonable cap (e.g., 600) to bound cost
- Captures each response
- Runs each response through `StreamingVoiceParser` and reports:
  - Did `voice_ack` appear? (mandatory — should be yes)
  - Did `voice_summary` appear? (mandatory — should be yes)
  - Did any `voice_progress` appear? (optional — yes/no, no failure either way)
  - Word counts of each tag's content (flag if over limits)
- Prints a summary table at the end

**Top-of-file docstring:** usage instructions, expected cost (rough token estimate), and a note that this is not run during CI.

**Do NOT execute this script during the Claude Code session.** It costs API tokens and is meant for Alton to run after reviewing your work.

---

## Implementation notes

- The new `VOICE_MODE_INSTRUCTIONS` should be a single triple-quoted string constant, not assembled from fragments. Easier to audit and edit.
- The example output(s) embedded in the prompt should look like realistic agent responses — include both visible body text and the voice tags, in plausible relative positions.
- For HTML-comment extraction in the tests: comments are stripped by parsers if they appear inside tag content, so place them outside the example block, surrounding it.
- If you place example tags inside backticks (per cleanup #7) but the example *content* still uses real tag syntax, that is fine — the goal is to prevent the LLM from emitting bare tags during instruction-following, not to obscure what tags look like.
- Word count limits should be stated as explicit numbers in the prompt body so the model can self-check: "Your voice_ack must be under 25 words."

---

## Working environment

- Python 3.11+, virtualenv at `.venv/`
- Targeted: `.venv/bin/python -m pytest tests/unit/test_voice_mode_prompt.py tests/unit/test_voice.py tests/unit/test_voice_streaming.py -x -q --tb=short`
- Full unit suite: `.venv/bin/python -m pytest tests/unit/ -q --tb=no`
- Lint: `.venv/bin/ruff check src/agora/core/runtime.py tests/unit/test_voice_mode_prompt.py scripts/voice_mode_smoke_test.py`
- Type check: `.venv/bin/mypy src/agora/core/runtime.py scripts/voice_mode_smoke_test.py`

---

## Definition of done

- `VOICE_MODE_INSTRUCTIONS` replaced with the three-tag version using backtick-rendered examples (cleanup flag #7 resolved)
- `docs/VOICE.md` updated in the prompt-instructions section only
- New test file passes with at least 10 cases
- Smoke test script created and ruff/mypy clean, but **not executed** during the session
- No regressions in the full unit suite (pre-existing failures from before Phase 7.1 may remain; document them in the report but do not attempt to fix them)
- End-of-session report covering:
  - Files changed (with line counts)
  - Test cases added
  - Confirmation that cleanup flag #7 is resolved
  - Any deviations or open questions
  - Any new cleanup flags to add to `phase7_voice_redesign.md` §13

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-08.*
