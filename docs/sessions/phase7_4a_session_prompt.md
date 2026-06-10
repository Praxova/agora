# Phase 7.4a — Voice Shim Skeleton + Non-Voice Path

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.4a of the Phase 7 voice redesign (first half of the 7.4 split)
**Estimated effort:** 1 session
**Predecessor:** 7.3 (per-request `voice_mode` + event-driven consumer) — all merged at 1a1a7e0
**Successor:** 7.4b (voice-mode translation + cancellation)

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — §3 (architecture diagram showing the shim's position between Unmute and the Orchestrator), §7 in full (the canonical shim spec — endpoint shape, voice-mode detection, streaming protocol, tool-call invisibility, authentication), and the 7.4 entry in §11.
2. `src/agora/core/orchestrator.py` — how `Orchestrator` is constructed and what it needs (DB, registry, bus, MCP manager). The shim instantiates its own `Orchestrator` instance (locked decision Q3).
3. `src/agora/cli/main.py` — the existing CLI structure (Click? argparse? typer?). The new `agora voice-shim` subcommand must follow whatever pattern is already in use — investigate and conform.
4. `src/agora/core/runtime.py` — recap of the `send_message_streaming` `@overload` contract from 7.3a. In 7.4a you invoke only the non-voice path (`voice_mode=False`, yields `str`). The voice path lands in 7.4b.
5. `pyproject.toml` — check for an existing `[project.optional-dependencies]` table. The §13 cleanup flag calls for a `[voice]` extra (`fastapi`, `uvicorn[standard]`) that the base install does not pull in.

After reading, confirm in your first response that you understand:

- The shim is a **separate process** from the GUI. It instantiates its own `Orchestrator`; state is shared at the Postgres + bus layer only (Q3).
- 7.4a **does not yet act on `voice_mode=true`** — parse and log the flag; always pass `voice_mode=False` to the runtime. Voice translation lands in 7.4b.
- Auth is strict: non-loopback host + no `AGORA_VOICE_SHIM_API_KEY` → refuse to start. **No `--insecure` flag, no dev override** (Q5).
- Unknown model / missing user message / `stream=false` → OpenAI-format error responses (Q6).

Then proceed.

---

## Goal

Land the shim's HTTP / SSE / CLI / auth surface end-to-end for the non-voice case. After 7.4a, any OpenAI-compatible client (TUIs, the OpenAI SDK, third-party automation) can drive Agora through `POST /v1/chat/completions`. Voice-mode translation lands on top of this foundation in 7.4b.

---

## Locked decisions (do not relitigate)

- **Q1 — shim output in voice mode: voice-channel content only.** Acted on in 7.4b; parsed-but-ignored here. Gall's law: simplest thing that works end-to-end is the right starting point.
- **Q2 — conversation history:** take only the **latest** user message from the `messages` array; ignore prior turns. The orchestrator owns its own conversation history.
- **Q3 — orchestrator boundary:** shim instantiates its own `Orchestrator` against the shared Postgres + bus. Separate process, shared persistent state.
- **Q4 — word-boundary buffering:** voice mode only. Not in 7.4a.
- **Q5 — auth:** strict enforcement at startup. No dev override.
- **Q6 — error responses:** OpenAI-format error structure (`{"error": {"message": "...", "type": "invalid_request_error", "code": "..."}}`) with appropriate HTTP status.

---

## Out of scope (do NOT do these here)

- Anything that depends on `voice_mode=true` being honored — translation, voice-channel filtering, word-boundary buffering, tool-call invisibility tests with real tool use. All 7.4b.
- Client-disconnect cancellation propagation beyond what uvicorn does by default — 7.4b.
- Display channel routing for speech-driven GUI updates — deferred entirely (7.5/7.6).
- Unmute, audio service, GUI voice integration — later sub-phases.

---

## Deliverables

### 1. New package `src/agora/voice_shim/`

Files:
- `__init__.py` — minimal.
- `server.py` — FastAPI app, the `POST /v1/chat/completions` endpoint, lifespan management for the `Orchestrator`.
- `translation.py` — OpenAI request ↔ Agora call mapping (model→agent_id resolution, messages→latest-user-prompt extraction, OpenAI-format error helpers).
- `streaming.py` — SSE chunk emission helpers (used by the non-voice path now; extended in 7.4b).
- `auth.py` — env-var API key validation + non-loopback enforcement at startup.

### 2. The endpoint

`POST /v1/chat/completions` accepting:

- Required JSON body fields: `model` (str), `messages` (list), `stream` (bool — must be true; `stream=false` → 400 with OpenAI-format error).
- Optional: `extra_body.voice_mode` (bool — parsed and **logged** at INFO but not acted on in 7.4a).
- `model` → `agent_id` lookup via the registry; unknown → 404 with OpenAI-format error (`code: "model_not_found"`).
- Latest user message extraction: scan `messages` in reverse for the most recent `role=="user"` entry; none → 400 with OpenAI-format error.
- Invoke `orchestrator.send_message_streaming(agent_id, prompt, voice_mode=False)` (always False in 7.4a).
- Stream each yielded `str` as an OpenAI-format SSE chunk:

  ```
  data: {"id":"chatcmpl-<uuid>","object":"chat.completion.chunk","choices":[{"delta":{"content":"<chunk>"},"index":0}]}\n\n
  ```

- End-of-stream: emit one final chunk with `finish_reason: "stop"` and an empty delta, then `data: [DONE]\n\n`.
- Use a stable `id` per response (e.g., `f"chatcmpl-{uuid4().hex}"`).
- `media_type="text/event-stream"` on the `StreamingResponse`.

### 3. Auth (`auth.py`)

- Read `AGORA_VOICE_SHIM_API_KEY` env var at startup.
- When set: require `Authorization: Bearer <key>` header on every request; reject missing/wrong with 401 + OpenAI-format error.
- **Startup enforcement:** if the configured host is not in `{"127.0.0.1", "localhost", "::1"}` AND the env var is unset → log a clear error and refuse to start (exit non-zero before serving any traffic). **No override flag.**

### 4. Orchestrator lifecycle

- On FastAPI startup (use the modern `lifespan` async context manager, not the deprecated `@app.on_event` form): instantiate one `Orchestrator` (with its DB, registry, bus, MCP manager) for the lifetime of the shim process.
- On shutdown: release the orchestrator following whatever the existing pattern is — investigate `core/orchestrator.py` and `cli/main.py`'s shutdown handling and conform.
- One shared `Orchestrator` instance per shim process; all requests use it.

### 5. CLI subcommand

- New file `src/agora/cli/voice_shim.py`.
- Wired into the existing CLI structure in `src/agora/cli/main.py` (investigate the pattern and follow it).
- Args: `--host` (default `127.0.0.1`), `--port` (default `8002`), `--workers` (default `1`).
- Invokes `uvicorn` programmatically to serve the FastAPI app.
- `agora voice-shim --help` should display the new subcommand alongside existing ones.

### 6. Dependencies

- Add `fastapi` and `uvicorn[standard]` under `[project.optional-dependencies.voice]` in `pyproject.toml`. If a `[voice]` extra already exists, extend it; do not duplicate.
- Base install (`pip install -e .`) must NOT pull these in. The voice extra (`pip install -e ".[voice]"`) does.

### 7. Tests (`tests/unit/test_voice_shim.py`)

Mock the `Orchestrator` following existing orchestrator-mocking patterns in `tests/unit/`. Use FastAPI's `TestClient` for HTTP-level tests.

- **Happy path:** valid request → `str` chunks streamed in order → final stop + `[DONE]` framing intact.
- **Unknown model** → 404 with OpenAI-format error body.
- **Missing user message** → 400 with OpenAI-format error body.
- **`stream=false`** → 400 with OpenAI-format error.
- **`voice_mode=true` parsed-but-ignored contract:** request includes `extra_body.voice_mode=true`; assert the mocked orchestrator's `send_message_streaming` is invoked with `voice_mode=False`. This is the load-bearing 7.4a contract.
- **Auth:** env var set + missing `Authorization` header → 401; correct `Bearer <key>` → 200; wrong key → 401.
- **Auth startup:** function-level test of the validator — host `"0.0.0.0"` + no env var → raises/exits; `"127.0.0.1"` + no env var → ok. Don't launch uvicorn in the test; test the validator directly.

### 8. Integration test

One end-to-end happy-path test against a real `Orchestrator` (the existing Postgres test DB at `postgresql://agora:agora_dev@localhost:5433/agora_test`). Follow whatever integration-test pattern already exists in `tests/integration/`. Skip gracefully if the DB isn't available. Verify SSE chunks arrive in order from a real agent invocation.

### 9. End-of-session report

- Files changed (with line counts).
- Where the orchestrator instantiation lives; confirmation that DB + bus are the shared layer and instances are per-process.
- Confirmation that `voice_mode=true` is parsed and logged but **not** acted on (the 7.4a contract).
- Auth scaffold verified by tests; CLI subcommand confirmed via `agora voice-shim --help`.
- A clear **"what works now / what 7.4b adds on top"** statement — this is the input spec for 7.4b.
- Any deviations or new §13 cleanup flags.

---

## Implementation notes

- **Gall's law.** Simplest thing that works end-to-end. The shim is a passthrough adapter in 7.4a — no premature abstractions, no cancellation machinery (uvicorn's default lifecycle is enough), no buffering. 7.4b earns the complexity.
- SSE format: `data: <json>\n\n` per chunk. Use FastAPI's `StreamingResponse(generator(), media_type="text/event-stream")`.
- OpenAI error structure shape:
  ```json
  {"error": {"message": "Model 'foo' not found", "type": "invalid_request_error", "code": "model_not_found"}}
  ```
