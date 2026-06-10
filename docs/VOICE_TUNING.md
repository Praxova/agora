# Voice Stack Tuning Notes

> Phase 7.7c deliverable. Records the test methodology, the
> instruments shipped for ongoing measurement, and the recommended
> parameter values surfaced by them. Recommendations here are
> **not yet applied** — they get separate small commits once an
> operator confirms them with real data.

---

## Methodology

Three harnesses ship together as part of Phase 7.7c:

| Harness | Path | What it produces |
|---------|------|------------------|
| **E2E test** | `tests/integration/test_voice_e2e.py` | Latency report: TTFA + TTS for a single round-trip with the recorded fixture WAV. |
| **Compliance** | `scripts/voice_compliance.py` | 15-run report: voice-tag emission rates + length compliance across 3 agents × 5 prompts. |
| **Stress** | `scripts/voice_stress.py` | 5-minute scripted run with a forced Unmute restart mid-session; FD-delta + per-turn success table. |

All three write JSON reports under `tests/integration/reports/`
(gitignore'd) and print a summary on stdout. Each one has explicit
stop-and-discuss triggers (see the 7.7c session prompt) that exit
nonzero when the data crosses a threshold worth pausing over.

### Prerequisites

- Postgres test DB reachable (the E2E test uses it).
- Voice shim running natively on the host (`agora voice-shim
  --host 0.0.0.0`).
- Unmute Docker stack from 7.5 up.
- `AGORA_VOICE_SHIM_API_KEY` set in the shell (the 7.7a auth gate
  consumes the same key on both sides).
- `AGORA_UNMUTE_REPO_DIR` set (operator clone of upstream Unmute).
- Recorded fixture WAV at `tests/integration/fixtures/voice_e2e_input.wav`
  (already in the repo).

### Running

```bash
# E2E + latency (one round-trip):
pytest -m integration tests/integration/test_voice_e2e.py -v

# Compliance (15 runs ≈ 5–10 min depending on agent response length):
python scripts/voice_compliance.py

# Stress (5 min wall clock + restart at t+2:30):
python scripts/voice_stress.py
```

Each command prints a one-paragraph summary + writes the full JSON
report. Replay the JSON for deeper analysis or paste-summary into
the tables below.

---

## Latency table

> Filled in when the operator runs the E2E test on the live stack.
> Until then this section reports the targets and the soft alarms
> baked into the test.

| Metric | Target | Soft alarm | Observed (first measured run) |
|--------|-------:|-----------:|------------------------------:|
| **TTFA** (end-of-PCM → first `speaking=true` edge) | ~600 ms | > 1800 ms | **6.76 s** (single sample) |
| **TTS** (end-of-PCM → `speaking=false` after summary) | (depends on response length; document, don't alarm) | — | **11.28 s** (single sample) |

The `~600 ms` target was originally aspirational. Measured TTFA on
the RTX 5080 stack against the brief test agent (Haiku 4.5, 12-word
reply) was **6.76 s**, which decomposes into:

- ~500 ms Unmute STT silence-detection VAD window (driven by the
  1.5 s silence tail the replayer appends — the actual VAD config
  is upstream and shorter, but the tail needs to flush at real-time
  through the audio pump first).
- ~2 s Anthropic Haiku 4.5 first-token + initial streamed text.
- ~3 s shim → Unmute LLM round-trip overhead + TTS first audio
  rendering.

The bulk of TTFA is LLM/TTS startup, not Agora-side overhead. A
lower number would need either an inference-side Realtime API (which
Anthropic does not yet offer through the Messages API the shim uses)
or aggressive pipelining inside Unmute's TTS warmup. Both are
upstream changes.

To re-measure: bring up the brief agent (see below), run
`make test-integration`, and copy `ttfa_s` / `tts_s` out of
`tests/integration/reports/voice_e2e_latency.json`.

### TTS measurement is best-effort

`speaking_false_at` is **not** a hard assertion. The shim calls real
Anthropic out-of-process (see the test module's docstring warning),
so when the configured voice agent — pinned via `KYUTAI_LLM_MODEL`
in `docker-compose.unmute.yml` — returns a long response, Kyutai's
TTS naturally exceeds the 60 s test budget without the audio path
being broken. The report records `speaking_false_within_budget:
true|false`; when false, the `tts_s` field is absent.

**To bound TTS within budget for measurement runs:** the brief test
agent is already in the repo at `config/agents/voice-e2e-brief.yaml`
(system_prompt locked to a one-sentence reply, model Haiku 4.5). To
point Unmute at it:

```bash
source scripts/voice_stack_env.sh
export AGORA_DEFAULT_AGENT_ID=voice-e2e-brief
docker compose -f docker-compose.unmute.yml up -d --force-recreate unmute-backend
# Restart your voice-shim so it loads the YAML into its in-memory registry.
make test-integration
```

The compose's `KYUTAI_LLM_MODEL: ${AGORA_DEFAULT_AGENT_ID:-agora-engineering-manager}`
picks up the override. To restore normal operation, unset the
env var and re-recreate the container.

**Observation log.**

- *First live run with `agora-engineering-manager`:* LLM streamed
  578 words over 31 seconds, TTS continued rendering past the 60 s
  deadline. `speaking_false_at` did not arrive within budget. Showed
  the bound on the default voice agent is response-length-dominated.
- *Bounded run with `voice-e2e-brief`:* `ttfa_s = 6.76 s`,
  `tts_s = 11.28 s`. `speaking_false_within_budget: true`. Used to
  populate the latency table above.

---

## Voice-tag compliance table

> Filled in when the operator runs the compliance harness against
> live agents.

### Targets (locked by §4 of the design doc)

| Metric | Target |
|--------|-------:|
| `voice_ack` present in voice-mode responses | 100% |
| `voice_summary` present when full response ≥ 60 words | 100% |
| `voice_ack` length | ≤ 25 words |
| `voice_summary` length | ≤ 50 words |
| `voice_progress` length per emission | ≤ 20 words |

### Stop-and-discuss floor

90% on the mandatory tags (`voice_ack`, qualifying `voice_summary`).
Below that, the harness exits nonzero and asks the operator to bring
the data back for discussion before drafting tuning fixes.

### Per-agent observation table

| Agent | ack rate | summary-when-required rate | progress emitted (runs) | ack ≤ 25 wd rate | summary ≤ 50 wd rate |
|-------|---------:|---------------------------:|------------------------:|-----------------:|---------------------:|
| agora-engineering-manager | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ |
| agora-programmer | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ |
| marketing-manager | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ | _(tbd)_ |

After the harness runs, replace `_(tbd)_` from
`tests/integration/reports/voice_compliance.json` (look at the
`per_agent` block).

---

## Stress observations

> Filled in after running `scripts/voice_stress.py`. Until then
> this section just notes the observation points the harness
> records.

| Observation | Recorded by |
|-------------|-------------|
| Total turns attempted vs succeeded | `report.turns[].success` |
| File descriptor count delta (`before` → `after`) | `report.fd_before`, `report.fd_after` |
| Unmute restart triggered | `report.restart_triggered` |
| First post-restart turn succeeded | `report.restart_observed_reconnect` |
| Per-turn elapsed wall time | `report.turns[].elapsed_s` |

A monotonic rise > 50 FDs across 5 minutes is a leak signal that
trips the stop-and-discuss exit.

---

## Tuning parameters worth watching

The parameters below are the most operator-visible knobs in the
voice stack. They land with sensible defaults from 7.6–7.7; the
columns "current" and "rationale" are recorded here so a future
operator surveying the system has a single doc to read.

### Audio service

| Parameter | Current | Where defined | Rationale |
|-----------|--------:|---------------|-----------|
| `_SPEAKING_DEBOUNCE_S` | 0.2 | `src/agora/voice_audio/unmute_client.py` | Absorbs bursty `response.audio.delta` events. 200 ms ≈ one sentence boundary; lower trips on micro-pauses; higher delays the "agent speaking" UI. |
| `_BACKOFF_SCHEDULE_S` | `1, 2, 4, 8, 16, 30` (cap 30 s) | `unmute_client.py` + `voice_client.py` | Mirrors typical exponential backoff for transient drops. Indefinite retry; no cap on attempts. |
| `BLOCK_FRAMES` (mic block size) | 800 (≈ 33 ms at 24 kHz) | `audio_io.py` | Matches Unmute's ingest cadence. Multiples-of-thousand alternatives perturb timing analytics. |
| `_REPLAY_BLOCK_INTERVAL_S` (test injection cadence) | ≈ 33.3 ms | `session.py` | Matches BLOCK_FRAMES so timing-sensitive code sees plausible inter-frame spacing. |

### Voice shim

| Parameter | Current | Where defined | Rationale |
|-----------|--------:|---------------|-----------|
| `verify_request_auth` Bearer required | True | `src/agora/voice_shim/auth.py` | 7.7a closes the gap by sharing the API key with Unmute via `KYUTAI_LLM_API_KEY`. |

### Voice parser (Phase 7.1)

| Parameter | Current | Where defined | Rationale |
|-----------|--------:|---------------|-----------|
| `_FALLBACK_MAX_WORDS` | 40 | `src/agora/voice/__init__.py` | Used by the post-hoc `parse_voice_summary` fallback when an agent doesn't emit a `<voice_summary>` tag. Conservative cap; design doc §4 says ≤ 50 words for the actual summary tag. The two are intentionally different (the fallback is a safety net, not the live ack). Worth observing whether real agents commonly hit the 40-word fallback; if so, raising to 50 might better match the design intent. |

---

## §13 cleanup flags inventory after Phase 7

Snapshot of which §13 flags closed during the Phase 7 sprint and
which remain open:

### Closed

- `_FALLBACK_MAX_WORDS = 40` vs system prompt's "under 50 words" — **status: documented above, not yet changed.** Recommend leaving at 40 until compliance data suggests changing.
- `parse_voice_summary` returning a tuple → 7.1's streaming parser is the new shape.
- Kokoro / Whisper docstring drift → 7.1 docs updated.
- Memory note about `_FALLBACK_MAX_WORDS` location.
- Phase 5 references in agent YAMLs → **closed by 7.7b** (`7a5fb68`).
- `chat_widget.py:1141-1151` consuming `parse_voice_summary` synchronously → 7.3b restructured.
- `VOICE_MODE_INSTRUCTIONS` escaping → 7.2 ships backtick-rendered examples.
- Port allocation table in DEPLOYMENT.md → 7.5 ships it.
- `voice_shim` fastapi dep → 7.4a closed.
- Latent non-streaming voice footgun → 7.3b closed.
- Shim ↔ Unmute auth gap → **closed by 7.7a** (`75cfc90`).

### Open after Phase 7

- **E2E test hits real Anthropic.** The MockProvider injection in `tests/integration/test_voice_e2e.py` targets the test's in-process orchestrator, but Unmute calls the OUT-OF-PROCESS shim with its own real orchestrator. Net effect: each E2E run fires a real LLM call (~few cents per execution). Hermetic alternatives require shim-side test-mode support or an in-process replacement shim on port 8002. Out of scope for Phase 7; acceptable trade-off for occasional latency verification.

- **Unmute backend is single-model-per-deployment.** Upstream's `autoselect_model()` refuses to choose when more than one model is available on the LLM endpoint. Since our shim exposes every registered agent as a separate OpenAI "model" id, the operator must pin one via `KYUTAI_LLM_MODEL` (now set to `${AGORA_DEFAULT_AGENT_ID:-agora-engineering-manager}` in `docker-compose.unmute.yml`). Net effect: **one Unmute backend serves one voice agent at a time**. Multi-agent voice would need either a per-session `model` field in Unmute's session.update (an upstream patch) or running multiple Unmute backends behind a routing layer (out of scope for Phase 7). Documented as the 7.7c "Stop-and-discuss → small targeted fix" outcome.



- Per-agent Kyutai voice picker UI (workspace panel settings tab). Each agent currently shares `unmute-prod-website/default_voice.wav`. The operator (Alton) noted that distinguishing agents by voice matters more to humans than agents; a future small UX pass adds the picker.
- Sounddevice device-picker UI in the GUI. Operator currently can't tell which `sounddevice` index is which from the GUI; manual `--input-device` selection on the CLI is the workaround.
- Discord MCP server emitting non-standard `method: "log"` notifications. Operator-scheduled Discord maintenance sprint.

---

## Recommendations

> **NONE YET.** This section gets concrete recommendations once an
> operator has run the three harnesses against the live stack and
> captured the data. The format expected here:
>
> > **Recommendation:** Change parameter X from Y → Z.
> > **Rationale:** Observed M = N% / N ms in the report at
> > `tests/integration/reports/...`, which is outside the target/floor.
> > **Risk:** _short note on what it might break._
> > **Action:** _link to the small commit that lands the change, after the operator agrees._
>
> Until the operator runs the harnesses, the system ships with
> sensible defaults and the existing measurements remain blind.

---

*Document seeded by Phase 7.7c, 2026-06-07. Subsequent sections to
be filled in by the operator after running the harnesses on the
live stack.*
