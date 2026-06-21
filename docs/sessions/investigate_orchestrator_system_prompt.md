# Claude Code — Quick Investigation: Does the Agora Orchestrator Inject Its Own System Prompt?

**Target session:** Claude Code (in the **Agora** repo — this is an Agora-side question, close to the code). Sonnet is fine; this is a focused source-reading task.
**Project:** Agora at `/home/alton/projects/agora/`.
**Effort:** small — read + report. No code changes.
**Why this matters (context):** Kerux R1.2 is building `consult_claude`, which sends a request to the Agora voice shim (port 8002) → orchestrator → Claude. Kerux wants to prepend a short **Claude-facing voice instruction** ("reply in one or two short plain spoken sentences, no markdown/lists/code") so Claude's answer is voice-appropriate. **The open question: when a request hits the shim, does the orchestrator inject/override the system prompt with the target agent's own persona — or does it pass the caller's messages (including any system message) through?** The answer determines where Kerux must put its voice instruction:
- If the orchestrator **passes the system message through** → Kerux's preamble works as a system message, simple.
- If the orchestrator **overrides/injects the agent persona** → Kerux's preamble in the system slot gets discarded; it must go in the user-message channel instead, or Kerux must rely on its own post-hoc cleanup. Belt-and-suspenders.

## The question to answer definitively (with file:line evidence)

Trace what happens to an inbound request's **messages — specifically the system message** — from the moment it arrives at the voice shim until it's sent to the Anthropic API. Concretely:

1. **Entry point:** `src/agora/voice_shim/server.py` — the `/v1/chat/completions` handler (~:186) and `_handle_chat_completion` (~:271). What does it do with the inbound `messages` array? Does it pass them onward as-is, or transform them?
2. **The hand-off to the runtime/orchestrator:** follow the messages from the shim into the orchestrator / `AgentRuntime`. Where does the *agent's* system prompt (from the agent's YAML `system_prompt:` field) enter the picture? Does it **replace** the inbound system message, **prepend/merge** with it, or is the inbound system message **dropped** entirely?
3. **The final API call:** in `src/agora/providers/anthropic_provider.py` (the `send_message_streaming`/`send_message_blocking` paths, and `_build_system_param` / the `system_prompt_blocks` handling), what actually ends up in the `system` parameter sent to Anthropic? Trace one concrete inbound system message and state whether it survives to the API call.

## Specifically determine
- **Does an inbound system message in a shim request reach Anthropic, or is it overridden by the target agent's configured system prompt?** (The core question.)
- If overridden: **is there any channel by which a caller can pass instructions that DO reach Claude** — e.g., does the agent persona get *prepended* to the user's messages such that a user-role instruction survives? (This tells Kerux where to put its voice preamble.)
- Which agent does a Kerux/voice request actually target? (`AGORA_DEFAULT_AGENT_ID` / the shim's default — relevant because that agent's persona is what would override.)

## Out of scope
Any code change. Fixing or altering shim/orchestrator behavior. This is purely "read the code and report what currently happens" so Kerux R1.2 knows where to inject its voice instruction.

## Report back (paste to the architecture thread)
- **The verdict:** does an inbound system message survive to Anthropic, get merged, or get overridden? With the file:line chain that proves it.
- **If overridden:** the channel (if any) by which a caller's instruction CAN reach Claude — i.e., Kerux's options for getting "answer in short spoken sentences" to actually take effect.
- Which agent voice requests hit by default, and whether its YAML system prompt is voice-appropriate already (it may not need much from Kerux at all).
- Any surprise (e.g., the shim already does something voice-specific, or there's existing voice-mode handling).
