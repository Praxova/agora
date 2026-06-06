# Phase 7.7b — Per-Agent Voice YAML Hygiene Pass

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.7b of the Phase 7 voice redesign (second of three sessions for 7.7)
**Estimated effort:** ½ session
**Predecessor:** 7.7a — Shim↔Unmute auth gap closure (must be merged first)
**Successor:** 7.7c — E2E + measurements + tuning + polish
**Blocks:** 7.7c — the per-agent voice picking story has to be real before compliance tests across multiple agents make sense.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — **§10 Configuration Changes** in full. The four-field structured `voice:` block this prompt implements is the canonical shape from there.
2. `docs/phase7_voice_redesign.md` — **§13 Cleanup Flags**, specifically the entry **"Phase 5 references in agent YAML configs ... may not yet have a `voice:` section. Phase 7 implementation should bulk-add ..."** That's the flag this sub-phase closes.
3. `src/agora/core/models.py` — the `AgentConfig` Pydantic model. Currently it has `voice: str = "af_heart"` (Phase 5 Kokoro). You're converting that into a structured `VoiceConfig` sub-model.
4. `src/agora/ui/voice_client.py` — `default_voice_id()`. Currently env-var-overridable hardcoded fallback. After 7.7b this becomes "look up the agent's `unmute_voice`; fall back to env var; then to the hardcoded constant."
5. `src/agora/ui/widgets/chat_widget.py` — `_start_voice_session()`. Currently it calls `default_voice_id()` with no arguments. After 7.7b it passes the agent's config.
6. `src/agora/voice/tts_client.py` — Phase 5 Kokoro client. The `voice=` parameter on `synthesize()` is what `_speak_response()` passes from the agent's voice config. Existing path; verify it still works after the model change.
7. `config/agents/` — 30 agent YAML files. Each currently carries `voice: af_heart` (a plain string). You'll be rewriting each one's `voice:` entry into the four-field block.

After reading, confirm in your first response that you understand:

- This sub-phase is **mechanical YAML editing + one Pydantic model change + two reader-side updates**. It is NOT a feature; treat it as a careful migration.
- The Phase 5 Kokoro path **must keep working** after the migration. The `default_voice` field in the new structure preserves the existing string.
- No backwards-compatibility shim. Old `voice: <string>` YAMLs become Pydantic validation errors on load — the hygiene pass migrates every one in this repo; external YAMLs outside the repo will get a clear error telling them the new shape.
- The §13 flag closes with this sub-phase.

Then proceed.

---

## Goal

After 7.7b:

- Every agent YAML in `config/agents/` carries a four-field `voice:` block per §10's spec.
- `AgentConfig.voice` is a `VoiceConfig` Pydantic sub-model, not a bare string.
- `voice_client.default_voice_id(agent_id=None)` is extended to look up the per-agent `unmute_voice` from the registry when `agent_id` is provided; the env-var override remains; the hardcoded fallback remains.
- The chat widget passes the agent's id to `default_voice_id` when starting an OPEN_MIC session.
- The §13 flag that this sub-phase closes is marked done.

What 7.7b does NOT do:

