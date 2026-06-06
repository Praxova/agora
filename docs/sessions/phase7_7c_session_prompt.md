# Phase 7.7c — E2E Test + Latency + Compliance + Tuning + Polish

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.7c of the Phase 7 voice redesign (third of three sessions for 7.7; closes Phase 7)
**Estimated effort:** 1–2 sessions (split if tuning surfaces real issues — see "Stop and discuss" below)
**Predecessor:** 7.7a (auth gap closed) + 7.7b (per-agent voice YAML hygiene) — both must be merged first
**Successor:** None within Phase 7. Post-7.7 backlog items: device-picker UI; Discord MCP `method: "log"` cleanup; any tuning fixes surfaced here.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — **§11 7.7 entry** in full; **§13 Cleanup Flags** (you may close one or two during the polish work, e.g. `_FALLBACK_MAX_WORDS = 40` vs system prompt's "under 50 words" if tuning data supports it).
2. `tests/integration/test_voice_audio_e2e.py` — 7.6a-2's pattern: in-process fake Unmute + real ControlServer + real Session + real UnmuteClient. You will NOT use the fake Unmute here; you will use the real Docker stack. But the test structure (skip-on-stack-down, predicate-based event collection, timing assertions) is the right shape to mirror.
3. `tests/integration/test_voice_shim_e2e.py` — 7.4a's pattern: real Orchestrator + Postgres test DB + MockProvider. You'll reuse the MockProvider injection trick so 7.7c's E2E test costs zero Anthropic tokens.
4. `tests/conftest.py` — find `MockProvider`, the test DB setup, and the skip-when-Postgres-unreachable pattern.
5. `src/agora/voice/streaming.py` — `StreamingVoiceParser` + event types. The compliance measurement reads voice tag emission off the runtime's event stream.
6. `src/agora/voice/__init__.py` — the `_FALLBACK_MAX_WORDS = 40` constant + `parse_voice_summary` fallback behaviour. Possibly a tuning target.
7. `src/agora/ui/widgets/vu_meter.py` + `src/agora/ui/widgets/chat_widget.py` — the polish targets (VU meter empty-state contrast, `● connected` status-dot colour).
8. `tests/integration/fixtures/voice_e2e_input.wav` — the recorded user audio fixture. **Note:** 44.1 kHz stereo 16-bit PCM, ~530 KB. The test must resample to 24 kHz mono int16 before feeding the audio service (Unmute's expected ingest format per `docs/phase7_voice_audio_protocol.md` §13).

After reading, confirm in your first response that you understand:

- 7.7c is the **final Phase 7 sub-phase**. After this, Phase 7 is done; the voice redesign closes out.
- The E2E test runs against the **real Unmute Docker stack + real shim + real audio service + real GUI plumbing** with only the LLM provider mocked (to keep the test free + deterministic).
- "Tuning" means **observed values + recommendations in a new `docs/VOICE_TUNING.md`** — NOT shipping the recommended changes. If the measurements suggest, say, `_FALLBACK_MAX_WORDS` should change, document the recommendation; don't change the constant in 7.7c (separate small commit later if at all).
- The polish items (VU meter, connected-dot) are **small** — together ~10 lines. Don't expand polish into a broader UX refactor.
- If voice-tag compliance < 90% **OR** measured first-audio latency exceeds 3× the design target (~600 ms) **OR** the stress test reveals a leak, **stop and report** in chat before drafting any tuning fix. A fix may warrant a separate 7.7d session rather than being bundled here.

Then proceed.

---

## Goal

After 7.7c:

- A live E2E integration test exists under `tests/integration/test_voice_e2e.py` that:
  1. Brings up Postgres, voice shim, audio service, Unmute Docker stack.
  2. Feeds `tests/integration/fixtures/voice_e2e_input.wav` to the audio service via the control WebSocket.
  3. Asserts a final transcript reaches the GUI client; asserts a `speaking=true` edge fires from the agent's TTS audio.
  4. Captures timestamps at each protocol boundary and writes them into the test output / a JSON report.
- `docs/VOICE_TUNING.md` exists with measured numbers + observations + recommendations.
- Voice-tag compliance numbers exist for 3 agents × 5 prompts (15 runs), tabulated in `VOICE_TUNING.md`.
- Stress-test results exist: 5-minute scripted conversation + mid-session forced Unmute restart, observations in `VOICE_TUNING.md`.
- Small operator-facing polish: VU meter has a faint baseline so "live but quiet" reads differently from "off"; `● connected` status dot tints green when the connection is alive.
- Phase 7 progress in `docs/phase7_voice_redesign.md` (the bottom of §11 or wherever the per-sub-phase status table lives) reflects 7.7 = ✅ Complete.

What 7.7c does NOT do:

- Ship tuning changes the measurements suggest (recommendations only).
- Device-picker UI for sounddevice (backlog).
- The Discord MCP `method: "log"` fix (backlog).
- A general voice-mode preferences UI.
- Anything that requires re-running 7.7a or 7.7b.

---

## Locked decisions

- **E2E flavour:** live stack, mocked LLM provider via the existing `MockProvider` injection trick from `test_voice_shim_e2e.py`. Marked `pytest.mark.integration` (or whatever the project's integration-test marker is — check `pytest.ini`/`pyproject.toml`); excluded from default `make test`.
- **Recorded user audio:** `tests/integration/fixtures/voice_e2e_input.wav`, **resampled to 24 kHz mono int16** inside the test before feeding the audio service. Use `numpy` + a simple decimation/interpolation or `scipy.signal.resample` — do not add `librosa` or other heavy deps. If pure numpy resampling produces unacceptable artefacts, `sphn` (already a dep via the moshi server) is acceptable.
- **Latency measurements** — exactly two, both at the protocol level via the test's WebSocket frame timestamps:
  - **TT-First-Audio (TTFA):** `speech_stopped → first speaking=true edge`. Target ~600 ms per design doc §1; 3× that is the soft alarm.
  - **TT-Summary (TTS):** `speech_stopped → first speaking=false edge after voice_summary content`. Target depends on response length; no fixed alarm — observe and document.
  - No code instrumentation. Just timestamps in the test, written to the report.
- **Compliance scope:** 3 agents × 5 prompts each.
  - Agents: `agora-engineering-manager`, `agora-programmer`, `marketing-manager` (representative spread).
  - Prompts: 2 single-turn (no tool calls), 2 multi-turn (one tool call each), 1 multi-turn (>= 3 tool calls — exercises `voice_progress`).
  - Metrics per run: `voice_ack` present? (mandatory); `voice_summary` present? (mandatory when full response ≥ 60 words); `voice_progress` count (informational); ack word-count (under 25 target); summary word-count (under 50 target).
  - Tabulated in `VOICE_TUNING.md`. No auto-fail on < 100% — log and discuss.
- **Stress test:** **5 minutes**, scripted as a Python harness that:
  - Replays the WAV every ~20 s for 15 turns.
  - At minute 2.5, forces an Unmute restart: `docker compose -f docker-compose.unmute.yml restart unmute-backend`.
  - Asserts the audio service emits `reconnecting → connected` status events; the next turn after reconnect completes successfully.
  - Verifies no orphaned subprocesses or file-descriptor growth (compare `lsof -p <gui_pid> | wc -l` before/after).
- **Tuning doc:** `docs/VOICE_TUNING.md`, sections:
  1. Methodology (which test produced which numbers; how to reproduce).
  2. Latency table — TTFA + TTS observed across N runs.
  3. Voice-tag compliance table — 15 rows.
  4. Stress-test observations — reconnect timing, FD count, any anomalies.
  5. Recommendations — concrete parameter changes (if any), each with a one-line rationale tied to a measurement.
- **Polish: VU meter empty-state.** In `vu_meter.py`, when `active=True` AND `level == 0.0`, paint a 1-px-tall horizontal line at the vertical centre of the inner area in a colour 1 step brighter than the background (e.g., `#374151` — already defined as `_INACTIVE_COLOR`; reuse). Reads as "live but quiet" vs the previous "completely dark." 5 lines max.
- **Polish: connected status dot.** In `chat_widget._on_voice_connection_changed`, when state == `"connected"`, set `_voice_status_label.setStyleSheet("color: #10b981; padding: 0 4px;")` (green — matches OPEN_MIC button); revert to grey on any non-connected state. 5 lines max.
- **Don't ship tuning changes.** If a measurement suggests `_FALLBACK_MAX_WORDS` should be 50 instead of 40 (or whatever), DOCUMENT THE RECOMMENDATION in `VOICE_TUNING.md`. Do NOT change the constant in this commit. A separate small commit after 7.7 can land the actual change once you've agreed to it.

---

## Out of scope

- Any tuning-fix commit beyond the two small polish items.
- Device-picker UI.
- Discord MCP server fixes.
- Adding `librosa` or other audio-processing deps.
- Per-agent voice picker UI (post-Phase-7).
- Modifying the protocol spec — if the test surfaces a real protocol gap, raise in chat and we update the spec separately.

---

## Stop-and-discuss triggers

Pause execution and tell the user in chat (do NOT continue without confirmation) if any of these surface:

1. **Voice-tag compliance < 90%** for any of the three agents on the basic prompts.
2. **TTFA > 1800 ms** (3× the ~600 ms design target) consistently across runs.
3. **Stress test reveals a leak** (FD count rises monotonically; orphaned subprocesses; reconnect cycle doesn't complete).
4. **A real protocol gap** the test exposes that requires editing `docs/phase7_voice_audio_protocol.md`.

In any of those cases, gather the data into a short summary in chat, propose either "ship tuning fix here" or "split 7.7c → 7.7d for the fix" depending on size, and wait for the user's decision.

---

## Deliverables

### 1. `tests/integration/test_voice_e2e.py`

The live E2E test. Structure (mirror `test_voice_audio_e2e.py`'s skip-gracefully pattern):

```python
import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
async def voice_stack():
    """Skip if Postgres / shim / audio service / Unmute stack aren't all up."""
    # Probe each port; pytest.skip with a clear message if any are down.
    ...


class TestVoiceE2E:
    async def test_recorded_audio_round_trip(self, voice_stack):
        # 1. Open a WebSocket to the audio service control channel.
        # 2. Send start(agent_id, voice_id).
        # 3. Wait for status=connected.
        # 4. Load + resample the fixture WAV.
        # 5. Send the audio frames to the audio service (via send_audio, base64-PCM).
        # 6. Wait for transcript_final to arrive (with timestamp T0).
        # 7. Wait for speaking=true (T1) and speaking=false (T2).
        # 8. Assert: final transcript text is non-empty; speaking edges occurred.
        # 9. Write timing to a JSON report under tests/integration/reports/.
        ...
```

The audio is fed via the **audio service**, not by the test simulating sounddevice. Open a control WebSocket as the GUI does; the audio service's existing audio-from-mic path handles framing once it gets the raw PCM. (Open question to investigate during execution: the protocol spec §11 says "Audio sample data crossing the control WebSocket — the audio service handles audio I/O internally, not through this channel." If the audio service has no way to inject test PCM from outside, you'll need a small `--inject-pcm-from-stdin` style hook on `agora voice-audio` for tests. Surface this in chat before adding any such hook; it's a real design gap.)

### 2. Latency capture + report

Two timestamps per run (TTFA, TTS), captured by the test harness and written into a small JSON or TSV file under `tests/integration/reports/voice_e2e_<timestamp>.json`. The path is intentionally gitignore-able; the actual numbers go into `VOICE_TUNING.md`.

### 3. Compliance harness

A separate test (or script under `scripts/`) — your choice — that drives the 15 (3×5) compliance runs. For each run:

- Submit a prompt to the agent via the **shim** (not the audio service — STT noise would confuse the compliance signal).
- Capture the runtime's emitted `VoiceStreamEvent` sequence (instrument or scrape from logs — your call; minimise invasive instrumentation).
- Compute the metrics listed above.

Tabulate into `VOICE_TUNING.md`.

### 4. Stress harness

Under `scripts/voice_stress.py` (or similar): the 5-minute scripted run as described above. Auto-quit on any failure. Observations go into `VOICE_TUNING.md`.

### 5. `docs/VOICE_TUNING.md`

New file. Sections per locked decisions. Numbers are real (your measurements). Recommendations are concrete (parameter X observed to Y; recommend Z; rationale in one line).

### 6. Small polish edits

- `src/agora/ui/widgets/vu_meter.py`: the 5-line "faint baseline when active+silent" paint.
- `src/agora/ui/widgets/chat_widget.py`: the 5-line green-when-connected status-dot edit.

Add a small test in `tests/unit/test_voice_client.py` (or wherever VU meter tests live) verifying the paint logic doesn't crash when level=0+active. Don't write a full visual test; offscreen-Qt assertion that the widget can paint without exception is enough.

### 7. Phase 7 status update

Edit the per-sub-phase table at the bottom of `docs/phase7_voice_redesign.md` §11 (or wherever the status lives) to mark 7.7 as ✅ Complete with the closing commit's SHA. Also: any §13 flags you close during this work (e.g., the `_FALLBACK_MAX_WORDS` one) get the canonical **→ Closed by 7.7c / commit `<sha>`** annotation.

### 8. End-of-session report

- Files added/changed with line counts.
- Stop-and-discuss triggers status (none triggered, OR which one and the data).
- TTFA + TTS median values across the test runs.
- Compliance table summary (e.g., "ack: 14/15, summary: 15/15, progress: 8/15 across 3 agents").
- Stress test result: PASS / FAIL + observations.
- Whether VOICE_TUNING.md recommendations include any "must do soon" items vs "nice to have."
- Whether the existing `voice_stack_smoke.sh` still passes.
- The exact §13 closure text for any flags closed in this commit.

---

## Implementation notes

- **Stack startup is the operator's job.** The test fixture probes the ports and `pytest.skip`s when they're down. Document in the test docstring exactly which services need to be up + the command to start each.
- **MockProvider injection.** Follow the `test_voice_shim_e2e.py` pattern exactly. Don't reinvent it.
- **The PCM-injection hook (deliverable 1, footnote).** If you need to add a hook on the audio service for test PCM injection, do so as a minimal CLI flag like `--inject-pcm <path>` that bypasses the mic when set. Surface in chat first; it's an addition to a sub-phase that already shipped.
- **Resample with numpy.** A simple polyphase resample from 44100 → 24000 is ~30 lines. `scipy.signal.resample_poly` is acceptable since scipy is likely already a transitive dep; check `pyproject.toml` before adding.
- **Stress test simplicity.** Use the audio service's existing reconnect path; don't reinvent reconnection logic in the harness. Just trigger the Unmute restart and observe.
- **One or two commits.** Conventional commits: `test(voice-e2e):` for the test work + `docs(voice-tuning):` for the doc if separating, OR a single `feat(voice):` if combined. Polish edits can be their own micro-commit OR rolled in.

---

## Working environment

- Same as 7.5 / 7.6 / 7.7a / 7.7b series.
- Full voice stack must be up for the E2E test: Postgres, shim, audio service, Unmute Docker stack.
- 7.7a's auth-gap closure must be in effect — without it, the LLM call won't make it through Unmute.
- 7.7b's per-agent voice config must be in effect — agents use their YAML-declared voice for the E2E.

---

## Known non-issues (do NOT fix)

- `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage` — pre-existing baseline.
- Discord MCP noise — separate sprint.
- Sounddevice device-picker UI — post-Phase-7 backlog.
- Operator's mic routing not picking up speech (Alton's 7.6b-2 manual observation) — operator-side config issue, not GUI plumbing.

---

## Definition of done

- `tests/integration/test_voice_e2e.py` exists and passes against the live stack (or `pytest.skip`s gracefully when the stack is down).
- Latency measurements captured + written into `VOICE_TUNING.md`.
- 15 compliance runs tabulated in `VOICE_TUNING.md`.
- Stress test result documented in `VOICE_TUNING.md`.
- VU meter empty-state polish + connected-dot polish landed.
- `docs/phase7_voice_redesign.md` 7.7 status set to ✅ Complete; any §13 flags closed annotated.
- `make lint` clean. New tests pass.
- One discrete commit (or two if you split the test work from the polish) lands.
- End-of-session report includes ALL the bullets in deliverable 8.
- **Phase 7 closes.** The voice redesign is shipped.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-06.*
