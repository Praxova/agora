# Event-Driven Daemon Architecture

**Status:** Design — approved for implementation
**Last updated:** 2026-04-19
**Author:** Alton (CEO) and Agora Engineering Manager (Claude Opus 4.7)
**Audience:** Alton, Claude Code, future Agora contributors intimately familiar with the system
**Related docs:** [ARCHITECTURE.md](ARCHITECTURE.md), [README.md](../README.md)

---

## Table of Contents

1. [Motivation and Goals](#1-motivation-and-goals)
2. [What Exists Today](#2-what-exists-today)
3. [The Unified Event Model](#3-the-unified-event-model)
4. [Architectural Principles](#4-architectural-principles)
5. [Trigger Dispatch and Scheduling](#5-trigger-dispatch-and-scheduling)
6. [Agent Execution Lifecycle](#6-agent-execution-lifecycle)
7. [The Triage Layer](#7-the-triage-layer)
8. [Human-in-the-Loop Gating](#8-human-in-the-loop-gating)
9. [Memory: Context Continuity for Daemons](#9-memory-context-continuity-for-daemons)
10. [Rust Forward Compatibility](#10-rust-forward-compatibility)
11. [Phased Implementation Plan](#11-phased-implementation-plan)
12. [Open Questions and Deferred Decisions](#12-open-questions-and-deferred-decisions)

---

## 1. Motivation and Goals

### 1.1 The Problem

Agora's agents today are request-response: a human operator activates an agent (via CLI or GUI), the agent responds, then goes dormant until the operator returns. Inter-agent communication via the bus is driven by this same pattern — a message arrives in the `bus_messages` table and waits until the target agent is activated.

The agent tick daemon added in Phase 6 eliminated the most visible form of this friction: agents with pending bus messages now activate automatically via PostgreSQL `NOTIFY/LISTEN`, rather than requiring manual kick-starts. But the activation source is still internal — only other agents trigger wake-ups, only through the bus.

Real work happens outside Agora's boundaries. Emails arrive. Discord messages post. ServiceNow forums accumulate questions. Webhooks fire. Each of these is an event the CEO would want an appropriately scoped agent to respond to, but the current architecture has no path from an external event to an agent wake-up.

The operational consequence is that the CEO becomes the dispatcher: monitoring inboxes and forums personally, deciding which agent should respond, activating that agent manually, reviewing its output, and moving on. This does not scale. It also competes for attention against paying consulting work, which is the project's actual funding mechanism.

### 1.2 Use Cases Driving This Work

Three concrete scenarios motivate the design:

**ServiceNow forum presence.** A "virtual-CEO" agent monitors specific ServiceNow community forums, identifies posts where the IT Agent product is relevant or where the CEO's expertise would be helpful, drafts responses, and posts them after human approval. The strategic value is converting API spend into community goodwill — a reliably-helpful presence in the ServiceNow community is marketing for the IT Agent product, not direct selling.

**BlueWriter beta feedback loop.** The BlueWriter Engineering Manager agent works with a human beta tester (the CEO's daughter) via a shared Discord channel. The tester reports bugs and feature requests in Discord; the EM agent reads them, triages them, coordinates with BlueWriter's Programmer agent to investigate or fix, and reports back — all without the CEO's direct involvement in the loop.

**Generalized inbound-event response.** Agents with appropriate MCP tools respond to emails, Teams messages, and other inbound channels autonomously, within defined scope and with human approval gates where consequential. The CEO is consulted only when an agent's scope doesn't cover the situation, or when an outbound action has high-impact consequences.

These are not hypothetical. ServiceNow is an active marketing initiative. BlueWriter's Discord channel exists and is in use. The paying-consulting pressure on the CEO's time is ongoing and will continue through at least Summer 2026.

### 1.3 Goals

The architecture must deliver the following to be worth building:

1. **External events can wake specific agents** without the CEO acting as dispatcher. Events include inbound emails, Discord messages, ServiceNow forum activity, scheduled time (cron-style), and webhooks. New event sources can be added without modifying core agent or bus logic.

2. **Human-in-the-loop gating is fast enough for real use.** When an agent wants to take an outbound action requiring approval, the CEO is notified through a channel they actually check during client work — Teams specifically, because email and GUI notifications get lost. The approval decision takes seconds when the CEO is available, and the agent handles prolonged waits gracefully.

3. **API cost stays proportional to value delivered.** Polling a forum with 200 posts/day does not cost 200 cloud-LLM invocations. A local triage layer filters out irrelevant events before cloud agents see them.

4. **The Python implementation is a forward-compatible prototype, not a dead end.** Every architectural decision is made with the Rust rewrite in mind. Data models port directly; control-flow patterns map cleanly to actors and channels; no Python-idiom-specific designs that would need to be rethought in Rust.

5. **Usable by end of May 2026.** The CEO needs this working for several weeks to months before Rust arrives. Not "prototype-quality demo in 3 months" — actually carrying the load described in the use cases.

### 1.4 Explicit Non-Goals

Naming what we are not building prevents scope creep:

- **Continuous cognition.** Agents do not think continuously between wake-ups. They are event-driven daemons: they sleep, they wake in response to a trigger, they execute bounded work, they return to sleeping. The OODA-loop-style continuous agent is explicitly deferred to the Rust rewrite.

- **Many simultaneously-active agents.** Python's concurrency limits mean only one or two agents execute at a time. The dispatcher enforces this serialization. Removing the serialization is a Rust-era change.

- **Autonomous API budget management.** Agents do not decide their own spending limits or priorities. The human operator sets limits; agents operate within them.

- **Complex memory consolidation.** The autoDream-style forked-subagent memory consolidation loop is not being built. A minimal context-continuity memory layer exists to support daemons functioning across wake-ups, but that is the scope.

- **New MCP connectors.** ServiceNow and Microsoft Teams MCP servers are prerequisites for some use cases but are out of scope for this design. They are treated as abstract event sources; their construction is deferred to separate sessions.

### 1.5 The Four Subsystems

The design decomposes into four subsystems, each addressed by a subsequent section. Naming them here gives the rest of the document a shared vocabulary:

- **Trigger sources** (Section 3 and Section 4): the mechanisms by which external events enter the Agora system. A uniform event abstraction above heterogeneous source implementations.
- **Trigger dispatch** (Section 5): routing events to the correct agent, enforcing Python's single-agent-at-a-time constraint, and scheduling time-based triggers.
- **Agent execution** (Section 6): what happens from the moment an agent wakes to the moment it returns to sleep, including time and cost budgets.
- **Triage and gating** (Sections 7 and 8): the local-model filter layer that prevents cloud agents from seeing low-value events, and the human-in-the-loop approval mechanism for outbound actions.

Memory (Section 9) supports these subsystems but is not itself a subsystem in the same sense — it is state that the subsystems maintain, not a component they depend on.

### 1.6 North Star

When this design is working:

> The CEO does consulting work on their primary monitor. On their secondary monitor, Agora's dashboard shows three agents that woke in the last hour: the Virtual-CEO agent drafted a ServiceNow forum response and is waiting on approval; the BlueWriter EM processed a bug report from Discord and delegated investigation to the Programmer; an inbox-monitoring agent filed three messages as informational and surfaced one that needs the CEO's attention. A Teams notification arrives — the Virtual-CEO's draft is ready. The CEO reads it, approves with one click, and returns to client work. Elapsed attention cost: fifteen seconds.

If a proposed design decision does not serve this picture, it doesn't belong in this document.

---

## 2. What Exists Today

This section inventories the existing Agora components that the event-driven daemon architecture builds on. The goal is to make the subsequent sections additive rather than inventive — we are extending a working system, not designing one from scratch.

### 2.1 The Agent Tick Daemon

**What exists.** A background task listens on a PostgreSQL `NOTIFY` channel. When a new row is inserted into `bus_messages` with a target agent, a NOTIFY fires. The daemon wakes, looks up the target agent, and activates it — the agent reads its pending messages, processes them, and returns to dormancy.

**What it does well.** Eliminates manual kick-starts for bus-driven activation. Handles the single-agent-at-a-time constraint implicitly, because only one bus message is processed per NOTIFY. Requires no polling.

**What it doesn't do.** The only trigger it recognizes is a new bus message. It does not react to cron schedules, external HTTP events, email arrivals, or anything else outside Agora's own bus.

**Distance to what we need.** Short. The daemon's core pattern — wait for a signal, dispatch to an agent — is exactly right. We extend it by adding new ways to generate the signal: cron schedules insert bus messages on a timer, external event handlers insert bus messages when webhooks fire. The daemon itself likely needs minor changes.

### 2.2 The Bus and Supervision System

**What exists.** Bus messages persist to `bus_messages` with lifecycle states (queued, pending_approval, delivered, read, rejected). Supervised agents have their outbound messages intercepted and held in `pending_approval` until a human approves, edits, or rejects. Every approval action writes to an immutable `approval_audit` table.

**What it does well.** The lifecycle model is already correct for what we need. Pending-approval is pending-approval regardless of whether the approving human is sitting at the GUI or reading a Teams notification. The audit trail gives us accountability for autonomous agent actions.

**What it doesn't do.** Approval today flows through the GUI only. If the CEO is in a client call and not watching the GUI, pending approvals sit indefinitely. There is no out-of-band notification mechanism. This is the gap Section 8 addresses.

**Distance to what we need.** Short. The state machine is correct. What we add is a notification channel (Teams) that fires when a message enters `pending_approval`, and a return path that lets the CEO approve from Teams rather than only from the GUI.

### 2.3 The Tool-Proxy Local Agent

**What exists.** From Phase 6: a local agent backed by Ollama (Qwen or similar), with its own MCP tool access, that receives delegated tasks from cloud agents via the bus. Cloud agents delegate expensive tool operations to the local agent to save API costs, then retrieve consolidated results. The agent works as described but needs more testing.

**What it does well.** Demonstrates the architectural pattern of local-LLM-as-preprocessor for cloud agents. The result-consolidation step — turning raw local output into a form suitable for cloud agent context — already exists.

**What it doesn't do.** It's currently passive — it only acts when a cloud agent delegates to it. It doesn't actively watch event streams, it doesn't classify incoming events, and it doesn't decide which events are worth a cloud agent's attention.

**Distance to what we need.** Moderate. The tool-proxy becomes a triage agent in addition to its current role. This is a change in how it's invoked (it needs its own wake-up triggers separate from cloud-agent delegation) and a change in what it produces (classifications plus optional delegated work, rather than only delegated work results). Section 7 designs this.

### 2.4 MCP Integrations We Already Have

**Microsoft 365 email.** Via the `microsoft-mcp` server with device-code auth against praxova.ai accounts. Can read inboxes, send mail, manage drafts. Already working.

**Discord.** Via a permanent Discord MCP server. Supports read, post, reactions, thread management. Already used by the BlueWriter Discord integration.

**Distance to what we need.** These are sufficient for the email and Discord use cases. They are consumed as tools by the agents, which means we do not need to redesign anything to use them — we need to design *when* and *why* agents invoke them, which is the daemon logic in Sections 4–6.

### 2.5 MCP Integrations We Need But Don't Have

**ServiceNow community forum.** No existing MCP server. Forum activity is accessed via web scraping or ServiceNow's community API (if one exists and is usable). **Out of scope for this design; built in a separate session.**

**Microsoft Teams.** No existing MCP server. Needed for the out-of-band approval notification mechanism. The Teams MCP is a high-priority project likely to be started after Agora's event-driven work lands; it will serve multiple Praxova products (IT Agent also needs it) and deserves its own dedicated design session. **Out of scope for this design.**

**Treatment in this document.** Both are referenced as abstract event sources and action channels. Section 3's event abstraction is defined to accept future connectors without modification to core logic.

### 2.6 What We Don't Have At All

- **A scheduler.** Nothing in Agora currently fires on a cron-like schedule. Time-based triggers (wake the ServiceNow agent every 15 minutes to poll) require new infrastructure.
- **External event ingestion.** No webhook receiver, no email-arrival listener, no Discord-message-event subscriber. Agents currently only see external state by actively fetching it via MCP tools.
- **A unified event abstraction.** Each existing trigger (bus message, GUI activation) has its own code path. A uniform event model is new.
- **Out-of-band approval notification.** As noted above — Teams integration needed.
- **Per-thread conversation continuity.** The conversations table stores agent history, but it doesn't segment it by "which Discord thread is this" or "which ServiceNow post is this." Section 9 addresses this.

### 2.7 Summary of What's Net-New

To make the building task concrete:

| New thing | Scope | Section |
|---|---|---|
| Event abstraction | Data model + small dispatch layer | 3 |
| Scheduler | New subsystem, ~one module | 5 |
| External event ingestion handlers | Per-source, thin glue | 3–5 |
| Triage role for tool-proxy | Extend existing agent's role | 7 |
| Out-of-band approval notification | Hook in bus, Teams MCP client | 8 |
| Per-thread context memory | One or two tables, retrieval logic | 9 |

Everything else is extension or configuration of what already exists. The scope is intentionally narrow — the Phase 6 work did most of the heavy lifting already.

---

## 3. The Unified Event Model

This section defines the event abstraction that all subsequent sections build on. It is the single most important architectural decision in this document, because it determines how hard or easy it will be to add the next event source six months from now.

### 3.1 Why the Abstraction Matters More Than Any Specific Event Source

ServiceNow is today's need. Teams is tomorrow's. The next thing after that might be Jira, or a webhook from a CI/CD system, or a file-system watcher for an inbox folder, or a Slack workspace, or a GitHub notification stream. We don't know.

What we do know is that the specific event sources are interchangeable implementation details, but the system's behavior toward events is not. Every event — regardless of source — has to be ingested, classified, routed to an agent, processed, and potentially acted upon. If every new event source requires touching the dispatcher, the triage layer, the agent runtime, and the memory layer, we have not actually built an architecture — we have built a collection of ad-hoc integrations.

The abstraction's job is to give us a shape that every current and future event source can be squeezed into, and give the rest of the system a single thing to reason about. If we do this well, adding a new event source is a matter of writing one adapter module. If we do it poorly, every new source is a month-long project.

### 3.2 The Event Envelope

Every event entering Agora, regardless of source, takes the form of an **EventEnvelope** — a structured record with a small set of required fields and an extensible metadata bag. The envelope is the only thing the rest of the system sees; the original source-specific payload is preserved inside it but not required for routing or dispatch logic.

The required fields:

- **event_id**: unique identifier, generated on ingestion. A UUID.
- **source_type**: enum identifying which kind of source produced the event. `email`, `discord`, `servicenow`, `webhook`, `schedule`, `teams`, `bus`, and so on. New source types are added by extending the enum.
- **source_instance**: string identifying the specific instance of the source type. For email, the account address. For Discord, the channel ID. For a webhook, the endpoint that received it. This distinguishes "email from praxova.ai account A" from "email from praxova.ai account B" without requiring separate source_types.
- **received_at**: UTC timestamp of ingestion into Agora.
- **origin_at**: UTC timestamp of when the event originated at the source, if known. For emails, the sent timestamp. For scheduled events, equal to received_at. Sometimes null for webhooks.
- **thread_key**: optional string identifying the conversational thread this event belongs to. For Discord, the thread or channel ID. For email, the thread ID or subject-derived key. For ServiceNow, the forum post URL. Null for one-shot events. **This field is what makes per-thread context continuity possible in Section 9; design it right here.**
- **intended_agent**: optional agent_id if the event source knows which agent should handle it. Often null — the dispatcher decides. When present, it's a strong hint, not an override.
- **priority**: coarse priority hint (`low`, `normal`, `high`). Section 5's dispatcher uses this for ordering when multiple events are queued.
- **payload**: the source-specific data, stored as JSON. No schema enforcement at the envelope level. Consumers that understand the source_type know how to read it.
- **metadata**: additional arbitrary JSON for anything that doesn't fit elsewhere — trace IDs, upstream correlation IDs, source-specific flags.

The envelope is small, generic, and source-agnostic. Any event source that can produce values for these fields can be integrated without touching any other system.

### 3.3 Events Are Facts, Not Commands

A critical design choice: **events describe what happened in the world, not what Agora should do about it.** An email arriving is an event. "Reply to this email" is not an event — it's an action decided by an agent in response to an event.

This distinction matters because it keeps the abstraction honest. If we start smuggling "what to do" into events, we end up with a parallel command system that bypasses the bus, the supervision layer, and the audit trail. By keeping events strictly observational, we force all agent decisions to flow through the bus and the supervision layer, preserving the system's existing guarantees.

The practical test: if a field in the EventEnvelope encodes a decision rather than an observation, it doesn't belong. The `intended_agent` field passes this test because it's a hint (the source observed that this event pertains to agent X), not a decision (the source is not ordering agent X to act).

### 3.4 Ingestion and Persistence

Events are persisted on ingestion, before any routing or processing happens. A new table, `event_log`, stores envelopes in JSON form with indexed columns for event_id, source_type, source_instance, thread_key, received_at, and a processing_status field.

The processing_status field has states analogous to the bus: `received`, `dispatched`, `processed`, `ignored`, `failed`. Unlike the bus, events do not go through an approval lifecycle — the *actions agents take in response* go through approval, not the events themselves.

This matters for three reasons:

1. **Durability.** If the dispatcher crashes, no events are lost. They sit in `event_log` until the dispatcher restarts and resumes processing.
2. **Replay.** Testing a new agent or dispatch rule can replay historical events. Debugging "why didn't the ServiceNow agent respond to that post three days ago" is a database query.
3. **Audit.** We have a single source of truth for "everything Agora has seen from the outside world," separate from what it did about any of it.

**Notification emission.** Inserts to `event_log` emit a PostgreSQL `NOTIFY agora_new_event` so that the dispatcher can react without polling. This NOTIFY is emitted from Python inside `EventLog.insert()`, matching the existing tick daemon pattern rather than using a database-side trigger. The implication is a discipline rule: **inserts to `event_log` happen exclusively via `EventLog.insert()`. Direct SQL inserts bypass the notification mechanism and should not be used.** This constraint is noted in the `EventLog` class's documentation and is enforced by convention; the single-insert-path discipline also protects the dedup logic, metadata handling, and any future validation added to the insert flow.

### 3.5 Source Adapters: The Only Source-Specific Code

Each source_type has a corresponding **source adapter** — a small module whose only job is to translate source-specific input into EventEnvelopes and insert them into `event_log`. An adapter is typically a subclass of a base class with a single method:

```python
class SourceAdapter:
    def ingest(self, raw_payload) -> EventEnvelope: ...
```

The adapter knows how to parse an IMAP email, or a Discord event, or a ServiceNow scraped HTML fragment, or a webhook POST body — and it knows how to extract the envelope fields from that source's conventions. Everything downstream sees envelopes and only envelopes.

Adapters run in one of two modes:

- **Push mode:** the source notifies Agora when something happens. Webhooks, Discord gateway connections, Teams Graph notifications. The adapter listens and ingests on demand.
- **Pull mode:** the source has no notification mechanism, so Agora polls. ServiceNow forum scraping, email IMAP polling, RSS feeds. The scheduler (Section 5) invokes the adapter on a time interval; the adapter fetches, diffs against the last check, and ingests any new items.

Adapters are not responsible for deciding what to do with events, for classifying them, for deduplication beyond basic "have we seen this source-specific ID before," or for agent routing. They have one job.

### 3.6 Deduplication

External sources send duplicates. The same email appears in two IMAP polls. A webhook retries after a timeout. Discord's gateway reconnects and replays recent messages. Without deduplication, one external event could wake an agent multiple times for the same work.

Deduplication happens at the adapter level using a **source_dedup_key** — a stable, source-derived identifier stored in the envelope's metadata. For email, the Message-ID header. For Discord, the message snowflake ID. For ServiceNow, the post URL plus a content hash. The adapter checks `event_log` for an existing envelope with the same source_type and source_dedup_key before inserting a new one.

This is straightforward and handles the common case. Edge cases — a ServiceNow post that was edited, an email that was resent from a different address — require per-adapter judgment and are not part of the abstraction.

### 3.7 The Interface Between Events and the Bus

This is the connection point between the event system and everything else in Agora. When an event is ready to be dispatched to an agent, the dispatcher (Section 5) creates a bus message with:

- `source_agent`: a synthetic identifier like `event:email` or `event:servicenow`, not a real agent.
- `target_agent`: the agent the dispatcher selected.
- `message_type`: typically `notification` for one-way informational events, or `query` for events that warrant an expected response.
- `content`: a human-readable summary of the event suitable for an LLM prompt.
- `metadata`: includes the originating event_id, so the agent can pull full event details if it needs them.

The agent then processes the bus message as it would any other bus message. All existing supervision, approval, and audit machinery applies. The event system doesn't create new machinery; it creates new inputs to existing machinery.

This is the key design property: **events become bus messages at the boundary between the event system and the agent system.** The agent never sees events directly. This keeps the agent runtime unaware of the event system's existence, which is what makes the abstraction clean and what makes the Rust port straightforward.

### 3.8 Forward Compatibility

The envelope shape is deliberately minimal so that future event sources impose no redesign. The checks for whether a new source fits:

1. Can its input be normalized into the envelope's required fields? If yes, it fits.
2. Does it have a stable dedup key? If yes, deduplication works.
3. Does it operate in push or pull mode? Both are supported.
4. Can it be expressed without smuggling commands into events? If yes, the abstraction holds.

For the immediate roadmap: ServiceNow, Teams, Jira, Slack, GitHub, file-system watchers, and arbitrary webhooks all pass these checks. Where the abstraction would fail is for sources that require bidirectional real-time streaming with tight latency budgets — voice, video, live WebRTC. Those are different architectures and not relevant to Agora's current trajectory.

### 3.9 What This Section Commits To

By the end of this design:

- One `event_log` table, source-agnostic.
- One `EventEnvelope` data model.
- A `SourceAdapter` base class with a single ingestion method.
- A strict rule that agents never see raw events, only bus messages derived from events.
- A strict rule that adapters only normalize, never decide.

Everything that follows — dispatch, scheduling, triage, memory — operates on this abstraction.

---

## 4. Architectural Principles

The principles below govern every design decision in subsequent sections. When two designs both technically work, the one that better honors these principles wins. When a tempting design violates one of these principles, that's the signal to stop and reconsider rather than to make an exception.

### 4.1 Logical Concurrency, Operational Serialization

Agents are designed as if they run in parallel. Every agent has its own bus, its own memory scope, its own triggers, its own approval workflow. No agent is logically aware of another agent's execution timing.

In Python, the dispatcher enforces that only one or two agents are *actually* executing at any moment. This is an operational concession to the GIL, not a design decision. The serialization is implemented at one specific layer (the dispatcher) and at no other layer. No data model, no API surface, and no agent-facing contract assumes serialization.

The consequence: when the Rust rewrite removes the serialization, no agent code, no data model, and no upstream system has to change. Only the dispatcher's behavior changes. This is what "forward-compatible" means concretely in this document.

The corollary: do not design any optimization that depends on knowing only one agent is active. Do not write code that says "since only one agent runs at a time, we can skip locking here" or "since the bus is FIFO under serialization, we can rely on order." Both will be wrong in Rust.

### 4.2 Use the Bus, Never Around It

The existing bus already implements supervision, approval, audit, and retry. Every event-driven action — agent wake-ups, triage decisions, external event ingestion outcomes, approval requests, approval responses — flows through the bus.

This is not because the bus is the most efficient mechanism for every case. It isn't. A direct function call would often be faster. But the bus is the single place where the human can see, intercept, and audit autonomous activity. Bypassing it for "just this one path" creates a category of agent activity that escapes oversight. Once that category exists, it grows.

The discipline: if a new component is tempted to call an agent directly, redesign so it publishes to the bus instead. If a new component is tempted to maintain its own audit log, redesign to use the bus's audit. The dispatcher, the triage layer, the scheduler, and the Teams notifier all observe this rule.

**Narrow carve-out for infrastructure invocation.** Pure infrastructure components — components with no LLM, no system prompt, and no agent semantics — may be invoked directly by the dispatcher without a bus round-trip. Currently the only such component is the pull-mode source adapter (Section 5.6): the dispatcher invokes its `poll()` method when a scheduled poll event targets it. This is bounded by the constraint that infrastructure components must have no decision-making behavior; the moment a component reasons or chooses, it becomes an agent and the bus discipline applies. The carve-out exists because routing infrastructure invocation through the bus would mean using bus messages as awkward function-call wrappers, which serves no audit or supervision purpose.

### 4.3 Intelligence at the Edges, Discipline at the Core

Agents are intelligent. They can interpret hints, recover from misrouting, ask for clarification, and adapt their behavior to context. This is what makes them agents rather than scripts.

The infrastructure between agents — the dispatcher, the bus, the event log, the memory layer — is dumb on purpose. It enforces invariants, persists state, routes messages, and does not interpret content. The infrastructure does not try to predict what an agent meant or improve on what an agent decided.

This division has a practical implication for the design: when in doubt about whether something belongs in the agent or the infrastructure, push it to the agent. An agent receiving a misrouted event can recognize it and forward it via a bus message. The dispatcher trying to perfectly route every event will accumulate complexity faster than it accumulates value.

The intended_agent field discussed in Section 3 is the canonical example: it's a hint to the dispatcher, but if the dispatcher routes wrong, the receiving agent can correct it. That self-correction is cheap and natural in an agent system. In a traditional system, it would require re-routing logic; here, it requires a sentence in the agent's system prompt.

### 4.4 Idempotence Everywhere External Events Touch

External event sources will deliver duplicates. Every component that processes external events must produce the same result whether it sees an event once or many times.

The event_log's source_dedup_key handles this at ingestion. Downstream, every component must independently tolerate duplicate inputs without corrupting state. An agent woken twice for the same event must not draft two responses; it must recognize the duplicate. The triage layer scoring the same event twice must reach the same conclusion and not double-publish to the bus. The Teams notifier must not send two notifications for the same approval request.

This is not optional. The cost of getting it wrong — duplicate emails sent, duplicate forum responses, duplicate notifications to the CEO during client calls — is high enough to be embarrassing.

The discipline: every state transition in the event-driven path is keyed by a stable identifier. Inserts use unique constraints. Status updates check the current state before transitioning. Side effects (sending emails, posting to Discord) record what they sent so a retry can detect the prior send.

### 4.5 Bounded Work, Always

Every agent invocation has a time budget and a cost budget. Both are enforced. An agent that can't finish in budget either persists partial progress and exits, or signals that the work is too large and needs to be decomposed.

This principle exists because event-driven daemons that can run for unbounded time become a special kind of disaster: they consume resources invisibly, they delay other work, and they fail in ways that are hard to debug because they happen in the background while the operator is busy with something else.

Concrete budgets, established here and refined in Section 6:

- **Soft time budget per wake-up:** 5 minutes of wall-clock time. The agent receives a system warning at 4 minutes telling it to wrap up.
- **Hard time budget:** 10 minutes. The runtime terminates the agent if it hasn't finished.
- **Cost budget per wake-up:** $1.00 default, configurable per agent. Beyond this, the runtime stops issuing new API calls and instructs the agent to summarize and exit.
- **Daily cost ceiling per agent:** configurable, default $20. Beyond this, the agent stops accepting wake-ups until the next day.

These numbers are starting points, not commitments. They will be wrong on first contact with reality and will be tuned. What matters is that the budgets exist as enforced limits, not aspirational guidelines.

### 4.6 Persistent State Lives in Postgres

Every piece of state that needs to survive a process restart goes in PostgreSQL. No state lives only in memory if its loss would cause incorrect behavior on restart.

This includes: the event log, the bus, agent conversation history, approval state, scheduler state, triage decisions, per-thread memory, and the dispatcher's queue. None of these are in-memory-only.

In-memory state is allowed for: short-lived caches with explicit invalidation, ephemeral coordination structures that can be reconstructed from Postgres on restart, and observability data (metrics, logs).

The reasoning: Agora is a daemon system that needs to survive crashes, deployments, and the CEO's machine going to sleep. Postgres is already the system of record for everything else; adding more durable state to it costs nothing and adding non-durable state anywhere else creates a class of bug that is hard to find and harder to fix.

Rust forward-compatibility note: this principle ports directly. Rust's actor systems are tempted to keep state in actor memory. Resist this temptation; the actor's state is a cache of what's in Postgres, and the actor can be killed and restarted at any time. This discipline now will save significant rework later.

### 4.7 Notification, Not Interruption

Out-of-band notifications to the CEO (Section 8) are notifications, never interruptions. The CEO decides when to look at them. The system never assumes the CEO will see a notification within any specific timeframe.

This shapes the gating design substantially. An agent waiting for approval cannot block on it. The agent submits the approval request, persists its work-in-progress, and exits. When approval arrives (minutes or days later), the agent is rewoken with the approval as a new event, and resumes from the persisted state.

The principle's name is deliberate: "notification, not interruption." Real client work is the highest-priority thing happening on the CEO's machine. Agora is a tool serving that work, not a peer competing for attention. Every design decision that touches notification flows through this filter.

### 4.8 Observability Is Not Optional

Every event-driven daemon eventually does something the operator didn't expect. When that happens, the operator needs to understand what happened, why, and what state the system is in now. This requires structured logs, queryable history, and a dashboard that shows current state.

Concretely:

- Every agent wake-up records start time, trigger source, end time, completion status, cost incurred, tools called, and outputs produced.
- Every event in event_log is queryable by source, time range, and processing status.
- The dispatcher and scheduler expose their current queues and recent activity via API and GUI.
- Failed agent invocations surface to the GUI dashboard, not silently into logs.

The principle is not "we will add observability later." It is "any component built without observability is incomplete." This applies to everything in Sections 5–9.

### 4.9 The Five Words That Govern Everything

If the rest of this document gets reduced to a sticky note, it would say:

> **Bus everything. Bound everything. Persist everything.**

Bus everything: every action flows through the bus and inherits the bus's guarantees. Bound everything: every operation has a time budget, a cost budget, and a defined termination condition. Persist everything: every meaningful state lives in Postgres so the system can be restarted at any moment without loss.

These three rules generate most of the other principles by implication. When in doubt, return to them.

---

## 5. Trigger Dispatch and Scheduling

This section designs the two components that move events from the event_log to active agents: the **dispatcher** (which routes a given event to the right agent and enforces serialization) and the **scheduler** (which generates time-based events). Together they are the engine of the daemon system.

### 5.1 What the Dispatcher Is and Isn't

The dispatcher is a long-running background task whose only job is to take events from the event_log and turn them into bus messages targeted at the appropriate agent. It does not interpret event content beyond what's needed for routing. It does not invoke agents directly. It does not maintain its own queue of work — the event_log is its queue.

Concretely, the dispatcher does four things:

1. **Watch event_log for unprocessed events.** Either via PostgreSQL `LISTEN` on a notification channel that fires on new event insertions, or by polling on a short interval as a fallback. The existing tick daemon already implements the LISTEN pattern; the dispatcher reuses it.
2. **Decide which agent should handle each event.** Routing logic is small and explicit (Section 5.3).
3. **Publish a bus message to the chosen agent.** Source agent is the synthetic `event:<source_type>` identifier from Section 3.7. This handoff is the single point at which the event system and the agent system meet.
4. **Update the event's processing_status.** From `received` to `dispatched`. If routing fails (no agent can handle this event type), to `ignored` with a reason.

The dispatcher does not wait for the agent to finish. It doesn't track agent execution outcomes — that's the bus's job, via its existing lifecycle. The dispatcher's view of an event ends the moment the bus message is published.

### 5.2 Serialization Enforcement

This is the Python-specific concession from Section 4.1. The dispatcher controls how many agents are concurrently active by gating its bus publications on a count of in-flight agent executions.

The mechanism: a small in-memory counter, plus a Postgres-backed `agent_executions` table that records start and end of each agent invocation. The dispatcher's loop:

```
loop:
    wait for new events (LISTEN or short-interval poll)
    while events available and active_count < MAX_ACTIVE:
        event = pop_oldest_unprocessed_event()
        agent = route(event)
        if agent_currently_active(agent):
            requeue_for_later(event)  # don't double-wake the same agent
            continue
        publish_to_bus(event, agent)
        record_execution_start(agent, event)
        active_count += 1
    sleep_until_more_events_or_completion
```

`MAX_ACTIVE` defaults to 2 (matching the "one or two agents alive at once" constraint) and is configurable. It can be set to 1 for absolute serialization, or higher when running on Rust where it becomes essentially advisory.

The `agent_executions` table has columns: execution_id, agent_id, triggering_event_id, started_at, ended_at, status (`active`, `completed`, `failed`, `timeout`), cost_incurred. The runtime updates this table at start and end of every wake-up. The dispatcher's `active_count` is a count of rows where ended_at is null.

This table is also where Section 4.5's daily cost ceilings get enforced — a query for "sum of cost_incurred for agent X today" decides whether the dispatcher is allowed to wake X again.

### 5.3 Routing Logic

Routing decides which agent receives a bus message for a given event. The decision uses these inputs in priority order:

1. **The intended_agent hint** from the event envelope, if present. The dispatcher trusts this unless the named agent doesn't exist or is disabled.
2. **A routing rules table** — explicit (source_type, source_instance) → agent_id mappings configured per Agora installation. Example rows:
   - `(discord, channel_id_for_bluewriter_beta) → bluewriter-em`
   - `(servicenow, virtualization_forum) → servicenow-presence`
   - `(email, ceo@praxova.ai) → triage-agent`
3. **A default route per source_type** for events that match no rule. Typically the triage agent (Section 7).
4. **Failure case:** if no route exists at all, mark the event `ignored` with reason `no_route`, and log it. The CEO can review ignored events in the dashboard and add a routing rule.

This is intentionally simple. The dispatcher doesn't try to be smart about routing because Section 4.3 says intelligence belongs at the edges. If routing needs to be smart — for example, deciding which of two BlueWriter EMs handles a given Discord thread — that's the triage agent's job, not the dispatcher's. The dispatcher routes to the triage agent, the triage agent decides.

A `dispatch_rules` Postgres table holds the routing rules. Schema: rule_id, source_type, source_instance (nullable for type-wide rules), agent_id, priority (for tie-breaking), active (boolean), notes. Editable via a small admin tool or directly in SQL during early operation.

Events that fail to route are marked `ignored` with a reason code (e.g. `no_route`, `no_route_configured`, `agent_disabled`). These are not silent — Section 8 defines the out-of-band notification mechanism for surfacing ignored events to the operator on a configurable cadence, so routing gaps are discovered before they become systemic blind spots.

### 5.4 Backpressure

When events arrive faster than the dispatcher can route them — say, a burst of Discord messages or a webhook flood — the system needs to degrade gracefully rather than queue unbounded work.

Three levels of backpressure:

- **Level 1 (normal):** events accumulate in event_log with `received` status. The dispatcher works through them in priority then FIFO order. No special action needed.
- **Level 2 (saturated):** if `received` events exceed a threshold (default 100), the dispatcher logs a warning and surfaces a status indicator on the dashboard. Routing continues but the operator is informed.
- **Level 3 (overloaded):** if `received` events exceed a higher threshold (default 1000), the dispatcher pauses ingestion of `low` priority events — pull-mode adapters skip their next cycles, and push-mode adapters' events are marked `ignored` with reason `overloaded`. Higher priorities still process. The operator gets a louder dashboard alert.

These thresholds will be wrong at first and will be tuned. The point is that backpressure is built in from the start, not retrofitted after the first incident where Agora gets overwhelmed and the operator has to manually intervene.

### 5.5 The Scheduler

The scheduler generates events on a time schedule. It exists for the pull-mode case described in Section 3.5 (sources without push notifications, polled on an interval) and for periodic agent housekeeping that doesn't have an external trigger.

Architecture: a separate background task with its own Postgres table, `schedules`. Each row defines one recurring event:

- schedule_id, name, cron_expression (or simpler interval like "every 15 minutes"), source_type, source_instance, payload (a JSON template for the generated event), enabled, last_fired_at, next_fire_at, owner_agent (informational; identifies who the schedule serves).

The `cron_expression` column stores the raw user-provided expression as text — either a standard 5-field cron expression or a simple interval spec (`every N {seconds|minutes|hours|days}`, singular or plural unit allowed). The schedule expression parser distinguishes the two formats at evaluation time: it tries interval-spec parsing first via a narrow regex, falls back to croniter for cron-style, and raises on neither. Storing the raw user input rather than normalizing to a canonical form preserves what the operator actually wrote, which matters for CLI output and audit.

The scheduler loop:

```
loop:
    now = current_utc_time()
    due_schedules = SELECT * FROM schedules
                    WHERE enabled AND next_fire_at <= now
                    FOR UPDATE SKIP LOCKED
    for schedule in due_schedules:
        envelope = construct_envelope(schedule)
        insert_into_event_log(envelope)
        update schedule SET last_fired_at = now,
                            next_fire_at = compute_next(schedule, now)
    sleep until next due schedule or 60 seconds, whichever is sooner
```

The `FOR UPDATE SKIP LOCKED` is the bug-prevention mechanism flagged in our earlier conversation about Bot Jobs — it ensures multiple scheduler instances (or a scheduler restarting mid-loop) cannot fire the same schedule twice.

The events generated by the scheduler look like any other events. They go into event_log with source_type derived from the schedule, get picked up by the dispatcher, and get routed to an agent. The "wake the ServiceNow agent every 15 minutes to poll the forum" use case is one schedule row, generating events that route to the ServiceNow agent.

Cron-style scheduling is sufficient for everything in the immediate roadmap. More complex scheduling (sliding windows, conditional schedules, dynamic intervals based on activity) is deferred until a use case demands it.

### 5.6 The Two-Stage Pull Pattern

Pull-mode adapters create a small but important pattern worth naming explicitly. The flow:

1. The scheduler fires a "poll" event for, say, the email adapter at 15:00. The event has `source_type: schedule` and a payload identifying which adapter to invoke (e.g., `{"adapter": "email", "instance": "ceo@praxova.ai"}`).
2. The dispatcher routes this poll event. The routing target is a synthetic adapter identifier of the form `adapter:<name>` (e.g., `adapter:email`).
3. **The dispatcher recognizes `adapter:*` targets specially.** Instead of publishing a bus message, it looks up the adapter by name and calls its `poll()` method directly. This is the narrow carve-out from Section 4.2: adapters are infrastructure (no LLM, no decisions), so routing them through the bus would be ceremony without value.
4. The adapter fetches new content from its source and ingests each item by calling `EventLog.insert()` for each new envelope. This fires NOTIFY for each ingested item.
5. The dispatcher picks up the newly-ingested content events on its next loop iteration and routes them to real agents via normal routing rules.

This is two-stage: a poll event triggers fetching, and the fetching produces content events. The first stage is a system event (the scheduler's tick), invoking infrastructure (the adapter). The second stage is content events (things in the world the system observed), routed to agents normally.

The reason this matters: the second-stage events get full event_log treatment — dedup, persistence, retry, audit. We don't lose individual posts because the polling crashed mid-fetch; the posts that were ingested before the crash are durable. Adapters do not run as their own background daemons — they have no LISTEN loops, no lifecycle of their own. They are stateless modules invoked by the dispatcher when poll events target them. This keeps the daemon-process count bounded (scheduler + dispatcher only) while preserving adapter autonomy in their internal logic.

### 5.7 Failure Modes and Recovery

The dispatcher and scheduler can fail in three ways. Each has an explicit recovery mechanism:

- **Dispatcher process crashes mid-routing.** Recovery: on restart, scan event_log for `received` events and resume routing. Scan agent_executions for rows with `active` status and ended_at null, mark them `failed`, and decrement active_count appropriately. The event whose execution failed is re-dispatchable.

- **Agent crashes during execution.** Recovery: a watchdog (separate task or part of the dispatcher) checks agent_executions for rows where started_at + max_time_budget < now and status is still `active`. These are marked `timeout`. The triggering event is either re-dispatched to another agent (if a fallback exists) or marked `failed` for human review.

- **Scheduler misses fires while down.** Policy: when the scheduler restarts, it does NOT replay missed schedules. Each schedule's next_fire_at is recomputed from the current time forward. The reasoning: if Agora was down for 6 hours, firing 24 missed "poll ServiceNow every 15 minutes" events would create a thundering herd and produce stale data. The right behavior is to resume normal operation, and let the next ordinary fire pick up whatever accumulated externally.

This last policy is a real choice and worth flagging — some systems would prefer catch-up. For polling external sources, missing-fire-skip is correct. For scheduled outbound actions ("send the morning summary at 8 AM"), catch-up might matter. We can revisit when such use cases appear.

### 5.8 What This Section Commits To

Three new components, two new tables:

- A dispatcher background task that consumes event_log and produces bus messages, with serialization enforcement and backpressure handling.
- A scheduler background task that fires schedules and inserts events.
- A watchdog (which may be part of the dispatcher) that detects timed-out executions.
- A `dispatch_rules` table for routing configuration.
- A `schedules` table for time-based triggers.
- An `agent_executions` table for tracking concurrency and cost.

The runtime change to existing components is small: the agent runtime needs to write to agent_executions at start and end of every invocation, and the bus needs to recognize synthetic source agents like `event:email`. Everything else is additive.

---

## 6. Agent Execution Lifecycle

This section defines what happens from the moment an agent wakes to the moment it returns to dormancy. The existing agent runtime (`AgentRuntime`) already handles the "execute the LLM loop" middle. What's new is the bracketing — how the runtime integrates with the dispatcher, enforces budgets, and handles partial progress — and the contract the runtime exposes to the event-driven system.

### 6.1 The Wake-up Contract

When the dispatcher routes an event to an agent, the agent is woken via a bus message. From the agent runtime's perspective, this is indistinguishable from any other bus message — the existing pending-messages-in-system-prompt injection mechanism handles it unchanged.

What's different is the bracketing around that invocation. The dispatcher and runtime cooperate to maintain the `agent_executions` table (Section 5.2) and enforce the budgets from Section 4.5. The contract is:

- **Runtime responsibility:** before the first API call of a wake-up, insert a row in `agent_executions` with status `active`. After the wake-up completes (success or failure), update the row with ended_at, final status, and total cost_incurred.
- **Dispatcher responsibility:** only dispatch when `active_count < MAX_ACTIVE` and when the target agent's daily cost budget hasn't been exceeded.
- **Runtime responsibility:** enforce the per-wake-up budgets (time, cost) during execution and terminate gracefully when either is reached.

This is the only coupling between the runtime and the event-driven system. Everything else is either pre-existing runtime logic or event-system internals that the runtime doesn't see.

### 6.2 Budget Enforcement During Execution

Section 4.5 specified the budgets. This section specifies how the runtime enforces them.

**Time budget enforcement.** At the start of a wake-up, the runtime records start_time and computes a soft_deadline (start_time + soft_budget, default 5 minutes) and a hard_deadline (start_time + hard_budget, default 10 minutes). Between each tool call — in the loop that already exists in the runtime — the runtime checks the current time against these deadlines.

- If current time exceeds soft_deadline and no warning has been issued: inject a system message into the API messages stating "You have 1 minute remaining. Wrap up your current work, summarize progress, and use send_bus_message if you need to hand off to another agent or yourself later." Continue execution.
- If current time exceeds hard_deadline: terminate the API loop. Persist whatever the agent said last as a partial response. Mark the execution as `timeout` in agent_executions. Publish a bus message to the agent from itself (source: `system:timeout`) recording what was incomplete, so the next wake-up has context.

The soft/hard split matters. Agents are intelligent at the edges (Section 4.3); a warning gives them a chance to wrap up cleanly. Hard cutoffs are for pathological cases where the agent can't or won't wrap up.

**Cost budget enforcement.** The existing `UsageTracker` already records cost per API call. The runtime reads cumulative cost for the current execution and enforces against per-wake-up budget similarly:

- At 80% of cost budget: warn the agent via injected system message.
- At 100%: terminate the loop with status `cost_exceeded`.

**Daily cost ceiling** is enforced at the dispatcher level, not the runtime, because it prevents a wake-up from happening rather than terminating one mid-flight.

### 6.3 Per-Agent Budget Configuration

Budgets are configured per-agent via YAML. The existing agent config schema gets three new optional fields:

```yaml
execution_budgets:
  wake_up_time_soft_seconds: 300      # default 300 (5 minutes)
  wake_up_time_hard_seconds: 600      # default 600 (10 minutes)
  wake_up_cost_usd: 1.00              # default 1.00
  daily_cost_usd: 20.00               # default 20.00
```

Marketing Manager's YAML gets higher values during the marketing campaign; most agents stay at defaults; agents doing quick reactive work (like the triage agent in Section 7) get lower values.

The runtime reads these at wake-up start, falling back to defaults if the section is absent. Changes take effect on the next wake-up — we don't hot-reload mid-execution.

### 6.4 Partial Progress and Continuation

A bounded execution that gets interrupted by a budget isn't a failure; it's a pause. The design supports two continuation patterns:

**Self-continuation.** When an agent hits a soft deadline and can tell its work isn't done, it sends itself a bus message with `message_type: query` and subject `"continue: <task description>"`. This message goes into the bus like any other, gets picked up by the dispatcher on the next cycle, and wakes the agent again with full context about what it was doing. The agent's system prompt includes guidance on recognizing these continuation messages and resuming work.

This is the fundamental mechanism for long-running work in an event-driven system: instead of running a single 30-minute execution, the agent runs six 5-minute executions stitched together via bus messages. Each execution is bounded, each result is persisted, and the operator can intervene between any two.

**External continuation.** Some tasks naturally resume when an external event arrives — e.g., an agent drafting a response waits for approval, and the approved message wakes it to post the reply. This is handled by the existing bus + supervision system, not by anything new in the runtime.

> **Rust revisit.** For most agents, the bus-message continuation pattern is correct. When Rust removes the GIL serialization constraint, actors holding state between continuations becomes a viable alternative for agents doing genuinely long work — the overhead of reloading context on each continuation can be avoided. This is flagged in Section 10.2 for revisit during the Rust design session.

### 6.5 Execution Outcomes

At the end of a wake-up, `agent_executions.status` takes one of these values:

- `completed`: the agent finished its work and the runtime exited the loop normally.
- `completed_with_handoff`: the agent completed its current portion and published a continuation bus message to itself. Semantically similar to `completed` but flagged for observability — a chain of `completed_with_handoff` executions tells the operator an agent has been working on something for a while across multiple wake-ups.
- `timeout`: hard time deadline reached.
- `cost_exceeded`: per-wake-up cost budget exhausted.
- `failed`: an exception occurred that the runtime couldn't recover from (API error after retries, provider disconnect, database error).
- `cancelled`: the operator manually stopped the execution via the GUI or CLI.

Every ended execution gets a final cost_incurred recorded, regardless of status. Every execution regardless of outcome leaves the conversation state in a consistent form — partial agent responses are saved as assistant turns, so the next wake-up's context is accurate.

### 6.6 What the Agent Sees

From inside the agent's system prompt, the event-driven architecture is mostly invisible. The agent sees:

- **The bus message that woke it** (via the existing pending-bus-messages injection).
- **A new section in the system prompt** — "Execution context" — that tells the agent its current time budget remaining, its cost budget remaining, whether this wake-up is a continuation of prior work, and if so, a summary of what was done before.
- **Injected warnings** when budgets are nearly exhausted (as described in 6.2).

That "Execution context" section is new. It's small — maybe 10 lines of generated prompt — and it gives the agent the situational awareness to make good decisions about pacing. An agent that knows it has 2 minutes left and 40 cents of budget will behave differently than one that doesn't know and can't tell.

The existing agent configurations do not need to be rewritten. They do need an additional instruction block added to every agent's system prompt template, explaining continuation messages and budget awareness. This is a single-file change — modifying the registry prompt builder or adding a standard preamble — not a per-agent rewrite.

### 6.7 Cancellation

The operator needs a way to stop a running agent. Reasons: the agent is behaving badly, the operator realized the triggering event was spurious, or the operator needs the serialization slot for something more urgent.

Cancellation flows through the bus as a control message (synthetic source_agent `control:operator`, message_type `notification`, subject `cancel`). The runtime checks for a cancellation message at the same points where it checks deadlines — between tool calls. If present, it exits the loop immediately with status `cancelled`, persists partial state as with timeout, and releases the serialization slot.

GUI and CLI both expose a cancel button/command. The underlying implementation is the same control bus message.

This is intentionally cooperative cancellation — the runtime decides when to check and exit, rather than being killed mid-API-call. The alternative (hard termination) is cleaner in theory but has ugly side effects: API calls in flight still get billed, partial responses are lost, and the process state is harder to reason about. Cooperative cancellation has a small latency cost (up to one tool-call's worth) and is much more predictable.

### 6.8 What This Section Commits To

- One new table: `agent_executions`, shared with Section 5 for concurrency tracking and cost accounting.
- Three new optional fields in agent YAML configs for budget configuration.
- A small addition to the agent runtime: deadline checking between tool calls, cost budget checking against UsageTracker, cancellation-message checking.
- A new system prompt section ("Execution context") injected at wake-up time.
- A standard preamble added to all agents' system prompts explaining continuation and budget awareness.

The existing `AgentRuntime` is extended, not replaced. The existing conversation history, bus, supervision, and attachment mechanisms are unchanged.

---

## 7. The Triage Layer

This section designs the local-LLM-backed triage layer that filters external events before they reach cloud agents. The triage layer is the primary mechanism by which API cost stays proportional to value delivered (Goal 3, Section 1.3). Without it, a ServiceNow forum with 200 posts per day costs 200 cloud invocations regardless of how few are actually relevant.

### 7.1 What Triage Does

Triage sits between event ingestion and agent routing. Every event of a configured source_type flows through triage before reaching its target agent. Triage produces one of four outcomes:

- **Forward**: the event is relevant; route it to the intended agent unchanged.
- **Forward with context**: the event is relevant; enrich it with additional context before routing (e.g., "this is a follow-up to the thread you responded to yesterday").
- **Drop**: the event is not relevant; mark it `ignored` with reason `triage_dropped` and record the triage agent's reasoning for audit.
- **Escalate**: the event is ambiguous or potentially high-stakes; route it to the operator via the Section 8 notification mechanism rather than to the cloud agent.

This is classification, not delegation. The triage agent does not *do* the work — it decides whether the work is worth doing. The actual response drafting, replying, posting, etc., happens in the cloud agent after the triage agent forwards.

### 7.2 Why Triage Is a Role, Not a Component

The tool-proxy agent from Phase 6 already exists. It does local-LLM-backed consolidation of tool results. What we're adding is not a new component; we're adding a new role that the existing tool-proxy agent plays.

The triage agent is the tool-proxy agent with additional responsibilities:
- It can be woken directly by the dispatcher on events (not only invoked by delegation from cloud agents).
- It has its own bus message inbox and outbox.
- It has its own system prompt defining its classification role.
- It runs against the same local Ollama backend, with the same cost profile (effectively free per invocation).

Operationally it's the same process, the same MCP manager, the same runtime. Logically it wears two hats: "tool operations delegated by cloud agents" (existing) and "event classification on behalf of the dispatcher" (new).

The reason to fold these together rather than create a separate triage process: the tool-proxy work is still stabilizing. Adding a second local agent doubles the testing surface without adding architectural clarity. One local agent with two well-defined roles is easier to reason about than two local agents with overlapping infrastructure.

**Naming note.** The agent_id stays `tool-proxy` to avoid breaking YAML references, database rows, test fixtures, and log history. But the agent's `display_name` and role description in its YAML should be updated to reflect the expanded scope — something like `display_name: "Local Operations Agent"` with a role description that covers triage, tool proxying, and result consolidation. This is the closest thing to a rename without the cost of one.

### 7.3 The Triage Decision, Operationally

When the dispatcher pulls an event from event_log and the event's source_type is configured to use triage, the flow is:

1. Dispatcher creates a bus message with target `tool-proxy` (the existing agent), `message_type: query`, subject `"triage: <source_type>:<source_instance>"`, and content containing the event's human-readable summary plus a reference to the full event_id.
2. Dispatcher marks event `dispatched_to_triage` (a new processing_status value) rather than `dispatched`.
3. Tool-proxy agent wakes, reads the bus message, classifies the event using its triage-specific system prompt, and produces a decision.
4. Tool-proxy agent publishes a bus message back to the dispatcher (synthetic target `dispatcher`) with the decision: forward-to-X, forward-with-context-to-X, drop-with-reason, or escalate.
5. Dispatcher processes the triage decision: if forward, dispatch the event normally; if drop, mark the event `ignored`; if escalate, use the Section 8 mechanism.

The dispatcher, notably, doesn't wait for the triage decision synchronously. It kicks off the triage and moves on to other events. When the triage decision comes back (as a bus message), the dispatcher picks it up on its normal loop and processes accordingly. This is consistent with Section 4.1 — the triage decision is a separate, serialized agent execution, not a subroutine call.

### 7.4 Classification Configuration

Triage needs to know *how* to classify. This is per-source configuration, stored in a new table `triage_rules`:

- rule_id
- source_type
- source_instance (nullable for type-wide rules)
- target_agent (the agent that would receive forwarded events)
- classification_prompt (instructions for the triage agent specific to this source)
- forward_threshold (configurable sensitivity, default "moderate")
- active, created_at, updated_at, notes

The `classification_prompt` is the core intelligence. For ServiceNow posts routed to the Virtual-CEO agent, the prompt might be:

> "Forum posts relevant to the Virtual-CEO are: questions about virtualization strategy, enterprise IT architecture, ITSM implementation patterns, or topics where Alton has expertise (15+ years in healthcare IT, ServiceNow platform experience). Drop: simple how-to questions already answered well in the thread, off-topic discussions, promotional posts. Escalate: posts mentioning specific Praxova products, legal/compliance questions, or posts from verified ServiceNow employees engaging on strategic topics."

For the BlueWriter EM's Discord channel, the prompt might be:

> "All messages in this channel from [tester's username] should be forwarded as they are beta feedback. Messages from [BlueWriter EM's bot account] should be dropped (self-echo). Messages from other users should be escalated as unexpected participants."

The triage prompt is where the operator's judgment about what matters gets encoded. Getting these right is tuning work, not design work — start conservative (forward-heavy), watch what happens, tighten over time.

### 7.5 Triage Produces Audit, Not Just Decisions

Every triage decision is recorded with its reasoning. The bus message that conveys the decision back to the dispatcher includes:

- The decision (forward, drop, escalate).
- A brief reason (one to two sentences).
- A confidence score (self-reported by the triage agent: `high`, `medium`, `low`).

The reason and confidence get stored in the event_log row's metadata. This serves three purposes:

1. **Tuning.** When the operator reviews dropped events (Section 7.8), they see *why* triage dropped them. If the reasoning is consistently wrong in a specific pattern, the classification_prompt gets updated.
2. **Debugging.** When a relevant event was dropped, the operator can reconstruct what went wrong without re-running the triage.
3. **Safety.** Low-confidence decisions should skew toward forwarding or escalating rather than dropping. The triage prompt includes this guidance explicitly.

### 7.6 Escalation Tier

Escalation is the "when in doubt, ask the human" path. The triage agent uses it when:

- The event mentions specific Praxova products, legal topics, or customer names.
- The event has characteristics matching a "always escalate" pattern in the classification prompt.
- The triage agent's own confidence is `low` on a consequential-looking event.

Escalation doesn't route the event to a cloud agent. It routes the event to the operator via the Section 8 notification mechanism, with the triage agent's reasoning attached. The operator can then:

- Approve forwarding (which then routes to the cloud agent normally).
- Approve a modified version ("forward but tell the agent to be especially cautious about X").
- Handle it personally and mark the event as operator-resolved.
- Drop it.

This is a deliberately conservative design. It's fine for escalations to happen more than strictly necessary during early operation — tightening later is easier than recovering from a wrong autonomous action.

### 7.7 Failure Modes of Triage

The triage agent is a local LLM. Local LLMs are less reliable than cloud models. Design assumptions must account for this.

**What happens when triage is slow.** The local model takes 30 seconds to classify an event. During that time, the event sits in `dispatched_to_triage` status. If the local model takes 5 minutes, the triage agent hits its own time budget (set this to 60 seconds in the triage agent's YAML) and exits. The event moves to a `triage_timeout` status. Policy: triage_timeout events are automatically escalated to the operator. An unreliable triage layer fails safe toward human review, not toward silent drop.

**What happens when the local model is unreachable.** Ollama is down, or the local machine is under load. The triage agent's wake-up fails with status `failed`. The dispatcher, on its next cycle, notices events stuck in `dispatched_to_triage` with no active execution, and has a fallback policy. Two options:

- **Strict mode:** events with no triage response after a configurable timeout are escalated to the operator. API cost is higher during triage outages, but the cloud agent still answers the question of "is this worth responding to" in place of triage.
- **Permissive mode:** events with no triage response are forwarded directly to the cloud agent, bypassing triage. This preserves full functionality at the cost of uncontrolled API spend during triage outages.

Default to strict mode. Permissive is appropriate only when the operator is knowingly running with a degraded triage layer and has accepted the cost. The mode is a config toggle in the tool-proxy agent's YAML, easy to flip during known outages.

**What happens when triage is consistently wrong.** The operator notices via the Section 7.8 review mechanism that triage has been dropping events that should have been forwarded (or vice versa). Correction is prompt tuning, not design change. The classification_prompt is edited; subsequent events use the new prompt; the old decisions stand but can be replayed if the operator wants to see what triage would do now.

### 7.8 Reviewing Triage Decisions

The operator needs to be able to audit what triage has been doing. This serves tuning and safety.

The dashboard gets a "Triage Review" panel showing:

- Events dropped in the last N days, with reasoning.
- Events escalated, with current resolution status.
- Events forwarded, with the cloud agent's resulting action.

The operator can filter by source, time range, and decision type. They can also mark a dropped event as "should have been forwarded" or a forwarded event as "should have been dropped" — these annotations accumulate as training data for classification prompt iteration.

This is not a machine learning loop. The prompts are written by the operator, not automatically tuned. But the annotated data makes the tuning human-tractable.

### 7.9 Which Sources Use Triage

Not every event source should flow through triage. The design is per-source:

- **High-volume, low-signal sources**: triage strongly recommended. ServiceNow community forums fit here.
- **Low-volume, high-signal sources**: triage often unnecessary. Direct emails from the operator to themselves, BlueWriter Discord beta channel, explicit webhook pings — these should usually forward directly.
- **Scheduled/system events**: never triaged. These are generated by Agora itself; there's no classification to do.

Whether a source uses triage is determined by whether it has a row in `triage_rules`. Source_type/source_instance combinations without a rule bypass triage and go to the dispatcher's normal routing. This makes triage opt-in per source, which keeps the default behavior predictable as new sources are added.

### 7.10 What This Section Commits To

- One new table: `triage_rules`, storing per-source classification configuration.
- One new processing_status value: `dispatched_to_triage`.
- One new agent role (not a new agent): the tool-proxy agent handles triage-classification bus messages in addition to its existing tool-delegation role.
- Extensions to the tool-proxy agent's YAML config to include triage-specific system prompt content and an updated display_name.
- A new GUI panel: Triage Review.
- A triage decision schema in bus message metadata: decision, reason, confidence.

The dispatcher logic gains one branch (check for triage rule, route to triage agent first if present). Everything else is additive.

---

## 8. Human-in-the-Loop Gating

This section designs the mechanisms by which autonomous agent activity reaches the operator's attention when it needs to, and how operator decisions flow back into the system. It addresses three related needs: approving outbound agent actions before they happen, surfacing situations the system couldn't resolve autonomously, and doing both without pulling the operator out of client work when it isn't warranted.

### 8.1 Three Types of Operator Attention

Not all operator involvement is the same, and conflating them produces bad UX. The design distinguishes three types:

- **Approval**: an agent wants to take an action (send an email, post to a forum, publish an artifact) and the operator must decide yes/no/edit before it happens. Blocking — the action doesn't proceed without a decision. Existing supervision mechanism handles this.
- **Escalation**: the system encountered something it couldn't resolve (triage low-confidence, ambiguous event, unrecognized request pattern). The operator decides what should happen next. Blocking in the sense that an event is stuck until the operator engages, but not blocking a specific action.
- **Digest**: informational. The operator wants to know something happened, but nothing is waiting on them. Dropped events, completed autonomous actions, daily summaries of activity. Non-blocking — the system has already moved on.

Each type has different urgency, different channels, and different expected response times. Section 8's job is to give each one the right mechanism.

### 8.2 The Notification Model

All operator notifications flow through a single abstraction: a `NotificationRequest` with fields for type, urgency, message, context (bus_message_id or event_id), available actions, and delivery channels.

Urgency is a three-tier enum: `immediate`, `normal`, `digest`. Immediate wants the operator's attention now (or as close to now as practical). Normal is something the operator should see within a reasonable window (hours). Digest accumulates for batched delivery.

The notification subsystem picks delivery channels based on urgency and operator-configurable routing:

- Immediate → Teams direct message + GUI indicator. (When the Teams MCP lands. Until then, GUI only, with an explicit understanding that the operator is working without out-of-band notifications and immediate-urgency items may wait until the operator checks the GUI.)
- Normal → GUI indicator + accumulation in a "pending review" count that appears on the dashboard. Teams DM if the notification has been sitting in Normal for more than a configurable period (default 4 hours).
- Digest → accumulation only. Delivered via scheduled digest event (Section 8.6).

This tiering is the concrete mechanism for Section 4.7's "notification, not interruption" principle. Digest never interrupts. Normal interrupts only after a delay. Immediate interrupts right away, and the design relies on the operator to configure which things actually warrant it.

### 8.3 Approval Flow

The existing supervision system already does the work of intercepting agent bus messages and marking them `pending_approval`. What's new is exposing that pending state through the notification model.

When a message enters `pending_approval`:

1. The bus fires its existing `on_approval_needed` callback.
2. The callback creates a `NotificationRequest` with type=approval, urgency determined by a per-agent configuration (`approval_urgency: immediate | normal`), context pointing to the bus_message_id, and available actions `[approve, reject, edit_and_approve]`.
3. The notification subsystem delivers the request through the configured channels for that urgency tier.

For the Marketing Manager and Virtual-CEO agents during early operation, `approval_urgency: immediate` is probably right — these post publicly and need quick turnaround. For lower-stakes agents, `normal` is fine.

Operator response comes back through whichever channel accepted it. Teams replies (when that MCP exists) use structured buttons or simple text matching (`approve`, `reject`, or `edit: <new content>`). GUI uses the existing approval panel. Both paths invoke the same bus methods (`approve_message`, `reject_message`, `edit_and_approve_message`), keeping the approval machinery single-source-of-truth.

A subtle but important property: **the notification is created when the message enters `pending_approval`, not when the operator sees it.** If the operator is in a meeting for two hours, the notification persists in Teams, in the GUI, and in the Postgres-backed notification log. When the operator returns, they see the backlog. Nothing is lost to "I wasn't looking when it fired."

### 8.4 Escalation Flow

Escalations come from the triage layer (Section 7.6) and from any other component that produces an event the system can't route (Section 5.3's no-route events).

The flow is parallel to approvals, with different inputs and different available actions:

1. The component raising the escalation creates a `NotificationRequest` with type=escalation, urgency based on the source (triage escalations default to `normal`; no-route events default to `digest`), context pointing to event_id, and available actions `[route_to_agent, handle_personally, drop]`.
2. Delivery follows the urgency tier as before.
3. Operator response: routing to an agent creates a bus message and updates the event's processing_status; handling personally just marks the event resolved with a note; dropping marks it ignored with an explicit reason.

Escalation actions are different enough from approval actions that they warrant their own UI treatment. The GUI gets a separate "Escalations" panel alongside the existing approval panel. The Teams flow uses different structured buttons. Shared underneath: the `notification_log` table (Section 8.7) and the urgency-routing logic.

One escalation pattern worth calling out: **the operator choosing "route to agent X"** when triage escalated is itself training data. If the operator consistently routes a given category of escalation to the same agent, that's a signal that the triage_rules table should be updated. The GUI should make this easy — when routing a triage escalation, offer a checkbox "also add this as a triage rule." Small UX investment, large tuning acceleration over weeks of operation.

### 8.5 Digest Flow

Digest notifications don't demand operator attention. They accumulate and get delivered in a batched form.

Two kinds of things flow through digest:

- **Informational events the operator wanted to know about but not be interrupted by.** Completed autonomous actions without incident, daily cost summaries, per-agent activity counts.
- **Low-priority no-route events**: events Agora couldn't route and aren't important enough to escalate. These satisfy the daily ignored-event summary need identified in Section 5.3.

Digest delivery is itself a scheduled event (Section 5.5). A daily schedule (time operator-configurable in YAML) fires a `digest_delivery` event, routed to the operator via email (or Teams once available). The event's generation reads the `notification_log` for entries with urgency=digest since the last digest, formats them into a human-readable summary, and sends it.

Digest format is opinionated and structured:

- **Activity summary**: N wake-ups, N approvals handled, N events processed, total cost.
- **Needs attention**: any no-route events, consistent triage drops that might indicate a misconfigured rule, any agent that hit daily cost ceilings.
- **Silent successes**: a one-line summary per agent of what it accomplished without operator involvement.

The operator reads a digest once, acts on any actionable items, and moves on. The digest is the primary mechanism for the operator to maintain awareness of what Agora has been doing during periods of inattention.

### 8.6 Teams Integration (Forward-Referenced)

The Teams MCP server is out of scope for this document (Section 2.5). When it exists, Section 8 connects to it through a simple interface: the notification subsystem invokes a `teams_notify(user, message, structured_actions)` method, and the Teams MCP handles the Graph API mechanics.

Design choices that anticipate the Teams MCP:

- The `NotificationRequest` already has fields for structured actions (action labels, target endpoints/handlers). These map directly to Teams Adaptive Cards' action buttons.
- Message formatting uses a neutral representation (a dict with `title`, `body`, `context_url`, `actions`) that the Teams MCP converts to Adaptive Cards and the GUI converts to panel UI. Same source, different renderers.
- The return path — operator responses to Teams notifications — posts back to Agora via a webhook. That webhook is an event source like any other (Section 3.5), and is handled by an adapter that translates the response into the appropriate bus operation.

This last point matters: **operator responses to Teams come back into Agora as events.** They don't have a special side channel. This keeps the notification flow symmetric — out via Teams, back via events — and means the Teams MCP when built just needs to publish webhooks on operator interactions.

Until Teams lands: immediate urgency notifications still get created and logged, but they only surface in the GUI. The operator needs to understand this limitation explicitly. A small banner on the dashboard — "Teams notifications not configured; immediate-urgency items visible in GUI only" — makes this transparent rather than silently limiting.

### 8.7 The Notification Log

A new table, `notification_log`, records every notification regardless of delivery outcome. Schema:

- notification_id, type (approval | escalation | digest), urgency, created_at
- source: the bus_message_id or event_id that triggered it
- message (the human-readable content)
- available_actions (JSON array of action descriptors)
- delivery_attempts (JSON array of {channel, attempted_at, status})
- resolution_status: (pending | acknowledged | resolved | expired)
- resolved_at, resolved_by (operator identifier if multiple operators ever exist)
- resolution_action (which of the available actions was taken)
- metadata (additional JSON for context)

This table is the source of truth for "what has the system asked of the operator and when." It feeds the GUI's pending-review dashboard, it feeds the digest generator, and it provides the audit trail for "why did the agent do that" investigations after the fact.

Resolution_status=expired is worth naming: some notifications become stale. An approval request for an email that was about a meeting that's now happened is no longer useful. The notification subsystem runs a scheduled cleanup that expires stale notifications based on per-type policies. Expired notifications are not acted upon; the underlying bus message gets rejected with reason `approval_timeout`.

Expiration timeouts are per-type and configurable:

- Approvals: 48 hours default (emails, forum posts, and most outbound actions become stale or irrelevant).
- Escalations: 7 days default (escalations are rarely truly time-sensitive).
- Digest: never expires individually; digest items roll into each delivery.

### 8.8 Configuration

Each agent's YAML gains two new fields:

```yaml
notification:
  approval_urgency: immediate | normal
  escalation_urgency: normal | digest   # rarely immediate
```

A top-level Agora config (not per-agent) holds notification system settings:

```yaml
notifications:
  teams_enabled: false                  # flip when Teams MCP lands
  teams_user: "alton@praxova.ai"
  digest_schedule: "30 7 * * *"         # daily at 07:30 local, standard 5-field cron
  normal_to_immediate_escalation_hours: 4
  approval_expiration_hours: 48
  escalation_expiration_hours: 168
```

Changes to these settings take effect on next notification. No hot-reload complexity.

### 8.9 Interaction with Existing GUI

The existing approval panel in the GUI is not replaced. It's extended:

- Existing behavior (list pending approvals, approve/reject/edit) stays unchanged.
- New sibling panel: Escalations (similar interface, different actions).
- New dashboard indicator: notification count bubble showing sum of pending approvals + unresolved escalations.
- New dashboard section: recent digest items (last 24 hours of informational notifications).

The unified notification model doesn't replace the GUI's concrete panels. It provides the data layer that both concrete panels and the Teams integration read from. The GUI is one renderer; Teams is another.

### 8.10 What This Section Commits To

- One new table: `notification_log`.
- One new abstraction: `NotificationRequest` and the notification subsystem that dispatches through urgency-aware channels.
- A scheduled daily digest event and associated generator.
- Two new fields in agent YAML configs.
- A top-level notification configuration block in Agora's global config.
- Extensions to the GUI: escalation panel, notification count indicator, digest section.
- A forward-compatible hook for the Teams MCP when it arrives.

The existing supervision, bus, and approval mechanisms are reused unchanged. The existing `on_approval_needed` callback becomes one of several callers into the notification subsystem, rather than going directly to the GUI.

---

## 9. Memory: Context Continuity for Daemons

This section defines the memory layer that supports event-driven daemons. The scope is deliberately narrow: what state must persist between wake-ups for daemons to function correctly across time. The autoDream-style forked-subagent consolidation loop, the MEMORY.md pointer index, and continuous-cognition working state are all explicitly deferred to the Rust era. What we build now is the minimum that lets an agent wake up in July and remember what it was doing in May.

### 9.1 What Memory Means Here

In a request-response model, memory is whatever's loaded into the system prompt at the start of each request. In an event-driven daemon model, that framing doesn't fully work because each wake-up is effectively a fresh session. The agent needs to know not only what it knows generally, but also what's been happening in the specific thread, conversation, or workflow that this wake-up concerns.

Three kinds of continuity matter, and the design addresses them as separable concerns:

- **Per-thread continuity**: the Discord thread, the ServiceNow forum post, the email thread. When an agent is woken because of a new message in a thread, it needs the history of its own engagement with that thread. Without this, the Virtual-CEO agent responding to a ServiceNow post has no idea whether it's already replied to the same thread twice.
- **Per-task continuity**: a multi-step workflow that spans multiple wake-ups via the self-continuation pattern from Section 6.4. The agent needs to remember its plan, its progress, its intermediate findings.
- **Durable facts**: things learned over time that are worth preserving permanently. Lower-priority for the immediate architecture; narrowly scoped in Section 9.5.

Everything else — general knowledge, the project it's working on, its role and responsibilities — is already in the system prompt (YAML config, custom instructions, workspace context files). The memory layer doesn't touch that.

**Purpose-built data stores are separate from general memory.** Agora already has some, such as the journalist outreach database used by the Marketing Manager. These are memory-like in that they persist facts across time, but they are tools scoped to a specific agent's domain, not general-purpose memory available to all agents. The discipline is to keep these separate: purpose-built stores are built as tools when a specific agent needs them; general memory is what every agent has. Attempting to unify them would force awkward compromises on both.

### 9.2 Per-Thread Continuity

Thread continuity is the highest-frequency, lowest-ambiguity memory need. It's also the most directly motivated by the use cases in Section 1.2.

The design reuses the `thread_key` field from the EventEnvelope (Section 3.2). For each agent, the system maintains a per-thread conversation log: a record of every interaction that agent has had in that thread, regardless of which wake-up produced it.

New table: `agent_thread_memory`. Schema:

- thread_memory_id
- agent_id
- thread_key (matches the EventEnvelope field)
- thread_source_type (denormalized from events for query efficiency)
- first_engaged_at, last_engaged_at
- interaction_count
- content (JSON array of interaction summaries — see 9.3)
- active (boolean, for archiving stale threads)
- metadata

On wake-up, the runtime checks the triggering bus message's source event for a thread_key. If present, it looks up the existing `agent_thread_memory` row (or creates one if first engagement) and injects its content into the system prompt as a new section, "Prior engagement in this thread."

This injection happens alongside the existing pending-messages injection, not instead of it. The current message is "this is what you're being asked right now"; the thread memory is "this is what you've already said in this conversation."

### 9.3 What Goes in Thread Memory

Thread memory stores interaction summaries, not full transcripts. A summary captures:

- When the agent engaged (timestamp).
- What the agent observed (the inbound event content, paraphrased to 1-2 sentences).
- What the agent did (the outbound action: reply sent, artifact published, bus message sent, or "no action taken and why").
- Any structured decisions: triage outcomes if applicable, approval states, cost incurred.

The summary is written by the runtime at the end of each wake-up. Two generation strategies:

- **Lightweight (default)**: structured summary built from execution metadata (what tools were called, what bus messages were published) without an additional LLM call. Cheap but less nuanced.
- **LLM-generated**: the runtime asks the agent itself at the end of a wake-up to produce a brief summary of what it did and why. Costs a small additional API call but produces much better summaries.

The choice is per-agent, configured in YAML. The Virtual-CEO agent probably wants LLM-generated summaries because its engagement is nuanced. A scheduled polling agent probably wants lightweight summaries because its engagements are repetitive.

Summaries are kept forever by default but prunable: after a configurable threshold (per-agent, default 90 days since last_engaged_at), threads move to `active=false` and their content is truncated to just the first-engaged-at and last-engaged-at metadata. Operators can explicitly preserve threads that matter long-term.

### 9.4 Per-Task Continuity

Per-task continuity handles the self-continuation pattern from Section 6.4. When an agent publishes a continuation bus message to itself, it needs to resume with full context about what it was doing.

This is simpler than per-thread memory because it has a narrower scope and a natural lifecycle: a task starts, continues across N wake-ups, and ends (successfully or not). It's also shorter-lived — tasks typically span hours to days, not months.

Design: the continuation bus message from Section 6.4 carries a `task_id` in its metadata. The agent's system prompt, when this message is the trigger, includes a "Task in progress" section with:

- The task's goal (set by the agent on first wake-up).
- The plan (an outline the agent wrote for itself).
- Progress notes (appended to at the end of each wake-up).
- Outstanding questions (things the agent noted it needs to resolve).

This is all stored in a new table `agent_tasks`:

- task_id, agent_id, goal, plan, progress_notes (JSON), outstanding_questions (JSON), status (active | completed | abandoned), created_at, updated_at, closed_at.

The runtime offers the agent a small set of task-management tools during execution: `create_task`, `update_task_progress`, `close_task`. These are analogous to the existing bus tools — available when the agent is in a task-bearing execution, silent otherwise. When an agent uses self-continuation, it's expected to use these tools to maintain its task state.

This pattern is not mandatory. An agent doing one-shot work needs no task state. An agent working on a multi-hour investigation absolutely does. The tools are available; agents use them when they're appropriate.

### 9.5 Durable Facts: The Minimal Version

This is what's left of the original autoDream-style persistent memory. Scoped way down.

What we build: a simple per-agent key-value store for facts the agent has learned and wants to preserve. New table: `agent_facts`.

- fact_id, agent_id, key, value, source (how the fact was learned — "from thread X", "told by operator", "inferred from execution"), confidence (high | medium | low), created_at, updated_at, verified_at (optional), active.

The runtime injects all active facts for the current agent into the system prompt, in a dedicated "Known Facts" section. Agents have a tool `record_fact(key, value, source, confidence)` available at all times.

What this is for: the Virtual-CEO remembering that a particular ServiceNow community member is a senior architect at a Fortune 50 company after noticing it in a previous thread. The BlueWriter EM remembering that the tester prefers CLI-based reproduction steps. These are facts that transcend any single thread and inform the agent's behavior going forward.

What this is *not* for: storing the agent's general knowledge (that goes in the YAML system prompt or workspace files). Storing raw transcripts or logs (the event_log, bus_messages, and agent_thread_memory already do that). Storing anything that would be better as structured data in a purpose-built table (if you find yourself using it that way, build the structured table — see Section 9.1's note on purpose-built data stores).

The one piece of autoDream-flavored discipline that stays: **facts are hints, not assertions**. The system prompt section that injects facts says so: "These are things you've recorded as true. Verify before acting on them if stakes are high." This matches the "intelligence at the edges" principle (Section 4.3) — the agent is responsible for appropriate skepticism.

Explicitly not built:
- Automatic fact consolidation or merging.
- Background processes that extract facts from conversation history.
- Conflict resolution between contradictory facts (agent picks the most recent and flags the conflict to the operator).
- Fact sharing across agents (each agent's facts are its own).

All of those can be added later if they prove necessary. Starting minimal keeps the cost of getting it wrong low.

### 9.6 Integration with Compaction

The existing compaction system (both tool-result clearing and full conversation compaction) interacts with memory in one specific way: **before full compaction discards conversation history, it should extract any durable facts into `agent_facts`**.

The mechanism: when `compact_conversation()` runs, it prompts the agent to identify facts worth preserving, using its existing context before the compaction. The agent's response is parsed for fact candidates, which are inserted into `agent_facts` with source="compaction_extraction" and confidence derived from the agent's own rating.

This is a modest change to compaction, not a replacement. Compaction still produces its structured summary and replaces conversation rows. But the durable-facts extraction is a pre-step that prevents compaction from being purely lossy.

The original autoDream vision was much more elaborate than this — forked subagent, pointer indexes, multi-phase consolidation. What we're building is extraction-on-compaction and nothing else. This is the 80/20 version: most of the value, a fraction of the complexity, and forward-compatible with a fuller consolidation system later.

### 9.7 What's Explicitly Not Here

To be clear about what's deferred:

- **The forked consolidation subagent** — not built. Agents don't run background memory processes.
- **The MEMORY.md pointer-index pattern** — not built. We're not doing three-layer storage.
- **Cross-agent memory** — not built. Each agent has its own memory scope.
- **Automatic fact extraction outside compaction** — not built. No passive observers, no continuous analysis.
- **Working state for continuous cognition** — not built. Agents don't have a continuous inner state; they have per-thread and per-task state that's hydrated on wake-up and persisted on exit.

Everything in this list is a Rust-era capability. Building them in Python would produce code that needs to be thrown away when Rust's actor model makes the fuller designs natural.

### 9.8 Retrieval and Budget Impact

Memory injection into system prompts has a token cost. Specifically:

- Per-thread memory: bounded by the thread's interaction count. Active threads accumulate; the 90-day pruning is the primary bound.
- Task state: bounded by the task's progress log. Typically small (a few hundred tokens).
- Facts: bounded by the agent's accumulated facts, typically small unless the agent records aggressively.

To prevent memory from dominating the context window, two limits:

- **Per-section token cap**: thread memory gets at most 2000 tokens, task state gets at most 1000 tokens, facts get at most 1000 tokens. When approaching the cap, the oldest or lowest-confidence entries are summarized further (in-memory, cheaply) to fit. Configurable per-agent.
- **Total memory section cap**: the sum of all memory sections is capped at 4000 tokens. Beyond this, memory is considered too large and compaction should run before the next wake-up.

These numbers are starting points and will be tuned. The principle is that memory should be a meaningful fraction of context — large enough to provide continuity, small enough not to consume the prompt budget.

### 9.9 What This Section Commits To

Three new tables:
- `agent_thread_memory` — per-thread conversation summaries.
- `agent_tasks` — per-task state for multi-wake-up workflows.
- `agent_facts` — durable key-value facts with source and confidence.

Extensions to existing components:
- Runtime injects three new system prompt sections (thread memory, task state, facts) when relevant.
- Runtime writes a thread memory summary at the end of each wake-up that has a thread_key.
- Runtime exposes tools: `create_task`, `update_task_progress`, `close_task`, `record_fact`.
- Compaction extracts durable facts before discarding conversation history.

What's not changed:
- Conversation history mechanism stays exactly as it is.
- Workspace files, custom instructions, and registry prompts stay exactly as they are.
- No background processes, no consolidation loops, no multi-agent memory sharing.

---

## 10. Rust Forward Compatibility

This section enumerates the decisions in this document that will be revisited when Agora is rewritten in Rust, and the decisions that should port directly. It is not a Rust design document — that belongs in a separate session when the rewrite begins. Its purpose is to give the Python implementation the right shape so that the rewrite is a port rather than a redesign.

The organizing question: for each architectural decision, does it survive the rewrite, get replaced, or get expanded?

### 10.1 What Ports Directly

These decisions are language-independent and survive the rewrite unchanged in concept. Only the implementation changes.

**The event envelope and event_log table.** The schema is pure data; it ports to Rust as a `struct EventEnvelope` with serde derivation and an sqlx-queried table. No design change.

**The source adapter pattern.** Each source type gets one adapter module. In Python, these are classes with an `ingest` method. In Rust, they're structs implementing a `SourceAdapter` trait with an equivalent method. The architectural pattern is identical; the type system makes the Rust version slightly more enforceable.

**All data models in general.** Every table defined in this document — event_log, dispatch_rules, schedules, agent_executions, triage_rules, notification_log, agent_thread_memory, agent_tasks, agent_facts — ports directly. Postgres is the same system under both languages. sqlx gives us parameterized queries that look similar enough to asyncpg's that the port is mostly syntactic.

**The separation principles.** Events are facts, not commands (3.3). Intelligence at the edges (4.3). Use the bus, never around it (4.2). Persist everything (4.6). These are conceptual rules that govern both implementations. If anything, they become easier to enforce in Rust because the type system can encode more of them at compile time.

**Routing logic.** The four-level routing priority (hint, rule, default, fail) is pure logic and ports directly. The dispatch_rules table carries over unchanged.

**Per-agent YAML configuration schema.** Agent definitions, budget configurations, notification urgency settings, triage rules, memory toggles — all of these are YAML, parsed by the Rust version with the same schema. Operators don't re-learn anything.

### 10.2 What Gets Replaced

These are decisions whose implementation changes meaningfully in Rust, even though the architectural role stays the same.

**The dispatcher's serialization mechanism (Section 5.2).** In Python, the dispatcher enforces MAX_ACTIVE=2 because the GIL makes higher concurrency unprofitable. In Rust, MAX_ACTIVE becomes effectively advisory — the actor model lets agents run in parallel without the starvation problems we're seeing today. The dispatcher's role shifts from "gatekeeper" to "router." It still decides which agent handles an event; it no longer decides whether the system has capacity to do so.

This is the single most important Rust-era change. The entire premise of "one or two agents alive at a time" goes away. Agents become tokio tasks owned by actors; the bus becomes typed channels between them; PostgreSQL remains the durable log but is no longer the operational queue.

**The agent runtime's execution model.** The Python runtime is a function that's called per wake-up and returns when the agent is done. In Rust, each agent becomes a long-lived actor — a tokio task holding state, receiving bus messages via a channel, spawning sub-tasks for LLM calls and tool invocations. Wake-up becomes "message received on channel" rather than "function invoked." The contract the runtime exposes to the rest of the system (events in, bus messages out, state persisted) is unchanged; the internal mechanics are different.

**Self-continuation via bus messages (Section 6.4).** Flagged earlier in design review for explicit revisit. In Python, using the bus as the continuation mechanism is the right choice because it gets us supervision, audit, and cancellation for free, and the overhead of reloading context is acceptable given how bounded work already has to be. In Rust, the actor can hold its state in memory between messages, and long-running work can look like a single conceptual task that processes multiple messages rather than restarting from cold state each time. Both patterns coexist in Rust — short bus-driven continuations stay, long in-actor tasks become possible — but the default may shift.

**Tool result clearing and compaction mechanics.** These stay as concepts but their implementation changes. Compaction in Rust can be a continuous background activity rather than an on-demand invocation, because the actor has capacity to run it without competing with foreground work. The extraction-on-compaction pattern (Section 9.6) survives, but the trigger changes from "context near capacity" to potentially "whenever the actor notices it's worth doing."

**The scheduler's implementation.** Python uses a polling loop with `FOR UPDATE SKIP LOCKED`. Rust uses `tokio::time` primitives plus the same Postgres-backed schedule definitions. The schedules table is identical; the loop that consumes it is completely different. This is a straightforward port but worth naming as "replaced" rather than "ported" because the code is new.

**The triage agent's concurrency.** In Python, the triage agent competes for the same serialization slots as cloud agents. In Rust, the triage agent runs in parallel with all cloud agents. A high-volume event stream can be classified at line speed without starving anything. This is a meaningful throughput improvement and one of the clearest arguments for doing the Rust work: the triage layer's value is proportional to how many events it can filter without bottlenecking.

### 10.3 What Gets Expanded

These are capabilities the Python implementation does minimally or not at all, which the Rust implementation should add as first-class features.

**Continuous cognition.** Deferred from this document as a Rust-era capability. Agents with continuous cognition are always-on actors that process their own state, pursue goals, and decide when to consume API budget, rather than waiting to be woken by external events. Building this in Rust means extending the actor model from "wake on message" to "run continuously, yield on idle." The foundation laid here — per-task state in `agent_tasks`, the budget model, the bus as the communication substrate — supports this expansion.

**Working state for daemons.** Python daemons hydrate everything from Postgres on each wake-up. Rust actors can hold working state in memory between bus messages, reducing hydration overhead and enabling patterns that don't make sense in Python (e.g., an agent that notices a pattern across rapid-fire events and coalesces its response). The existing tables continue to be the source of truth; working state is a cache on top.

**Parallel fan-out.** A cloud agent that wants to delegate three parallel subtasks can, in Rust, actually run them in parallel. In Python today, that's a theoretical nice-to-have that runs sequentially due to serialization. This capability is specifically valuable for the Virtual-CEO and Marketing Manager agents, which often do research-intensive work across multiple sources.

**Richer memory consolidation.** The durable facts layer built here (Section 9.5) is minimal on purpose. In Rust, the autoDream-style forked subagent pattern becomes natural: a consolidation actor runs periodically, reviews recent activity across threads, extracts durable facts, merges contradictions, prunes stale entries. The tables the Python version defines are sufficient substrate for this richer behavior — what changes is the code that writes to them, not the schema.

**The MEMORY.md pointer-index pattern.** Deferred entirely from Python. In Rust, if consolidation proves valuable enough to justify the complexity, the three-layer pattern (pointer index, topic files, searchable transcripts) becomes feasible as a natural extension of the durable facts layer. No Python work would be thrown away; the pointer-index layer sits on top of what Python builds.

### 10.4 What the Python Implementation Should Avoid

Certain Python-idiomatic patterns would create rework when porting. This subsection names them as anti-patterns for the immediate implementation.

**Global mutable state disguised as convenience.** Python makes it tempting to create module-level dictionaries for caching, rate limiting, connection pools, etc. Every one of these becomes a Rust pain point (Send/Sync bounds, Arc<Mutex<>> wrapping, potential deadlocks). The dispatcher's in-memory counter is allowed because it's explicitly a cache of Postgres state; other similar patterns should follow the same discipline.

**Async-sync mixing without explicit boundaries.** Python lets you call sync code from async code and vice versa with enough ceremony. Rust is stricter. Any code path that mixes async/sync should be factored so the boundary is explicit and minimal. This is already good practice in the existing codebase; the event-driven additions should preserve it.

**Relying on asyncio's specific scheduling behavior.** If code relies on "this coroutine will definitely run before that one because we awaited in this order," that's a Python-specific assumption. Tokio's scheduler is different, and making anything depend on scheduling order is a bug. Use channels and explicit synchronization when order matters.

**Subclassing for dispatch.** Python uses inheritance fluidly. Rust prefers traits and composition. Where the Python implementation uses subclasses (e.g., different source adapter classes), it should be structured as if it were trait-based — an interface, a set of implementors, and composition points — so the Rust port is mechanical.

**Monkey-patching or runtime attribute addition.** Don't. Not even as a debugging convenience. It won't port.

### 10.5 The Rewrite's Rough Scope

For planning purposes, what portion of this document's implementation needs to be rewritten in Rust versus re-used as-is?

- **Data layer (tables, schemas, migrations)**: re-used. Postgres doesn't care about languages.
- **Event adapters**: rewritten. Each adapter is small (maybe 100-200 lines in Python) but the code is new.
- **Dispatcher**: rewritten. The logic is portable; the concurrency model is not.
- **Scheduler**: rewritten. Same reasoning.
- **Agent runtime**: substantially rewritten. This is the largest chunk. Existing Python work on the runtime (content blocks, conversation history, tool loops) ports the concepts but not the code.
- **Triage classification logic**: unchanged in concept; the code is new.
- **Memory layer (thread, task, facts)**: rewritten as code but the schemas and behaviors port directly.
- **Notification subsystem**: rewritten.
- **GUI**: depends on the GUI's own trajectory; not directly addressed here.
- **MCP servers**: unchanged. They're separate processes with their own languages.

Rough total: perhaps 60-70% of the event-driven code is rewritten rather than ported, but only 10-15% of the design needs to change. The design doc is the durable artifact; the Python code is the prototype.

### 10.6 The Revisit List

Decisions flagged explicitly for revisit during the Rust design session:

1. **MAX_ACTIVE** (Section 5.2) — becomes advisory or removed entirely.
2. **Self-continuation via bus** (Section 6.4) — may be joined by in-actor long-running tasks for suitable agents.
3. **The tool-proxy agent's role boundary** (Section 7.2) — in Rust, the argument for splitting triage from tool-delegation may be stronger since both can run concurrently.
4. **Compaction trigger** (Section 9.6) — can shift from reactive-before-wake to continuous-background.
5. **Purpose-built memory stores alongside general memory** (Section 9.1) — as more such stores accumulate, it may be worth formalizing the pattern rather than letting each be ad hoc.
6. **Whether the dispatcher remains a distinct component or folds into the bus.** In Rust, the bus knows about agents and channels and could route messages as part of delivery. The Python dispatcher is a separable concern that the Python architecture needs because of GIL-enforced serialization. Keep the Python dispatcher thin and well-bounded precisely in case it gets absorbed elsewhere later.

None of these require changing the Python implementation. They're items on a list for the Rust session to address.

### 10.7 What This Section Commits To

Nothing new. This section is entirely about the implications of what's already been designed. Its commitment is to the Python implementation: build things so they port cleanly. Avoid patterns that make the port harder. Maintain the design's conceptual integrity even where Python's conveniences would invite shortcuts.

The measure of success for Section 10's guidance: when the Rust design session happens, it's a port exercise augmented with the expansions in 10.3, not a redesign exercise.

---

## 11. Phased Implementation Plan

This section breaks the design into implementation phases sized for individual Claude Code sessions. Each phase has a scope boundary (what's in, what's out), a dependency list (what must exist before this phase starts), an acceptance criteria list (what "done" looks like), and an estimate of Claude Code session effort.

The phases are ordered so each one produces a working system at its conclusion, not a partial one. A user could stop after any phase and the system would function — just with fewer capabilities than later phases deliver.

### 11.1 Phase Overview

| Phase | Name | Depends On | Value Delivered |
|---|---|---|---|
| 1 | Schema + Event Model | — | Event ingestion and logging; no active dispatch yet. |
| 2 | Scheduler | 1 | Cron-style wake-ups; polling agents become possible. |
| 3 | Dispatcher | 1, 2 | Full event-to-agent routing; daemon architecture operational. |
| 4 | Source Adapters | 3 | Real event sources (email, Discord) flowing in. |
| 5 | Triage Layer | 3, 4 | Cost-filtering of high-volume sources. |
| 6 | Notification Subsystem | 3 | Escalations and digests; Teams-ready. |
| 7 | Memory Layer | 3 | Thread continuity, task state, durable facts. |

Phases 4-7 have no hard ordering between them after Phase 3 is complete, but within each, there are internal dependencies. The recommended order reflects value delivery pacing: get real events flowing (4), then protect API spend (5), then improve operator UX (6), then add memory polish (7).

### 11.2 Phase 1: Schema and Event Model

**Goal**: establish the foundational data model for event-driven operation. At the end of this phase, events can be ingested and persisted, but nothing consumes them yet.

**Scope in**:
- Create new tables: `event_log`, `dispatch_rules`, `schedules`, `agent_executions`, `triage_rules`, `notification_log`, `agent_thread_memory`, `agent_tasks`, `agent_facts`. All tables created idempotently via `CREATE TABLE IF NOT EXISTS` consistent with existing schema conventions.
- Define the `EventEnvelope` Pydantic model matching Section 3.2's spec.
- Define the `SourceAdapter` base class with an abstract `ingest` method.
- Implement a minimal `EventLog` class with `insert`, `get_by_id`, `get_pending`, `mark_status`, and a dedup check via `source_type + source_dedup_key`.
- Add a PostgreSQL `NOTIFY` trigger on `event_log` inserts, publishing to an `agora_new_event` channel.
- Add a feature flag `agora.config.enable_event_system` defaulting to False on upgrade.

**Scope out**:
- No dispatcher (Phase 3).
- No actual adapters for real sources (Phase 4).
- No scheduler (Phase 2).
- No GUI changes.

**Dependencies**: none. This is pure foundation work.

**Acceptance criteria**:
- Unit tests cover EventEnvelope validation, EventLog insert/query/dedup behavior.
- Running `agora` doesn't regress; new tables exist after startup.
- Manual test: insert an event via Python REPL, verify the NOTIFY fires using a separate LISTEN subscriber.
- All existing tests still pass.

**Claude Code session effort**: small to medium. Mostly schema and data-model work. One session should be sufficient.

**Risks**: low. The schema is well-specified, the patterns match existing code exactly, no new architecture is being exercised.

### 11.3 Phase 2: Scheduler

**Goal**: enable time-based triggers. Scheduled events flow into `event_log` without yet being dispatched to agents.

**Scope in**:
- Implement `Scheduler` class per Section 5.5 spec: loop reading `schedules` table, firing due schedules by inserting events into `event_log`, updating `last_fired_at` and `next_fire_at`.
- Use `FOR UPDATE SKIP LOCKED` for the schedule fetch query. This is the non-negotiable atomicity fix from the Bot Jobs diagnosis conversation.
- Support cron-style expressions (via `croniter` or equivalent library) and simple interval specs (`"every 15 minutes"`).
- Implement the missed-fire-skip policy from Section 5.7 — on startup, schedules' `next_fire_at` is recomputed from current time.
- Add CLI commands: `agora schedule list`, `agora schedule add`, `agora schedule remove`, `agora schedule enable/disable`.
- Feature flag: `agora.config.enable_scheduler`.

**Scope out**:
- No dispatcher consuming scheduled events yet (they sit in `event_log` with status `received`).
- No GUI for schedule management (CLI is sufficient for this phase).
- No per-schedule catch-up policies (deferred per Section 5.7 discussion).

**Dependencies**: Phase 1 complete.

**Acceptance criteria**:
- Unit tests cover schedule parsing, next-fire computation, concurrency safety under `FOR UPDATE SKIP LOCKED`.
- Integration test: create a schedule with 1-minute interval, let it run 3 minutes, verify exactly 3 events in `event_log`.
- Manual test: restart Agora mid-schedule; verify no duplicate fires and no missed-fire replay.
- CLI commands produce expected output.

**Claude Code session effort**: small. Scheduler is a contained component.

**Risks**: low-medium. The cron library choice matters; `croniter` is mature but has occasional edge cases with timezones. Worth validating with tests covering DST transitions.

### 11.4 Phase 3: Dispatcher

**Goal**: close the loop from events to agents. This is the most consequential phase.

**Scope in**:
- Implement `Dispatcher` class per Section 5.1-5.3: subscribe to `agora_new_event` NOTIFY channel, consume `event_log` entries, apply routing logic, publish to bus.
- Routing priority: intended_agent hint → dispatch_rules table → per-source-type default → fail-and-mark-ignored.
- Integrate with `agent_executions` table: write start/end rows, enforce MAX_ACTIVE via count of unfinished executions.
- Backpressure: warning at 100 pending events, pause of `low` priority at 1000 pending events.
- Runtime integration: `AgentRuntime.send_message` (and its streaming variant) must write `agent_executions` rows at start and end, including cost incurred and final status.
- The dispatcher is a background task, started and stopped alongside Agora. Whether it's owned by the orchestrator or runs as a standalone component (like the existing tick daemon) is noted as an open question in Section 12; the choice should follow whatever pattern makes testing cleanest in practice.
- Failure handling per Section 5.7: orphaned executions detected and cleaned up on restart.
- Feature flag: `agora.config.enable_dispatcher`.

**Scope out**:
- No real source adapters yet (Phase 4) — events get into `event_log` only via manual insert or scheduler (Phase 2).
- No triage (Phase 5).
- No Teams notifications (Phase 6).
- Dashboard changes limited to showing dispatcher status and basic execution counts.

**Dependencies**: Phase 1, Phase 2 complete.

**Acceptance criteria**:
- Unit tests for routing logic, MAX_ACTIVE enforcement, backpressure thresholds.
- Integration test: insert an event with an intended_agent, verify the agent wakes and processes it.
- Integration test: insert 3 events rapidly for the same agent, verify they're processed sequentially without duplicate processing.
- Integration test: kill dispatcher process mid-execution, restart, verify the orphaned execution is cleaned up and the event can be reprocessed.
- End-to-end test combining Phase 2 and Phase 3: create a schedule, let it fire, verify the target agent wakes and executes.
- Existing tests and existing functionality unaffected.

**Claude Code session effort**: medium to large. This phase integrates with the existing runtime and adds a significant new background task. Probably needs two Claude Code sessions — one for dispatcher + table integration, one for runtime wiring and testing. In doubt, break into more focused prompts.

**Risks**: medium. The runtime integration is the highest-risk touchpoint; any bug in `agent_executions` write timing could cause serialization to misbehave. Recommend extensive integration tests covering happy path, failures, timeouts, and cancellation.

**Note**: after this phase completes, the daemon architecture is technically operational. Phases 4-7 add capabilities but don't gate operational correctness.

### 11.5 Phase 4: Source Adapters

**Goal**: real events flowing from real sources.

**Scope in**:
- Implement the `SourceAdapter` base class fully (subclasses, lifecycle hooks).
- Implement `EmailAdapter` using the existing microsoft-mcp integration: pull mode via scheduled polling of configured mailboxes.
- Implement `DiscordAdapter` using the existing Discord MCP: push mode via the Discord gateway connection.
- Implement `WebhookAdapter`: HTTP endpoint that receives POSTs and converts them to events. Simple Python web server (FastAPI or Flask) bundled with Agora.
- Configuration: per-adapter YAML block in a new `config/adapters/` directory. Includes source_instance, credentials reference, thread_key derivation rules, dedup_key derivation rules.
- Both modes (push and pull) handled uniformly by the base class.
- Feature flags: one per adapter (`enable_email_adapter`, `enable_discord_adapter`, `enable_webhook_adapter`).

**Scope out**:
- ServiceNow adapter (separate session, per Section 2.5).
- Teams adapter (separate session, per Section 2.5).
- GUI for adapter configuration (YAML is sufficient).

**Dependencies**: Phase 3 complete.

**Acceptance criteria**:
- Email adapter: configure with a test mailbox, send a test email, verify it appears as an event within the polling interval.
- Discord adapter: configure with a test channel, post a message, verify it appears as an event in seconds.
- Webhook adapter: POST a JSON payload, verify the event appears with the payload intact.
- Dedup: repeated ingestion of the same email or same Discord message produces exactly one event.
- Thread continuity: messages in the same email thread or Discord thread have the same `thread_key`.

**Claude Code session effort**: medium. Each adapter is conceptually straightforward but integration testing with real services is time-consuming. Probably one session per adapter type, so three sessions total.

**Risks**: medium. Discord gateway connections drop; recovery behavior needs testing. Email polling intervals affect responsiveness. Webhook security (authentication, rate limiting) needs thought.

**Per-adapter sub-phases**: the three adapters are independent. Can be done in any order or in parallel if you have multiple Claude Code sessions running.

### 11.6 Phase 5: Triage Layer

**Goal**: the tool-proxy agent classifies high-volume event sources before cloud agents see them.

**Scope in**:
- Extend tool-proxy agent's YAML with triage role configuration, including the updated display_name from Section 7.2.
- Implement dispatch flow from Section 7.3: new `dispatched_to_triage` processing status, bus message to tool-proxy with triage subject, return bus message from tool-proxy with decision.
- Implement dispatcher handling of triage decisions: forward, forward-with-context, drop, escalate.
- Populate initial `triage_rules` rows for ServiceNow (once adapter exists) and BlueWriter Discord.
- Timeout handling per Section 7.7: strict mode default, permissive toggle.
- Triage Review GUI panel per Section 7.8.
- Feature flag: `agora.config.enable_triage`.

**Scope out**:
- ServiceNow source coming from a later dedicated session — triage will be testable with email and Discord rules initially.
- Automatic triage prompt tuning (deferred).

**Dependencies**: Phase 3, Phase 4 (at least one adapter). Phase 6 is helpful but not strictly required — escalations can surface via GUI only in the interim.

**Acceptance criteria**:
- A configured event source flows through tool-proxy triage, producing a decision, and the decision's outcome happens (forward routes to agent, drop marks event ignored, etc.).
- Triage timeout triggers escalation.
- Triage Review panel shows recent decisions with reasoning and confidence.
- Operator can annotate a decision as "should have been forwarded" or "should have been dropped."

**Claude Code session effort**: medium. The dispatch flow integration is the tricky part; GUI panel is mostly rendering existing data.

**Risks**: medium. The tool-proxy agent's existing behavior must not regress. Integration with Ollama needs careful testing — local model flakiness is a real failure mode.

### 11.7 Phase 6: Notification Subsystem

**Goal**: approvals, escalations, and digests all flow through a unified notification layer, ready for Teams integration when it arrives.

**Scope in**:
- Implement the `NotificationRequest` abstraction and `notification_log` table population.
- Refactor existing approval flow to produce `NotificationRequest` objects, preserving existing GUI behavior.
- Implement escalation flow for triage escalations and no-route events.
- Implement digest generation: a scheduled event generator that formats the digest and sends via email (using existing microsoft-mcp).
- GUI changes: escalation panel, notification count indicator, digest preview section.
- Teams-ready abstraction: the notification subsystem has a `teams_notify` hook that logs-only until the Teams MCP exists.
- Feature flag: `agora.config.enable_notifications`.

**Scope out**:
- Teams MCP itself — out of scope, separate project per Section 2.5.
- Automated notification cadence optimization.

**Dependencies**: Phase 3. Partial dependency on Phase 5 (escalations only meaningful once triage exists), but scaffolding can ship before triage so that Phase 5 slots in cleanly.

**Acceptance criteria**:
- Existing approval flow continues working unchanged from the operator's perspective, but is implemented via the notification subsystem underneath.
- No-route events surface in digest (with email delivery).
- Triage escalations (once Phase 5 is done) surface in the escalation panel.
- Expired notifications clean up correctly per the 48h / 7d policies.

**Claude Code session effort**: medium to large. The refactor of approval flow to use the notification abstraction is the riskiest part; it must not break existing behavior.

**Risks**: medium. Touching the approval path requires careful testing to ensure supervised agents continue to function correctly.

### 11.8 Phase 7: Memory Layer

**Goal**: daemons have context continuity across wake-ups.

**Scope in**:
- Populate `agent_thread_memory` at end of wake-ups with thread_key present.
- Implement system prompt injection of thread memory.
- Implement `create_task`, `update_task_progress`, `close_task` tools and `agent_tasks` integration.
- Implement `record_fact` tool and `agent_facts` injection into system prompts.
- Implement compaction integration: extract durable facts before discarding history per Section 9.6.
- Per-section token caps and total memory cap enforcement.
- Configuration: per-agent YAML entries for summary strategy (lightweight vs LLM-generated), token caps, pruning thresholds.
- Feature flag: `agora.config.enable_memory_layer`.

**Scope out**:
- Automatic memory consolidation (deferred to Rust).
- Cross-agent memory sharing (deferred).
- Agent-decides-when-to-summarize pattern (deferred per Section 9 discussion).

**Dependencies**: Phase 3. Independent of 4, 5, 6 but more useful after events are flowing.

**Acceptance criteria**:
- Agent woken by an event with thread_key sees prior interactions in that thread in its system prompt.
- Self-continuation via bus message (existing Section 6.4 behavior) preserves task state via the new tools.
- Compaction extracts durable facts and preserves them in `agent_facts`.
- Token caps prevent memory from dominating context.

**Claude Code session effort**: medium. The compaction integration is the most novel piece; everything else is conventional data-plus-prompt work.

**Risks**: low-medium. Test coverage for prompt injection sizing is important to prevent context window overflow under edge cases.

### 11.9 Cross-Phase Concerns

**Testing infrastructure.** Every phase needs integration tests that exercise the real database. The existing test infrastructure (pytest + asyncpg against the test DB at port 5433) supports this. Each phase's acceptance criteria should include both unit tests for isolated components and integration tests for the cross-component flows.

**Documentation updates.** The main `ARCHITECTURE.md` gets updated with each phase. Rather than waiting until the end, each phase's Claude Code prompt should include "update ARCHITECTURE.md with a new section documenting what was just added." This prevents documentation drift.

**Backward compatibility.** At no point should an existing agent stop working. The dispatcher is additive — agents activated via existing CLI/GUI paths continue to work. The notification subsystem wraps existing approval mechanics without changing their external behavior. Memory injection only happens when memory is present; absent memory means empty prompt sections.

**Feature flags.** Each phase is gated behind a config flag so that it can be disabled in production if problems appear. Flags default to disabled on upgrade, requiring explicit opt-in. This lets Agora be upgraded without immediately committing to new behavior, and lets problems be rolled back without a redeploy.

### 11.10 Parallelization Opportunities

Based on the dependency graph, these pairs can be worked on in parallel if multiple Claude Code sessions are available:

- Phase 2 can start after Phase 1 begins, as long as it waits on the schema before testing.
- Phases 4 and 7 can run in parallel after Phase 3 is complete.
- Phase 6 scaffolding can run in parallel with Phase 5, as long as they integrate cleanly at the escalation interface.
- Within Phase 4, the three adapters (email, Discord, webhook) are fully independent.

The serial spine is: 1 → 2 → 3. After 3 completes, the rest can fan out.

### 11.11 Recommended Execution Order

Assuming a single Claude Code session at a time, and the operator's stated use cases:

1. **Phase 1** — unblocks everything else.
2. **Phase 2** — enables scheduled agents immediately, a quick win before the main dispatcher work.
3. **Phase 3** — the core of the daemon architecture. Allow two sessions, or more focused prompts if in doubt.
4. **Phase 4a: Email adapter** — first concrete event source. Practical value immediately.
5. **Phase 4b: Discord adapter** — unblocks BlueWriter beta feedback loop.
6. **Phase 6 (notification scaffolding + digest)** — before Phase 5, so no-route events from Phase 4 don't get lost silently.
7. **Phase 5** — cost-filtering once real traffic is flowing.
8. **Phase 7** — memory layer polish.
9. **Phase 4c: Webhook adapter** — opportunistic, whenever a webhook use case actually arises.

Total: roughly 9-12 Claude Code sessions depending on how sessions split. This is consistent with the end-of-May usability goal from Section 1.3.

**ServiceNow adapter and Teams MCP** slot in whenever their dedicated sessions happen. Both fit into this plan cleanly as additional adapters/channels without re-architecting.

### 11.12 What This Section Commits To

Seven phases with clear boundaries, dependencies, acceptance criteria, and risk assessments. A recommended execution order that matches the stated use case priorities and the end-of-May deadline. Explicit identification of where sessions can parallelize if resources allow.

This plan is designed to be discarded and rewritten the moment reality deviates. Its value is not in being followed precisely but in ensuring the first few phases are started with a clear shared picture of the whole.

---

## 12. Open Questions and Deferred Decisions

This section records the things this design did not fully resolve — either because they're genuinely underdetermined, because resolving them requires information we don't have yet, or because they're in scope for a different session. Writing them down serves two purposes: it keeps them from being forgotten, and it prevents the illusion that the design is more complete than it is.

Each entry states what the question is, why it's open, and what triggers a decision on it.

### 12.1 Questions Dependent on Separate Sessions

**ServiceNow adapter design.** Section 2.5 notes ServiceNow MCP doesn't exist and needs a dedicated session. The design here treats it as an abstract event source, but practical details — how ServiceNow's community API is accessed (if it even has one), whether scraping is necessary, how rate limits are handled, how authentication works — are all unresolved. Trigger for resolution: the ServiceNow adapter session, likely after the dispatcher is operational so we have something to plug it into.

**Teams MCP design.** Similarly deferred. Section 8.6 defines the interface Agora expects from Teams integration, but the MCP server itself is a separate project per Section 2.5. The Teams MCP is high priority because it serves multiple Praxova products (IT Agent also needs it) and may be the next major project after Agora's event-driven work lands.

**The tool-proxy rename question.** Per Section 7.2, the `agent_id` stays as `tool-proxy` and `display_name` plus role description are updated. Whether a true rename ever happens is left open; it would require a dedicated cleanup session due to the ripple effects through YAML, database rows, test fixtures, and log history. Trigger: operational discomfort with the current name becoming concrete enough to justify the cost.

**Dispatcher ownership in the runtime.** Whether the dispatcher is owned by the orchestrator (started on Agora launch via orchestrator lifecycle) or runs as a standalone component like the existing tick daemon is not resolved by this design. Both are workable. Recommend choosing whichever pattern makes testing cleanest in the Phase 3 session. Trigger: implementation judgment during Phase 3.

### 12.2 Questions Dependent on Operational Experience

**Budget calibration.** Section 4.5's numbers ($1 per wake-up, $20 daily ceiling, 5/10 minute soft/hard timeouts) are starting points. They'll be wrong on first contact with reality. The question isn't "are they right?" — they're almost certainly not — but "when and how do we tune them?" Trigger for systematic review: after two weeks of operation, look at the distribution of actual per-wake-up costs and times across agents and adjust defaults accordingly.

**Triage classification prompts.** Section 7.4 acknowledged that getting these prompts right is tuning work, not design work. The initial prompts for ServiceNow and BlueWriter Discord will be operator-written and operator-tuned. The open question is whether, at some point, we want tooling to help tune them — A/B testing, prompt comparison, or automated regression detection. Trigger: operational pain with prompt tuning becoming substantial enough to justify tooling investment.

**Triage timeout defaults.** Section 7.7 defaulted to strict mode (escalate on triage timeout) with permissive mode as an opt-in. Whether strict is actually the right default depends on how often the local model fails in practice. If it fails rarely, strict is fine; if it fails routinely, the constant escalations will train the operator to ignore them. Trigger: first month of triage operation.

**Digest delivery schedule and format.** Section 8.5 set the daily digest at an operator-configurable time. Whether one digest per day is right, or whether two (morning and evening) or even real-time-ish streaming would serve better, is empirical. Trigger: operator feedback after initial digest deployment.

**MAX_ACTIVE value.** Section 5.2 defaulted MAX_ACTIVE to 2. This might be wrong in either direction — maybe one agent at a time is genuinely all Python can handle well, or maybe three works fine for certain workload mixes. Trigger: observing starvation or responsiveness issues under real load.

**Per-agent budget tuning, especially for Marketing Manager.** Section 6.3 established that budgets are per-agent in YAML. The Marketing Manager during an active campaign will need higher budgets than default. The open question is what those numbers actually are. Trigger: the Marketing Manager's first campaign running under the daemon architecture.

**Memory pruning thresholds.** Section 9.3's 90-day pruning for stale threads is a guess. Whether 30 days, 90 days, or 365 days is right depends on how much the operator wants to preserve. Trigger: operator experience with what gets pruned that shouldn't have been, or vice versa.

**Agent-decides-when-to-summarize for thread memory.** Section 9.3 chose YAML-configured summary strategy (lightweight vs. LLM-generated) rather than letting the agent decide per-thread. This was the simpler choice for initial implementation, but the agent-decides pattern is appealing and may be worth revisiting. Trigger: empirical data on which threads matter vs. which get summarized but never re-read.

### 12.3 Genuinely Underdetermined Design Questions

**Should the tool-proxy agent (in its triage role) also handle escalated events?** Currently, triage escalations go to the operator. Another design would have the triage agent attempt escalation resolution — maybe it can route some escalations to other agents autonomously rather than involving the operator. This would further reduce operator burden but risks cascading misrouting. Decision deferred because it requires operational data on escalation patterns to resolve well.

**How should an agent signal that an event source should be reconfigured?** If the BlueWriter EM consistently sees events from the Discord channel that are irrelevant, it might want to signal "please update the triage rule for this channel." The design doesn't currently provide a mechanism for agents to feed back into the routing/triage configuration. This is a genuine gap — agents are intelligent at the edges, but the edges don't currently talk to the operator about configuration improvements. Might become important, might not. Trigger: operator pattern of repeatedly tuning triage rules based on agent output.

**What happens when two agents legitimately should handle the same event?** Current design routes an event to one agent. An email arrives that's relevant to both the Marketing Manager and the Virtual-CEO — only one gets it. Some events should fan out, but fanning out introduces deduplication complexity (the two agents might both respond, creating double action). Deferred because the use cases where this matters aren't concrete yet.

**How should failed external actions (Agora sent an email that bounced, agent posted a reply that was deleted) feed back?** The design handles events arriving into Agora well, but handling the *consequences* of Agora's outbound actions is less developed. A bounced email might warrant waking the sending agent to reconsider. This is probably its own small subsystem — "action outcome monitoring" — but isn't in scope here. Trigger: first time a silent failure of an outbound action causes operator pain.

**Rate limiting and quota management for external sources.** Section 4.4 mandates idempotence everywhere, which helps with duplicates. But respecting external rate limits — ServiceNow forum API limits, Discord API limits, Microsoft Graph throttling — is a separate concern, largely handled by the MCP servers but with potential for Agora-level coordination (e.g., if two agents both want to post to Discord, don't exceed Discord's rate limit). Not addressed here. Likely fine for initial operation; might need attention at scale.

**Cross-agent memory coordination without full sharing.** Section 9.7 explicitly deferred cross-agent memory. But there's a middle ground the design doesn't address: agent A summarizes something, agent B would benefit from that summary but shouldn't see agent A's full memory. A publish-facts-to-a-shared-channel pattern could work here. Genuinely open, explicitly not designed. Trigger: a use case where two agents' effectiveness is hurt by not sharing specific facts.

### 12.4 Questions Deferred to the Rust Rewrite

These are the items from Section 10.6, restated here for completeness:

- Whether MAX_ACTIVE becomes purely advisory or disappears entirely.
- Whether self-continuation via bus is joined by in-actor long-running tasks.
- Whether the tool-proxy agent's roles split into separate agents once they can run concurrently.
- Whether compaction becomes a continuous background activity.
- Whether purpose-built memory stores get formalized into a pattern.
- Whether the dispatcher remains a distinct component or folds into the bus.

All of these are correctly deferred — Python can't answer any of them meaningfully because Python's constraints dominate the tradeoffs.

### 12.5 Known Design Tensions We're Living With

Some tensions in the design don't resolve to "we should pick one side" — they're genuine tradeoffs that the current choices reflect. Naming them prevents future-us from thinking they're bugs.

**Simplicity vs. observability.** Every subsystem we've added comes with a new table and a new set of fields. This produces a rich audit trail but makes the schema sprawl. The design accepts sprawl in exchange for observability — consistent with Section 4.8. A future refactor might consolidate, but it shouldn't consolidate by removing information.

**Bus-for-everything vs. direct calls.** Section 4.2's "use the bus, never around it" principle sometimes costs latency and overhead. The design accepts this cost in exchange for audit, supervision, and the forward-compatibility to Rust actors. This is the right choice now; it may be revisited in Rust where actor-to-actor channels are cheaper than database-backed bus messages.

**Minimal memory vs. richer autoDream.** Section 9 deliberately scoped memory down from the original vision. The design gives up capability in exchange for not building Python code that won't port. A reader who was excited by the autoDream pattern will find Section 9 underwhelming; the Rust era is where that excitement gets satisfied.

**Serialization as constraint vs. design goal.** The Python design serializes agents to 1-2 concurrent. This reads as a limitation. The design treats it as a limitation rather than a goal, which means the whole architecture is shaped for parallel agents that happen to run serialized. This is more work than designing for 1-at-a-time natively, but it's what makes the Rust port a port rather than a redesign.

**Ignored events vs. escalated events.** The line between "don't bother the operator" (digest) and "operator must see this" (escalation) is judgment-based and will vary in practice. The design puts the judgment in classification_prompts and routing rules, which the operator tunes. This means the operator is the source of truth for "what matters," which is correct but requires operator attention to maintain. An alternative would be auto-adaptive thresholds, which would reduce operator burden at the cost of transparency.

### 12.6 What Could Invalidate This Design

Honest question: what could happen that would force us to rethink fundamentally?

- **Python performance floor turns out higher than expected.** If MAX_ACTIVE=2 isn't enough for even the modest pre-Rust workload, we'll need to look at multi-process architectures, which changes assumptions throughout.
- **Local model quality insufficient for triage.** If Qwen3.5-9B just can't do nuanced classification well, the triage layer's value collapses, and we're back to filtering in-cloud (expensive) or operator filtering (doesn't scale). Fallback would be thresholded auto-forwarding with explicit acceptance of higher costs.
- **PostgreSQL becomes the bottleneck.** The design assumes Postgres is fast enough for all the state we push through it. If event volumes get high enough to stress Postgres, we'd need caching layers or a different persistence strategy. Unlikely at current scales, but a possibility.
- **The Teams MCP turns out to be substantially harder than expected.** If Teams integration drags, the out-of-band notification story stays weak for longer, and some use cases (particularly Virtual-CEO during active client hours) become hard to operate. Workaround exists (operator checks GUI regularly) but isn't ideal.
- **Rust rewrite timeline slips past summer.** The Python implementation was scoped to carry through to a summer Rust start. If the Rust work pushes out meaningfully further, the "Python is a prototype" framing starts to stress. Some of the deferred-to-Rust items might need to be revisited earlier.

None of these are likely enough to design against. But they're the shapes of the futures where this design is wrong.

### 12.7 What This Section Commits To

Honesty. The questions listed are open; their triggers are named; the tensions are acknowledged. The design is complete enough to build from, not complete enough to ship unchanged. Reviewing this section every few weeks during implementation is the mechanism for detecting when an open question has become urgent enough to resolve.

---

*End of document.*
