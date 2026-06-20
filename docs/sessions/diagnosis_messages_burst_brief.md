# Agora Diagnosis — The `/v1/messages` Burst ("the 200s")

**Target session:** Fresh Claude Desktop session, **Sonnet 4.6** (gather + trace; mechanical hunt). **Do NOT render a verdict — report findings back to the architecture thread, which makes the benign-vs-burning-money call with Alton.** The previous explanation ("just health checks") was confidently wrong; this session's job is evidence, not reassurance.
**Project:** Agora at `/home/alton/projects/agora/`.
**File I/O:** Desktop Commander / Filesystem MCP only.
**Priority:** Higher than the next Kerux increment. This is a possible money-leak and a known budget-gate-bypass class.

---

## The observation

While Agora runs (and notably continuing *during shutdown*), the logs show a burst of:
```
[INFO] httpx: HTTP Request: POST https://api.anthropic.com/v1/messages "HTTP/1.1 200 OK"
```
firing **a few dozen times per second**. Someone previously concluded these are "health checks pinging Anthropic to confirm it's up." That explanation is suspect for two hard reasons:

1. **Frequency.** Liveness checks run every 10–60 seconds. Dozens per second is not a health check — it's a loop.
2. **Endpoint.** `/v1/messages` is the **billable inference endpoint**. A real liveness probe would hit a lightweight/models endpoint, not fire real completions. Every one of these is a paid request (or should be — see the cost anomaly below).

**Cost anomaly (important clue):** `SELECT count(*), sum(cost_usd) FROM usage_log WHERE timestamp > now() - interval '1 hour'` returned **0** after a session where these were firing. So EITHER (a) these calls happen on a code path that does NOT write to `usage_log` — which is itself the "voice/agent spend bypasses the budget gate" failure flagged in bus message `4ecbb595` — OR (b) they are genuinely zero-cost calls (and we need to understand what kind of call to `/v1/messages` costs nothing). Resolving this either/or is the heart of the task.

## What to find (gather, don't conclude)

1. **Who calls `/v1/messages` at high frequency.** Trace every code path that issues an Anthropic Messages request. Start: `grep -rn "v1/messages\|messages.create\|client.messages\|AsyncAnthropic\|Anthropic(" src/agora/ --include="*.py"`. The httpx INFO log comes from the SDK's transport — find what drives it. Look hard for: a polling loop, a retry-without-backoff, a health/keepalive timer, a connection-warmer, or something in the daemon/tick architecture firing per-iteration. The QtAsyncio "Event loop is closed" error appearing alongside suggests the GUI/async layer may be involved — check whether a Qt timer or async task is the trigger.
2. **The frequency source.** Whatever fires these, find the interval/loop that sets the cadence. Is it intended? A misconfigured `RestartSec`/poll interval? A recursive resend? Tie the dozens-per-second to a specific line.
3. **Resolve the cost anomaly.** Why does `usage_log` show 0? Two sub-questions: (a) does the calling path go through `UsageTracker.log_usage()` at all, or does it bypass it? (b) If it bypasses — that's the budget-gate hole; document exactly where the bypass is. If the calls are genuinely free, explain what kind of `/v1/messages` call costs nothing (e.g., a malformed/zero-token request that 200s without billing, or a count_tokens call mislogged). Check the actual request bodies if obtainable (httpx debug, or instrument the call site).
4. **Shutdown correlation.** The burst is visible during teardown. Determine: are these running the *whole* session (and only noticed at close), or does shutdown *trigger* a burst (e.g., a flush/drain loop, or tasks piling up as the event loop closes)? The screenshot shows them interleaved with the `QtAsyncio` close error — establish the relationship.

## Required reading
- `src/agora/core/usage.py` — `log_usage()`, `estimate_cost()` (M1 just hardened pricing here; confirm whether the burst path even reaches this).
- `src/agora/providers/anthropic_provider.py` — the actual Messages API call site(s).
- The daemon/tick architecture (`grep -rn "tick\|daemon\|poll\|interval\|asyncio.sleep\|QTimer" src/agora/ --include="*.py"` to find loops).
- `event_driven_daemon_architecture.md` / `HYBRID_ARCHITECTURE.md` in the project root — the daemon design may explain an intended polling cadence (or reveal an unintended one).
- Architecture context: bus message `4ecbb595` flagged "voice spend bypasses budget enforcement (shim → runtime directly; daily_cost_for_agent never sees it)." This burst may be the same hole or a cousin of it.

## Out of scope
Fixing it. This session **diagnoses and reports** — the fix is a separate, scoped commit once the architecture thread rules on what the right behavior is (kill the loop? add backoff? route through the budget gate? all three?). Do not also chase the benign `QtAsyncio` shutdown race (`aiosqlite`/Qt event-loop teardown) EXCEPT insofar as it's the trigger for the burst — that close-race itself is known and cosmetic.

## Report back (paste to the architecture thread)
- **The caller:** exact file/function/line that issues the `/v1/messages` requests, and the loop/timer that drives the frequency. Name the cadence source.
- **The cost verdict (evidence, not opinion):** does the path reach `log_usage()`? If not, where's the bypass? If the calls are genuinely free, what makes them free? Include the request body shape if you could obtain it.
- **Whole-session vs. shutdown-triggered:** which, with evidence.
- **Blast radius:** rough calls-per-minute, and IF these were billable at Opus/Fable rates, the implied $/hour — so Alton can judge urgency.
- **Recommended fix options** (for the architecture thread to choose among), not an applied fix.
- Anything surprising; any other untracked Anthropic call paths found along the way.