- Keep `auth.py` self-contained so 7.4b never needs to touch it.
- Don't optimize cancellation in 7.4a. Don't try to be clever about reconnection. The shim is dumb here on purpose.

---

## Working environment

- Python 3.11+, virtualenv at `.venv/`
- After `pyproject.toml` change: `pip install -e ".[voice]"`
- Targeted: `.venv/bin/python -m pytest tests/unit/test_voice_shim.py -x -q --tb=short`
- Full unit: `.venv/bin/python -m pytest tests/unit/ -q --tb=no`
- Integration: `.venv/bin/python -m pytest tests/integration/ -k voice_shim -q --tb=short`
- Lint: `.venv/bin/ruff check src/agora/voice_shim/ src/agora/cli/voice_shim.py`
- Type check: `.venv/bin/mypy src/agora/voice_shim/`

---

## Known non-issues (do NOT fix as part of 7.4a)

Same pre-existing baseline as the 7.3 series: `test_attachments` (text/plain drift — separate ticket), `test_consolidator`, `test_tick_daemon`, `test_usage`. Note if seen; do not fix.

---

## Definition of done

- `POST /v1/chat/completions` accepts a valid non-voice request and streams OpenAI-format SSE chunks end-to-end against both mocked (unit) and real (integration) orchestrators.
- Auth scaffold operational: env-var enforcement + non-loopback startup refusal both verified.
- CLI subcommand `agora voice-shim` runs the service; `--help` shows it alongside existing subcommands.
- `voice_mode=true` parsed and logged but not yet acted on (explicitly asserted in test).
- `pyproject.toml` `[voice]` extra added; base install unchanged.
- Unit + one integration test pass; no new regressions beyond documented baseline.
- ruff and mypy clean on new files.
- End-of-session report includes the "what works now / what 7.4b adds on top" statement.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-15.*
