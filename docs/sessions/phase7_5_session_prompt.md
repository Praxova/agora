# Phase 7.5 — Unmute Docker Stack

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.5 of the Phase 7 voice redesign (single session, no split)
**Estimated effort:** 1 session — mostly research + Docker configuration + docs
**Predecessor:** 7.4 (voice shim) — merged at 86c2518; the shim is callable via `agora voice-shim`
**Successor:** 7.6a (audio I/O service); 7.6+ work begins in a fresh session with a continuation seed

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — §3 (architecture diagram: where Unmute sits relative to the shim), §5 (Unmute integration details — the OpenAI-Realtime semantics, the protocol shape), the 7.5 entry in §11, §12 R1 (Unmute version pinning rationale), and §13's port-allocation note.
2. `docker-compose.yml` (existing, at repo root) — to confirm the project's compose conventions (service-name style, env-var patterns, volume conventions, healthcheck style). Conform to whatever's already there.
3. `docs/DEPLOYMENT.md` — to see where and how new deployment sections are written. The voice-stack section appends here, not into a new doc.
4. **Upstream research at execution time** — read Unmute's GitHub README and docker-compose examples, Kyutai's STT/TTS image documentation on Docker Hub, and current healthcheck endpoint documentation. Treat the design doc's `KYUTAI_LLM_URL` env-var name and any other Unmute-protocol details as **plausible but not authoritative** — verify against current upstream before pinning.

After reading, confirm in your first response that you understand:

