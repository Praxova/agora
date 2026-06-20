# Agora Fix — Health-Check Cost Leak (Option B) + Shutdown Timer Stop

**Target session:** Claude Code (in-codebase; this is surgical Agora work close to existing GUI/provider code — Code's deep-codebase grounding is the right fit, not greenfield Desktop).
**Project:** Agora at `/home/alton/projects/agora/`.
**File I/O:** Desktop Commander / Filesystem MCP only. Never write to the container FS.
**Predecessor context:** diagnosis report in `docs/sessions/diagnosis_messages_burst_brief.md` (the findings) and `BACKLOG.md` → "Unmetered Anthropic API Exits" (the invariant this serves). Read both first.
**Effort:** 1 session, 1–2 commits (the two halves are safely independent; commit separately).

---

## What you're fixing and why

The GUI runs a 60-second `QTimer` that health-checks every Anthropic agent by calling
`client.messages.create(model=..., max_tokens=10, messages=[{"role":"user","content":"ping"}])`
— a **billable inference call** — on an **ephemeral provider that isn't even the one
doing real work**. ~1,800 calls/hour, ~$9.50/month, and $0 in `usage_log` because the
path never touches `UsageTracker`. It's a budget-gate bypass (see the invariant in
BACKLOG.md). Plus the timer isn't stopped at shutdown, so in-flight threads fire during
Qt teardown and interleave with the (benign) `Event loop is closed` race.

**Two fixes, one session, separate commits:**

### Commit 1 (zero-risk, immediate) — stop the timers/pools at shutdown
- Add `self._health_timer.stop()` to `main_window.py` `_shutdown()` (it currently stops
  `_unread_timer`, `_bus_viewer`, `_mcp_dashboard`, etc. — `_health_timer` is simply
  missing from the sequence).
- Add the `chat_widget.py` equivalent (the `QTimer.singleShot`-driven one-shot, ~:860 —
  if it can't be "stopped" as a single-shot, guard its callback against running after
  release/teardown).
- `.shutdown(wait=False)` the `ThreadPoolExecutor`(s) in `_run_provider_health_checks()`
  (both the outer `max_workers=1` wrapper and the inner `max_workers=4` pool) so threads
  don't outlive the process.
- This commit stands alone and is safe to land even if Commit 2 needs iteration.

### Commit 2 (the real fix) — Option B: derive Anthropic status from real traffic, delete the polling
- **Remove** the Anthropic health-check polling entirely: the `_health_timer` and
  `_run_provider_health_checks()` machinery in `main_window.py`, and
  `chat_widget._check_provider_health()` with its ephemeral `create_provider()` probe.
- **Replace** the status signal: set the provider status dot **green on the first
  successful real message** (`send_message_streaming`/`send_message_blocking` completing
  normally — i.e., a `MESSAGE_DONE` without exception) and **red on a message exception**.
  The proof the provider is up is that it just answered. Status reflects the *runtime's
  actual provider*, not a phantom ephemeral one.
- **Keep untouched:** the Ollama health check in `hybrid_panel.py` (`HybridPanel.refresh()`,
  10s) — it hits Ollama's free `/api/show`, is not part of this leak, and is fine as-is.
- Accept the tradeoff explicitly: between real messages the dot shows last-known state.
  For a single-operator tool this is correct, not a regression — document it in a code
  comment so a future reader doesn't "fix" it back into polling.

## Required reading (before code)
1. `docs/sessions/diagnosis_messages_burst_brief.md` — the full diagnosis (callers, cost, bypass).
2. `BACKLOG.md` → "Unmetered Anthropic API Exits Bypass the Budget Gate" — the invariant.
3. `src/agora/ui/main_window.py` — `_initialize()` (timer start), `_run_provider_health_checks()` (648–710), `_shutdown()` (the teardown sequence missing `_health_timer`).
4. `src/agora/ui/widgets/chat_widget.py` — `_check_provider_health()` (~:860) and where status/the dot is set on message completion.
5. `src/agora/providers/anthropic_provider.py` — `health_check()` (112–126), and the real call sites `send_message_streaming`/`send_message_blocking` where success/exception is already known.
6. `src/agora/ui/widgets/hybrid_panel.py` — confirm the Ollama check is separate; leave it alone.

Confirm in your first response: (a) you understand B *removes* polling rather than making it cheaper, and why (the ephemeral probe checks the wrong object); (b) the two commits are independent; (c) what status-setting hook you'll use on message success/failure. Then proceed.

## Out of scope
- The broader unmetered-exit audit (that's the cross-cutting economics track — this fix is one instance; don't try to find them all here, but if you trip over another direct `client.messages.create()` outside the runtime while working, NOTE it in your report).
- Model-availability verification. B confirms reachability, not "this model exists." If that's wanted it's a separate deliberate feature (check once at agent load, not poll) — out of scope here; flag it if you think it matters.
- The benign `QtAsyncio` `aiosqlite`/Qt teardown race — leave it; Commit 1 reduces its log noise as a side effect but the race itself is known/cosmetic.
- Prompt caching, voice budget-gating (separate tracks).

## Verification
- `grep -rn "messages.create\|client.messages" src/agora/ --include="*.py"` after Commit 2 → the only remaining hits are inside the runtime's real send paths (and `health_check()` itself if you leave the method defined-but-unused; if so, note it for later removal). No GUI/timer path calls it.
- Full `pytest tests/` — same pre-existing failure set as baseline (`test_attachments`, `test_consolidator`, `test_tick_daemon`, and any the M-series deferred), minus nothing you broke. Fix any test that asserted the old health-check behavior.
- Manual (Alton): start GUI → select an agent → send one message → dot goes green on success. Shut down → no burst of `/v1/messages` in the logs, no health threads firing during teardown.

## Report back (paste to the architecture thread)
- Files changed per commit; both commit hashes.
- The status hook you used (where green/red is now set) and confirmation the ephemeral-provider probe is gone.
- `grep` result for `messages.create` call sites post-fix.
- Whether `AnthropicProvider.health_check()` is now dead code (kept/removed?).
- Any *other* unmetered Anthropic call path you noticed (feeds the cross-cutting audit).
- Test results; any test you had to update.