- Pick specific Kyutai voices per agent. Every `unmute_voice` field gets the same upstream default for now (per Q3 locked decision — the user is fine with all agents using the same voice). A future preferences sprint can let agents pick different Kyutai voices.
- Add a GUI for picking voices.
- E2E tests with per-agent voice (that's 7.7c).
- Touch any Phase 5 (Kokoro / Whisper) code logic — only the field-access path through the model.

---

## Locked decisions

- **Four fields per §10**, in this exact shape, on every YAML:
  ```yaml
  voice:
    mode: enabled       # "enabled" | "disabled" — gates whether the agent participates in voice mode
    default_voice: af_heart       # Kokoro voice for Phase 5 fallback
    unmute_voice: unmute-prod-website/default_voice.wav   # Kyutai voice for Phase 7 open-mic
    ack_required: true            # whether voice_ack is mandatory (parser-side enforcement)
  ```
- **Default `unmute_voice` for every agent (Q3 locked):** `"unmute-prod-website/default_voice.wav"`. Matches upstream Unmute's tts.toml `default_voice` and the current 7.6b-2 `_DEFAULT_VOICE_FALLBACK`. The user explicitly says all agents using the same voice is fine for now.
- **Default `default_voice` per agent:** whatever the current `voice: <string>` is. (Most are `af_heart`; preserve each one as-is.)
- **Default `mode`:** `enabled` for all agents. Per-agent mode-disable is a future feature; today voice mode is GUI-state, not YAML-state.
- **Default `ack_required`:** `true` for all agents. Matches the design's "ack is mandatory in voice mode" stance.
- **No backwards-compatibility shim.** The Pydantic model expects the new shape and raises validation errors for the old `voice: <string>` form. External YAMLs (if any) will see a clear migration error — desired behaviour.
- **`default_voice_id` signature:** `default_voice_id(agent_id: str | None = None, registry: AgentRegistry | None = None) -> str`. When both are provided, look up the agent's `unmute_voice`. When either is None, fall back to env then hardcoded. Default arguments stay None so existing call sites (tests, internal helpers) keep working.

---

## Out of scope

- Adding new fields to the `voice:` block beyond the four §10 fields.
- A GUI for voice picking.
- Any change to `voice_shim/` or `voice_audio/` — they don't read AgentConfig.voice directly.
- The E2E test that uses per-agent voices (7.7c).
- Modifying agent YAMLs outside `config/agents/`.

---

## Deliverables

### 1. New `VoiceConfig` Pydantic model in `src/agora/core/models.py`

```python
class VoiceConfig(BaseModel):
    """Per-agent voice configuration. See §10 of
    docs/phase7_voice_redesign.md for the canonical spec."""
    mode: Literal["enabled", "disabled"] = "enabled"
    default_voice: str = "af_heart"  # Kokoro (Phase 5 fallback)
    unmute_voice: str = "unmute-prod-website/default_voice.wav"  # Kyutai
    ack_required: bool = True
```

Then in `AgentConfig`:

```python
voice: VoiceConfig = Field(default_factory=VoiceConfig)
```

(Replaces the existing `voice: str = "af_heart"` field.)

### 2. Migrate every YAML in `config/agents/`

Rewrite each agent's `voice:` line from the existing plain string to the four-field block. Preserve the existing string value as the new `default_voice` for each agent. The other three fields take the locked defaults.

Touched files (30 in total):
```
config/agents/agora-engineering-manager.yaml
config/agents/agora-programmer.yaml
config/agents/bluewriter-engineer.yaml
config/agents/botjobs-{01..20}-*.yaml
config/agents/it-agent-dev-ops.yaml
config/agents/it-agent-engineer.yaml
config/agents/it-agent-programmer.yaml
config/agents/marketing-manager.yaml
config/agents/quantumbi-engineer.yaml
config/agents/quantumbi-programmer.yaml
config/agents/tool-proxy.yaml
```

Spot-verify: after the migration, `python -c "from agora.core.config_manager import ConfigManager; cm = ConfigManager('config/agents'); print(list(cm.load_all()))"` (or whatever the equivalent load entrypoint is) should succeed with no Pydantic errors and report all 30 agents.

### 3. `voice_client.default_voice_id` extension

Extend signature:

```python
def default_voice_id(
    agent_id: str | None = None,
    registry: AgentRegistry | None = None,
) -> str:
    """Resolve the voice ID for a session start command.

    Resolution order:
      1. Per-agent `unmute_voice` from the registry when both
         `agent_id` and `registry` are provided.
      2. AGORA_DEFAULT_VOICE_ID env var.
      3. Hardcoded fallback (upstream's default).
    """
```

Update the chat widget's `_start_voice_session` to pass `agent_id=self._agent_id, registry=self._orchestrator.registry` (or whichever attribute exposes the registry — investigate; do not refactor to introduce new attribute access).

### 4. Phase 5 Kokoro path regression check

`chat_widget._speak_response()` currently reads `self._config.voice` (which was a string) and passes it to `tts_client.synthesize(voice=voice)`. After the model change this is now `self._config.voice.default_voice`. Update the access. Run the Phase 5 PTT smoke check (manual) to verify Kokoro auto-read still works.

### 5. Tests

Add to `tests/unit/test_voice_prefs.py` (already established for voice config) or a new `tests/unit/test_voice_config.py` — your call:

- `test_voice_config_defaults_match_locked_decisions` — instantiating `VoiceConfig()` matches the four documented defaults.
- `test_agent_config_voice_is_voice_config_instance` — load any agent YAML and assert `.voice` is a `VoiceConfig`.
- `test_legacy_voice_string_raises_clear_validation_error` — feeding `voice: af_heart` (bare string) to the model raises a Pydantic error mentioning the new four-field shape.
- `test_default_voice_id_prefers_per_agent_when_registry_provided` — registry returns an agent with a non-default `unmute_voice`; `default_voice_id(agent_id, registry)` returns that voice.
- `test_default_voice_id_falls_back_to_env_when_no_registry` — env var set, no registry, returns the env value.
- `test_default_voice_id_falls_back_to_hardcoded_when_no_registry_no_env` — both unset, returns the hardcoded constant.

All YAML files must parse. Add an explicit integration smoke (not a test — a single script-style call) that loads every YAML in `config/agents/` and reports any failure.

### 6. Cleanup-flag closure

Edit `docs/phase7_voice_redesign.md` §13 — the entry that starts **"Phase 5 references in agent YAML configs (e.g., `config/agents/agora-engineering-manager.yaml`) may not yet have a `voice:` section."** Append:

**→ Closed by 7.7b / commit `<sha>`.** One-sentence summary: "All 30 agent YAMLs migrated to the four-field `voice:` block per §10; `AgentConfig.voice` is now a `VoiceConfig` sub-model."

### 7. End-of-session report

- Files changed with line counts.
- Number of YAML files migrated (should be 30).
- Confirmation that every YAML loads without Pydantic errors.
- Confirmation that the Phase 5 PTT smoke still works (operator's manual checklist step, NOT automated here — flag for the user to run).
- The exact §13 closure text written.

---

## Implementation notes

- **`Literal` import for `mode`.** `from typing import Literal`. Use a `Literal["enabled", "disabled"]` rather than an enum — simpler, fewer moving parts, and the values are stable strings.
- **YAML editing.** You can use a Python script to do the migration mechanically, but verify the diff carefully before committing. Each YAML's existing `voice: <string>` line becomes a 5-line block (the `voice:` key + four sub-keys). Preserve every other line of every YAML.
- **Don't refactor `default_voice_id`'s old callers.** Add the new args with sensible defaults. Existing test callers + existing CLI entry points + any other internal use should keep working without edits.
- **The registry parameter is optional** for testability — pass a mock registry to the test. The chat widget's real-world call will always have one.
- **Don't add `voice_id` plumbing through 5 layers** in the audio service or shim. The audio service receives the voice_id as part of the `start` command from the GUI; nothing changes about that. Only the GUI's lookup-of-which-voice-to-send changes.
- **One commit.** Conventional commit prefix `feat(config):` since the meaningful surface is the per-agent voice config now being structured.

---

## Working environment

- Same as 7.6 / 7.7a series.
- The Unmute Docker stack and shim do NOT need to be running for this sub-phase. Pure YAML + Pydantic + lookup-function work.
- Phase 5 PTT manual smoke needs the GUI + Kokoro running.

---

## Known non-issues (do NOT fix)

- `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage` — pre-existing baseline.
- Discord MCP noise — separate sprint.
- VU meter contrast + status dot polish — 7.7c.

---

## Definition of done

- 30 YAMLs migrated to the four-field `voice:` block.
- `AgentConfig.voice: VoiceConfig` lands cleanly; all YAMLs parse.
- `default_voice_id(agent_id, registry)` extended with per-agent lookup.
- Chat widget passes agent's id + registry to `default_voice_id`.
- Phase 5 Kokoro `_speak_response()` updated to read `.voice.default_voice`.
- New tests pass; full voice test suite unchanged.
- `ruff check` + `mypy src/agora/core/models.py` clean.
- §13 flag closed with the canonical note.
- One discrete commit lands.
- End-of-session report includes the migration count + Pydantic-load confirmation.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-06.*