- 7.5 is **research + configuration + docs**, not software engineering. The shim (7.4) is the codebase touchpoint; you do not modify the shim here.
- The shim stays **native on the host** (called via `agora voice-shim`), not containerized. Unmute reaches it via `host.docker.internal` from inside its container.
- The shim must be running **before** the Unmute stack starts (otherwise Unmute's LLM-target healthcheck will fail).
- This is a Linux host with NVIDIA GPU (RTX 5080, 16 GB VRAM, Ubuntu 24.04). `host.docker.internal` requires explicit configuration on Linux Docker.

Then proceed.

---

## Goal

Stand up the Unmute + Kyutai STT + Kyutai TTS Docker stack locally on Alton's RTX 5080 workstation, pointed at the existing voice shim, with operator-runnable verification. After 7.5: `docker compose -f docker-compose.unmute.yml up` brings a working voice frontend online; `scripts/voice_stack_smoke.sh` confirms it; DEPLOYMENT.md tells the operator how to use it.

---

## Locked decisions (do not relitigate)

- **Q1 — version pinning:** Pin to specific image tags **plus** record the resolved SHA digest in a comment above each image line. Tags for readability; SHAs for reproducibility. (§12 R1: Unmute is young software; pin to a known release.)
- **Q2 — voice cloning samples directory:** Mount source is `${AGORA_VOICE_SAMPLES_DIR:-./voice_samples}` via compose env-var substitution. Default is repo-relative; production paths overridable via the env var. Mount target is whatever Unmute actually expects inside the container — confirm against upstream.
- **Q3 — no CLI wrapper:** No `agora voice-stack up/down`. Operators run `docker compose -f docker-compose.unmute.yml up` directly. Document the commands; don't wrap them.
- **Q4 — verification depth:** Manual checklist in DEPLOYMENT.md **plus** a `scripts/voice_stack_smoke.sh` (~30–50 lines, curl + jq or similar) that pings each service's healthcheck. No automated integration test against the Docker stack in 7.5; that lives in 7.7.
- **Q5 — agent YAML voice config:** **Not in 7.5.** The §13 flag about bulk-adding `voice:` sections to existing agent YAMLs is deferred to a hygiene pass before 7.7 (E2E). 7.5 stays focused on Unmute infrastructure.
- **Q6 — shim containerization:** **Not in 7.5.** The shim stays native on the host. Dev workflow wins out (no rebuild on shim changes); `extra_hosts` handles the cross-boundary networking. Revisit for production deployment later.
- **Q7 — healthcheck endpoints:** Research at execution time, document what you found in the end-of-session report. Don't guess.

---

## Out of scope

- Audio I/O service (`src/agora/voice_audio/`) — 7.6a.
- GUI voice UX (mic toggle, VU meter, voice tag display preference) — 7.6b.
- End-to-end automated testing — 7.7.
- Bulk-adding `voice:` sections to existing agent YAML configs — separate hygiene pass.
- Production-grade deployment (TLS, secrets management, multi-host) — out of scope for any Phase 7 work.
- Modifying anything in `src/agora/voice_shim/` — 7.4 is complete.

---

## Deliverables

### 1. `docker-compose.unmute.yml` (new, repo root)

Separate compose file (not merged into the existing `docker-compose.yml` which handles Postgres). Operators run it as `docker compose -f docker-compose.unmute.yml up`.

Three services: `kyutai-stt`, `kyutai-tts`, `unmute-backend`. For each:

- **Pinned image** with SHA in a comment immediately above:
  ```yaml
  # sha256:abc123... — resolved YYYY-MM-DD against Docker Hub
  image: kyutai/stt:0.X.Y
  ```
- **GPU access** via the compose v2.x devices reservation:
  ```yaml
  deploy:
    resources:
      reservations:
        devices:
          - driver: nvidia
            count: 1   # or "all" if confirmed needed
            capabilities: [gpu]
  ```
- **`extra_hosts`** on any service that needs to reach the host (at minimum `unmute-backend`):
  ```yaml
  extra_hosts:
    - "host.docker.internal:host-gateway"
  ```
- **Environment variables** matching whatever current Unmute expects — `KYUTAI_LLM_URL=http://host.docker.internal:8002` is the design-doc assumption; confirm the actual env-var name against upstream.
- **Volume mount** for voice samples: `${AGORA_VOICE_SAMPLES_DIR:-./voice_samples}:<container-path>` (container path confirmed against upstream).
- **Healthcheck** with realistic intervals (start period long enough for model load on a cold start; ~60–120 s is typical).
- Service `depends_on` if relevant (e.g., `unmute-backend` may need STT/TTS healthy first).

### 2. `scripts/voice_stack_smoke.sh` (new)

Bash + curl + (optionally) jq. ~30–50 lines. Steps:

1. Check the shim is reachable from the host (`curl -f http://localhost:8002/...` — if the shim doesn't expose a healthz endpoint, this is the moment to flag it; consider a 1-line addition to the shim in a separate commit, or document the limitation).
2. Check each compose-managed service's healthcheck endpoint from the host.
3. Verify Unmute can reach the shim **from inside the container** (e.g., `docker compose -f docker-compose.unmute.yml exec unmute-backend curl -f http://host.docker.internal:8002/...`) — this is the load-bearing Linux networking check.
4. Exit nonzero with a clear message on any failure; exit 0 with a one-line summary on success.

If the existing project convention favors Python scripts over bash (check `scripts/` for precedent), write `voice_stack_smoke.py` instead, same structure.

### 3. `docs/DEPLOYMENT.md` — append a new section "Voice Stack (Phase 7)"

Contents:

- **Prerequisites.** NVIDIA Container Toolkit (verify install with the standard `docker run --rm --gpus all nvidia/cuda:... nvidia-smi` check); GPU VRAM budget (~7.8 GB total for the three Unmute services); Docker compose v2+; the shim installable via `pip install -e ".[voice]"` from 7.4a.
- **Port allocation table** — single table covering all current Agora ports: Postgres 5433 (existing), Kokoro 8880 (Phase 5 fallback), Unmute backend 8000, shim 8002, audio service 8003 (reserved, 7.6a-future).
- **Startup procedure** in order: (1) Postgres up via existing compose; (2) shim native via `agora voice-shim`; (3) Unmute compose via `docker compose -f docker-compose.unmute.yml up`; (4) smoke script.
- **The `host.docker.internal` Linux gotcha** — explain why `extra_hosts: host-gateway` is required on Linux (it's a Docker Desktop convenience on macOS/Windows; Linux needs it explicit), and what symptoms surface if it's missing (Unmute healthcheck fails, shim never sees traffic).
- **Troubleshooting:** GPU passthrough verification command; image pull issues (private registry? rate limit?); healthcheck failure interpretation (which service failing means what); how to read each service's logs.
- **Pinned versions table** — mirror the SHA-comments from the compose file for at-a-glance reference.
- **Updating the pinned versions** — short procedure: bump tag, resolve new SHA via `docker pull` + `docker inspect`, update both the compose comment and the docs table, run the smoke script, commit.

### 4. End-of-session report

- Files added/changed (with line counts).
- The pinned Unmute / Kyutai versions chosen, with rationale (latest stable as of execution date; link to upstream release notes if available).
- Healthcheck endpoints discovered for each service (the Q7 research outcome) and how you verified them.
- Any **design-vs-reality mismatches** surfaced while researching upstream — e.g., if `KYUTAI_LLM_URL` isn't the actual env-var name, document what it actually is. These become §13 cleanup flags if they affect future sub-phases.
- The **manual verification checklist** for Alton to run on the RTX 5080 box: each step with the expected output (3–6 steps).
- Whether you added a `/healthz` (or equivalent) to the shim, or documented the absence as a smoke-script limitation.

---

## Implementation notes

- **This is research-first.** Spend the first part of the session reading Unmute's actual GitHub README and docker-compose examples before writing the file. Don't trust the design doc's specifics over what upstream currently says.
- **Pin everything reproducibly.** Tag + SHA in comments. No `:latest` anywhere.
- **Linux Docker gotchas are real.** `host.docker.internal:host-gateway` is the most common stumble; the next is GPU passthrough requiring NVIDIA Container Toolkit version compatibility with the host driver. Document both in troubleshooting.
- **Keep the smoke script boring.** No clever shell tricks. Curl, exit codes, clear error messages. The audience is an operator following a checklist, not a developer.
- **Compose validation** is free: run `docker compose -f docker-compose.unmute.yml config` to confirm syntax before claiming the file is done. If you have network access, you may also attempt `docker compose -f docker-compose.unmute.yml up -d` and verify locally; the actual hands-on verification on the RTX 5080 is Alton's, per the manual checklist.

---

## Working environment

- Hardware: RTX 5080 (16 GB VRAM), Ubuntu 24.04
- NVIDIA Container Toolkit assumed installed (verify; if not, document the install command in DEPLOYMENT.md)
- Docker compose v2+

---

## Known non-issues (do NOT fix as part of 7.5)

Same pre-existing baseline as the 7.3 / 7.4 series: `test_attachments` (text/plain drift), `test_consolidator`, `test_tick_daemon`, `test_usage`. Note if seen; do not fix.

---

## Definition of done

- `docker-compose.unmute.yml` exists at repo root, pinned (tags + SHA comments), GPU-enabled, with `host.docker.internal` Linux handling.
- `docker compose -f docker-compose.unmute.yml config` validates cleanly.
- `scripts/voice_stack_smoke.sh` (or `.py`) is runnable, ~30–50 lines, returns nonzero on any failure.
- `docs/DEPLOYMENT.md` has the new "Voice Stack (Phase 7)" section with prerequisites, port table, startup procedure, the `host.docker.internal` gotcha, troubleshooting, pinned-versions table, and update procedure.
- End-of-session report includes the manual verification checklist and the Q7 healthcheck-endpoint research outcome.
- No code in `src/agora/` modified except (optionally) a 1-line healthz addition to the shim — flagged separately if so.

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-15.*
