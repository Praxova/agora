# Agora + Kerux — Startup Runbook

**Purpose:** bring the full voice stack back up after a workstation reboot (or a clean start).
**Last verified against the running system:** 2026-06-20.
**The mental model:** some services auto-start (Docker, `restart: unless-stopped`); some you launch by hand (Agora app, llama-server, Kerux, the voice shim). This doc says which is which and in what order.

---

## TL;DR — the order

1. **Docker stack** (postgres + unmute STT/TTS/backend + hybrid-llm on 8081) — usually already up after reboot. Verify only.
2. **Whisper** — only if you want Push-To-Talk fallback. **Off by default** (disabled to free ~4 GB VRAM). Skip for normal duplex voice.
3. **llama-server** (Kerux's local 4B) — manual, pin `--device Vulkan0`.
4. **Kerux** server — manual.
5. **Voice shim** (Agora's Claude backend, behind Kerux's `consult_claude`) — manual.
6. **Agora app/GUI** — manual.

Then point Unmute at Kerux (one-time env, persists) and test.

---

## Port map (so nothing collides)

| Port | Service | Auto-start? |
|------|---------|-------------|
| 5433 | Postgres (`agora-postgres`) | ✅ Docker |
| 8000 | Unmute backend | ✅ Docker |
| (internal) | moshi-server STT/TTS (inside unmute stack) | ✅ Docker |
| 8002 | Agora voice shim | ❌ manual |
| 8003 | Agora audio service (spawned by the GUI) | ❌ via GUI |
| 8004 | Kerux | ❌ manual |
| 8080 | llama-server (Vulkan, the local 4B) | ❌ manual |
| 8081 | Hybrid llama-server (30B-A3B, CPU, `agora-hybrid-llm`) | ✅ Docker |
| 8880 | Kokoro TTS | (per voice setup) |

---

## Step 1 — Verify the Docker stack (usually already up)

The unmute containers and postgres are `restart: unless-stopped`, so they come back on their own after a reboot. **Verify, don't relaunch:**

```bash
docker ps --format '{{.Names}}\t{{.Status}}'
```

Expect: `agora-postgres` (healthy), `agora-unmute-backend` (healthy), `agora-unmute-tts` and `agora-unmute-stt`.

> **Known false alarm:** `agora-unmute-tts` and `agora-unmute-stt` report **"unhealthy"** — this is a broken healthcheck (the probe tooling isn't in the image), NOT a broken service. They work fine. Ignore the unhealthy flag. (Backlog item: fix the healthchecks.)

If the stack is NOT up (e.g., Docker didn't start):
```bash
cd ~/projects/agora
docker compose -f docker-compose.unmute.yml up -d
```

---

## Step 1b — Hybrid llama-server (30B-A3B, CPU) — Docker, auto-start

The hybrid brain's local model (`agora-hybrid-llm`, port 8081) is a Docker service
with `restart: unless-stopped`, so — like postgres and the moshi containers — it
**comes back on its own after a reboot. Verify, don't relaunch.** It's separate from
the Vulkan local-4B llama-server on 8080 (Step 3) and from the voice stack: its own
compose file, CPU-only, no GPU/VRAM.

```bash
docker ps --format '{{.Names}}\t{{.Status}}' | grep agora-hybrid-llm    # expect: healthy
curl -s http://localhost:8081/health                                     # → {"status":"ok"} once warm
```

First-ever bring-up (once), or if the container is missing — needs `AGORA_HYBRID_MODEL`
set (the 30B-A3B GGUF path; see `.env.example`):
```bash
cd ~/projects/agora
docker compose -f docker-compose.hybrid.yml up -d
```
> The ~18 GB model loads on CPU — the healthcheck has a 180 s `start_period`, so the
> container reads "health: starting" for up to ~3 min before it flips to "healthy".
> That's the model warming up, not a hang.

> **Ollama is no longer used by the hybrid (UG-5).** Both hybrid consumers — the
> `tool-proxy` agent (UG-2) and the FastMCP `delegate_tools` bridge (`config/hybrid.yaml`,
> UG-5) — now run on this shared llama-server (`:8081`), so the hybrid holds **one**
> model, not two (ruling H1). The `ollama.service` systemd unit can be stopped/disabled
> if nothing else on the box needs it (operator's call): `sudo systemctl disable --now ollama`.
> Leave it alone if other tools depend on `:11434`.

---

## Step 2 — Whisper PTT (OPTIONAL — skip for normal use)

Whisper is the **Push-To-Talk fallback only**. Full-duplex voice does NOT use it (it routes through the Kyutai/unmute STT). It's **disabled** because it holds ~4 GB of VRAM that the local 4B needs.

**Leave it off for normal voice + Kerux work.** Only start it if you specifically want PTT:
```bash
sudo systemctl start whisper-stt        # one session only
# do NOT `enable` it — keep it off by default so VRAM stays free for llama-server
```

Confirm it's off (the normal state):
```bash
systemctl is-active whisper-stt    # → inactive (correct)
systemctl is-enabled whisper-stt   # → disabled (correct)
```

---

## Step 3 — llama-server (the local 4B for Kerux)

Does **not** auto-start. Launch it in its own terminal (or background it). **Always pin `--device Vulkan0`** — this box has two Vulkan devices and without the pin the model may land on the Ryzen iGPU (`Vulkan1`) and run slow.

```bash
~/llama.cpp/vulkan-bin/llama-server \
  -m ~/projects/kerux/models/Qwen3.5-4B-Q4_K_M.gguf \
  -ngl 999 -c 8192 -fa on \
  --port 8080 --device Vulkan0
```

Verify it's serving and on the GPU:
```bash
curl -s http://localhost:8080/health     # → {"status":"ok"} (or similar)
nvidia-smi --query-gpu=memory.used --format=csv,noheader   # should rise ~3.2 GB vs. before
```

> This is the **prebuilt Vulkan binary** fetched during R0 — there is no build step. If the binary is missing, re-run `~/projects/kerux/scripts/kerux_r0_setup.sh`.

---

## Step 4 — Kerux server

Does not auto-start. From the Kerux repo, with its venv — source the stack-env helper first (the counterpart to Step 5's `voice_stack_env.sh`; it sets the shim upstream, the moshi engine URLs, llama-server, and `KERUX_HYBRID_AGENT=tool-proxy`, then validates):
```bash
cd ~/projects/kerux
source scripts/kerux_stack_env.sh   # exports + validates the stack wiring
uv run kerux                        # → uvicorn kerux.server:app on KERUX_HOST/KERUX_PORT (8004)
```

The shared secret matters: `KERUX_UPSTREAM_API_KEY` must equal Step 5's `AGORA_VOICE_SHIM_API_KEY` — put any non-default value in `~/projects/kerux/.env.kerux_stack` (untracked). Alternatively Kerux reads a `.env` via python-dotenv; exported vars win over `.env`. Full var surface: `~/projects/kerux/.env.example`.

Verify:
```bash
curl -s http://localhost:8004/healthz     # → {"status":"ok"}
```

---

## Step 5 — Agora voice shim (Kerux's Claude backend)

The shim is what Kerux's `consult_claude` calls (once R1.2 lands; today Kerux R1.1 handles turns locally, but the shim should be up so escalation works as soon as it's wired). Launch with the voice-stack env sourced (it sets the shim API key, default agent, force-voice-mode):

```bash
cd ~/projects/agora
source scripts/voice_stack_env.sh          # sets AGORA_VOICE_SHIM_API_KEY, AGORA_DEFAULT_AGENT_ID, etc.
uv run agora voice-shim --host 0.0.0.0 --port 8002
```

(Port 8002 is the convention; 8001 is reserved. Keep `--workers 1` unless you have a reason.)

> Sanity: the shim's auth validator runs *before* uvicorn boots — if the API key env isn't set, it exits immediately with a clear message. That's expected, not a crash.

### R6 hybrid-fallback chain — what must be up (UG-4)

Kerux's binding falls back through a chain when the bound agent goes away: **bound target → `tool-proxy` (the local 30B-A3B hybrid) → honest-unbound**. UG-4 set `KERUX_HYBRID_AGENT=tool-proxy` (kerux `.env`), so the `tool-proxy` rung is now live. For that rung to actually *answer* (rather than degrade past it), three things must be up when Kerux escalates:

1. **Agora voice-shim** (`:8002`, Step 5) — resolves `tool-proxy` → `get_runtime` → `HybridRuntime`. It already advertises `tool-proxy` on `/v1/models` (YAML-loaded), so Kerux's startup validation accepts it as a fallback target.
2. **`agora-hybrid-llm`** (`:8081`, Step 1b — Docker auto-start) — the 30B-A3B the HybridRuntime's `openai_compatible` provider connects to.
3. **Kerux** (`:8004`, Step 4) with `KERUX_UPSTREAM_URL` → `:8002`.

First escalation to `tool-proxy` spins up its MCP subprocesses + connects the provider (a few seconds cold; cached after). **Graceful degradation:** if the shim or hybrid-llm is down, the chain doesn't error — it simply continues to **honest-unbound** (announced by voice), never a silent stall.

> Caveat (until U-I): `tool-proxy` is a *tool* agent. Conversational fallback answers work now (the 30B-A3B answers directly; U-A's `display_text` safety-net covers untagged output). If the model calls an MCP tool mid-escalation, the tool-round gap U-I addresses can surface — acceptable, since a fallback brain answering a stranded user is overwhelmingly the conversational case.

---

## Step 6 — Agora app / GUI

Does not auto-start. The GUI spawns the audio service (8003) itself.
```bash
cd ~/projects/agora
uv run agora-gui            # GUI (gui-script: agora.ui.app:main)
# or the CLI:
uv run agora               # agora.cli.main:cli
```

> On shutdown you'll see a benign `RuntimeError: Event loop is closed` from QtAsyncio — that's the known teardown race, cosmetic, ignore it.

---

## Step 7 — Point Unmute at Kerux (one-time, persists)

The integration is a single env var: Unmute's `KYUTAI_LLM_URL` points at **Kerux (8004)**, not the shim directly. Kerux forwards/handles, and escalates to the shim when needed.

- Set `KYUTAI_LLM_URL` → `http://localhost:8004/v1` (wherever Unmute reads its LLM target — the unmute config/env).
- **Rollback** (if Kerux misbehaves): point `KYUTAI_LLM_URL` back at the shim (`http://localhost:8002/v1`). Voice returns to direct-shim behavior.

This usually persists across reboots if set in the unmute config rather than a shell export — verify after a restart that it still points at Kerux.

---

## Quick health sweep (paste-and-run)

```bash
echo "docker:"; docker ps --format '  {{.Names}}: {{.Status}}'
echo "whisper (should be inactive/disabled):"; systemctl is-active whisper-stt
echo "hybrid-llm (8081, Docker):"; curl -s http://localhost:8081/health || echo "  DOWN — start step 1b"
echo "llama-server:"; curl -s http://localhost:8080/health || echo "  DOWN — start step 3"
echo "kerux:";    curl -s http://localhost:8004/healthz || echo "  DOWN — start step 4"
echo "shim:";     curl -s http://localhost:8002/healthz || echo "  DOWN — start step 5"
echo "vram:";     nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
```

A fully-up stack for **Kerux voice work**: docker (4 containers), llama-server (8080), Kerux (8004), shim (8002), Agora GUI — with Whisper OFF and ~4.7 GB VRAM free before llama-server, ~1.4 GB free after.

---

## Notes / gotchas (learned the hard way)

- **uv, not system Python.** Both repos use `uv`-managed venvs. `uv run <cmd>` ensures the right interpreter. The box's bare `python3.11` is an unstable RC — never use it directly.
- **`hf` CLI is poisoned** (dead Blender-snap shebang). Use the `huggingface_hub` Python API for model downloads, not the `hf`/`huggingface-cli` wrapper.
- **Whisper stays disabled** by default — re-enabling it (`systemctl enable`) will silently eat the VRAM the local model needs. If voice STT works but llama-server won't fit, check that Whisper didn't come back.
- **The "unhealthy" unmute containers are fine** — broken healthcheck, working service.
- **Order matters only loosely:** Docker and llama-server should be up before Kerux/shim/GUI, but Kerux↔shim↔GUI can start in any order; they connect on demand.
