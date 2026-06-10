# Phase 7.7a — Shim↔Unmute Auth Gap Closure

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.7a of the Phase 7 voice redesign (first of three sessions for 7.7)
**Estimated effort:** 1 session
**Predecessor:** 7.6b-2 — GUI ↔ audio service integration (merged at `c206cde` + fixes `7808b30`, `8cb6451`)
**Successor:** 7.7b (per-agent voice YAML hygiene), then 7.7c (E2E + measurements + tuning + polish)
**Blocks:** 7.7c — without this gap closed, the LLM round-trip through Unmute 401s, so no real E2E measurement is possible.

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — §13 (Cleanup Flags), specifically the entry on **"Shim ↔ Unmute auth wiring is unwired"**. The flag documents two closure paths; you're closing it.
2. `src/agora/voice_shim/auth.py` — the shim's per-request Bearer check and the startup-safety gate. You need to understand what these enforce before deciding which closure path is cleaner.
3. `src/agora/voice_shim/server.py` — see where `verify_request_auth` is applied as a FastAPI dependency on `/v1/chat/completions`. The `/healthz` route is intentionally unauthenticated; do NOT touch that.
4. `src/agora/voice_shim/__init__.py` — the version + module docstring; lightweight.
5. `docker-compose.unmute.yml` — the compose overlay. Path (a) edits the `unmute-backend` service's environment here.
6. **Upstream research at execution time:** read enough of `${AGORA_UNMUTE_REPO_DIR}/unmute/` (the operator's clone of `kyutai-labs/unmute @ 4f1e394`) to confirm whether Unmute's OpenAI client honours the standard `OPENAI_API_KEY` environment variable. Grep for `OPENAI_API_KEY`, `openai.OpenAI(`, `AsyncOpenAI(`, or `api_key=`. This determines whether path (a) is a one-line compose edit or requires upstream changes.
7. `docs/DEPLOYMENT.md` § **Voice Stack (Phase 7)** — startup procedure. Path (a) updates the procedure to set the env var; path (b) updates it to add the `--no-auth` flag.

After reading, confirm in your first response that you understand:

- This sub-phase is **load-bearing for 7.7c**. Without it, real LLM calls through Unmute 401, so E2E measurements can't happen.
- You're closing the **§13 open flag** — either path (a) or path (b). The flag's recommendation is path (a) first; only fall back to (b) if upstream Unmute can't carry an `OPENAI_API_KEY` cleanly.
- The shim's `/healthz` route is intentionally unauthenticated and stays that way. Only `/v1/chat/completions` (and any future shim routes) need the auth gate.
- The pre-existing § Discord-MCP log-notification noise is **not yours to fix** — it's a known non-issue in the user's MCP stack.

Then proceed.

---

## Goal

After 7.7a:

- A real `POST /v1/chat/completions` request from inside the `unmute-backend` container reaches the shim with proper auth and gets a 200 streaming response (verified by the smoke command at the end of this prompt).
- The §13 open flag for the shim↔Unmute auth gap is marked **closed** with a one-line reference to what was done.
- The operator-facing startup procedure in `DEPLOYMENT.md` reflects the new requirement (whether that's "set this env var" or "pass this CLI flag").

What 7.7a does NOT do (intentionally, in 7.7c):

- The full voice round-trip with recorded audio (E2E test) — that's 7.7c.
- Latency / compliance / stress measurements — 7.7c.
- The per-agent voice YAML hygiene pass — 7.7b.
- GUI polish (VU meter contrast, status-dot colour) — 7.7c.

---

## Locked decisions

- **Path (a) first.** Spend the first ~30 min of the session investigating whether Unmute's backend honours `OPENAI_API_KEY` as the Bearer it sends to its LLM target. If yes, path (a) closes the gap with a single compose-file env addition. If upstream's client doesn't pick it up (or wires headers some other way that doesn't carry a configurable Bearer), switch to path (b).
- **Path (b) shape if needed:** a `--no-auth` flag on `agora voice-shim`'s CLI, backed by an env var `AGORA_VOICE_SHIM_NO_AUTH=1` so docker contexts can set it. When the flag/env is set:
  - `assert_startup_safe()` allows non-loopback bind without the API key.
  - `verify_request_auth()` returns immediately, accepting all requests.
  - The CLI logs a single explicit warning: `voice-shim: AUTH DISABLED (--no-auth) — dev-only mode`.
  - Loopback-bound default behaviour is unchanged.
- **Whichever path lands, §13 closes.** Update `docs/phase7_voice_redesign.md` §13's auth-gap entry to **→ Closed by 7.7a / commit `<sha>`** with one line summarising which path was chosen and why.
- **Compose env-var sourcing.** If path (a), the compose file reads `OPENAI_API_KEY` from `${AGORA_VOICE_SHIM_API_KEY}` so the same string flows through both the shim's auth-validation env var and the backend's outbound Bearer. Operator sets `AGORA_VOICE_SHIM_API_KEY` once; both sides pick it up.
- **No documentation rewrite.** Keep edits to `DEPLOYMENT.md` minimal — one or two lines in the startup-procedure step, no section restructuring.

---

## Out of scope

- The E2E integration test (7.7c).
- Per-agent voice YAML edits (7.7b).
- Latency / compliance / stress measurements (7.7c).
- VU meter and status-dot polish (7.7c).
- Modifying any Phase 5 (Kokoro, Whisper) path.
- A general FastAPI auth refactor — keep the gate exactly where it is, just modify the conditions under which it fires.

---

## Deliverables

### 1. Investigation report (in chat, before any code)

After the upstream-Unmute reading, tell the user in chat:

- Which file in upstream's `unmute/` defines the OpenAI client used for the LLM target.
- Whether it reads `OPENAI_API_KEY` from environment (the OpenAI Python SDK does this by default if no `api_key` is passed explicitly).
- Whether the client allows custom headers via env or config.
- Your **conclusion**: path (a) or path (b), with one sentence on why.

The user may push back here before you write any code.

### 2. Implementation — path (a) if chosen

- Edit `docker-compose.unmute.yml`: add `OPENAI_API_KEY: ${AGORA_VOICE_SHIM_API_KEY:?AGORA_VOICE_SHIM_API_KEY must be set so Unmute can authenticate to the shim}` to the `unmute-backend` service's `environment:` block. The `:?` form makes compose refuse to start without the var, matching the existing HuggingFace-token gate.
- `DEPLOYMENT.md` startup procedure: one extra `export` line in step 3 (the voice shim startup) explaining the env var is now consumed by both the shim AND the Unmute backend.
- No code changes to `voice_shim/`.

### 3. Implementation — path (b) if chosen

- `src/agora/voice_shim/auth.py`:
  - New module constant `NO_AUTH_ENV_VAR = "AGORA_VOICE_SHIM_NO_AUTH"`.
  - Helper `_no_auth_enabled(env)` returning bool from the env var.
  - `assert_startup_safe()`: allow non-loopback bind without API key when `_no_auth_enabled()`.
  - `verify_request_auth()`: return immediately when `_no_auth_enabled()`.
- `src/agora/cli/voice_shim.py`: add a `--no-auth` Click flag. When passed, set `os.environ[NO_AUTH_ENV_VAR] = "1"` BEFORE the startup-safety check runs. Echo a single explicit `voice-shim: AUTH DISABLED (--no-auth) — dev-only mode` warning to stderr.
- `docker-compose.unmute.yml`: not changed (path (b) doesn't touch Unmute).
- `DEPLOYMENT.md` startup procedure: replace the existing `agora voice-shim --host 0.0.0.0` line with `agora voice-shim --host 0.0.0.0 --no-auth` and note that `--no-auth` is dev-only.

### 4. Tests (both paths)

Path (a): no new tests needed (the change is compose-file-only and the smoke step exercises it end-to-end). If feasible without spinning the Docker stack, add one `tests/unit/test_voice_shim.py` regression guard that asserts the compose file declares `OPENAI_API_KEY` on `unmute-backend`.

Path (b): extend `tests/unit/test_voice_shim.py` with:

- `TestNoAuthFlag::test_no_auth_allows_non_loopback_bind_without_key`
- `TestNoAuthFlag::test_no_auth_accepts_request_without_bearer`
- `TestNoAuthFlag::test_no_auth_still_accepts_valid_bearer` (sanity — flag is permissive, not exclusive)
- `TestNoAuthFlag::test_cli_flag_sets_env_var_before_startup_check`

### 5. Cleanup-flag closure

Edit `docs/phase7_voice_redesign.md` §13 — the entry that starts **"Shim ↔ Unmute auth wiring is unwired."** — append:

**→ Closed by 7.7a / commit `<sha>`.** One-sentence summary of which path was chosen and why. If path (a), the sentence is approximately "Path (a) chosen: upstream Unmute's OpenAI client honours `OPENAI_API_KEY`, so a single compose env addition routes the shim's API key through as the Bearer." If path (b), "Path (a) infeasible because <reason>; path (b) ships a `--no-auth` flag for single-workstation dev use, documented as dev-only."

### 6. Smoke verification

Run this from the user's RTX 5080 (the smoke is the load-bearing manual step):

```bash
# 1. Full stack up (Postgres + voice shim + Unmute Docker stack)
docker compose up -d                                # Postgres
export AGORA_VOICE_SHIM_API_KEY="dev-not-real-secret"
agora voice-shim --host 0.0.0.0 &                   # path (a) or --no-auth for path (b)
export AGORA_UNMUTE_REPO_DIR=~/unmute
export HUGGING_FACE_HUB_TOKEN=<the token>
docker compose -f docker-compose.unmute.yml up -d

# 2. From INSIDE the unmute-backend container, call the shim with Bearer (or no Bearer if path b)
docker compose -f docker-compose.unmute.yml exec unmute-backend \
  curl -sS -N -X POST http://host.docker.internal:8002/v1/chat/completions \
  -H "Authorization: Bearer $AGORA_VOICE_SHIM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"agora-engineering-manager","messages":[{"role":"user","content":"Say one short sentence."}],"stream":true}' \
  | head -20
```

Expected: SSE frames stream back. If 401, the auth gap isn't actually closed.

### 7. End-of-session report

- Investigation findings (which file in upstream, which env var, why path (a) or (b)).
- Files changed with line counts.
- The exact §13 closure text written to the design doc.
- Smoke command output (first 5 SSE frames + the closing `data: [DONE]`).
- Whether the existing `voice_stack_smoke.sh` still passes end-to-end.

---

## Implementation notes

- **Don't refactor.** The auth module is intentionally small and tightly scoped. The change is additive in both paths — one new env var, or one new compose env line. Resist any urge to "tidy up while you're in there."
- **Path (a) compose edit goes through `:?`** so the compose refuses to start without the variable set. Better operator UX than a silent missing env var that surfaces later as a runtime 401.
- **Path (b) safety check.** The `--no-auth` flag MUST log loudly at CLI startup. Do not silently disable auth — the warning is the operator's only visible signal that the deployment is dev-mode.
- **Don't touch `/healthz`.** The smoke script depends on it being unauthenticated. No condition required there.
- **One commit.** Discrete and reviewable. Conventional commit prefix `feat(voice-shim):` (path b) or `feat(voice-stack):` (path a).

---

## Working environment

- Same as 7.6 series.
- The Unmute Docker stack from 7.5 must be runnable for the smoke step. If `AGORA_UNMUTE_REPO_DIR` isn't set, you can read upstream from a fresh `git clone https://github.com/kyutai-labs/unmute.git /tmp/unmute-investigation && git -C /tmp/unmute-investigation checkout 4f1e394b6c2e3bad9fd0ad2d58a8c99e1dfa5b8f`. Do not commit that path anywhere.

---

## Known non-issues (do NOT fix)

- `test_attachments`, `test_consolidator`, `test_tick_daemon`, `test_usage` — pre-existing baseline.
- Discord MCP `method: "log"` notification noise — known external MCP server issue, scheduled for a separate Discord maintenance sprint.
- VU meter dark empty state + grey "connected" dot — deferred to 7.7c polish.

---

## Definition of done

- Either path (a) or path (b) implemented and smoke-verified end-to-end (real SSE frames returned from inside the `unmute-backend` container).
- §13's auth-gap entry closed with the canonical **→ Closed by 7.7a / commit `<sha>`** note + one-sentence summary.
- `DEPLOYMENT.md` startup procedure reflects the new requirement (env var or `--no-auth` flag).
- `make lint` clean. New tests pass (path b only).
- One discrete commit lands cleanly.
- End-of-session report includes the investigation findings AND the smoke output.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-06-06.*
