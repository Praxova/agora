# Agora Bridge Agent — Design Specification

**Status:** Draft
**Target:** v2 (near-term)
**Author:** Agora Architecture Session
**Date:** 2026-02-19

---

## 1. Problem Statement

Agora instances are currently standalone — each instance has its own agent
registry, message bus, and orchestrator. There is no mechanism for agents in
one Agora instance to discover or communicate with agents in another instance.

### Use Cases

- **Development + Operations:** A development Agora instance needs to query
  the operations instance's Infrastructure Agent about deployment status.
- **Multi-workstation:** Alton runs Agora on multiple machines and wants agents
  to collaborate across them.
- **Team scaling:** Multiple Praxova team members each run their own Agora
  instance but need controlled cross-instance coordination.
- **Isolation with collaboration:** Maintain strict context isolation between
  instances while enabling narrow, structured information exchange — the same
  principle that drove inter-agent communication within a single instance.

---

## 2. Design Principles

All existing Agora principles apply. Additionally:

1. **Local agents don't know remote exists.** The bridge is transparent. Local
   agents query capabilities; the bridge agent happens to fulfill them by
   reaching across instances.
2. **The bridge is the chokepoint.** All cross-instance traffic flows through
   bridge agents. This gives the human full visibility and control over what
   crosses the boundary.
3. **Federation is opt-in and explicit.** Instances don't auto-discover each
   other. The operator configures bridge connections deliberately.
4. **No shared state.** Instances don't share databases, conversation history,
   or bus storage. Only discrete messages cross the bridge.
5. **Graceful degradation.** If the remote instance is unreachable, the bridge
   agent reports this like any agent would report inability to fulfill a
   request. No cascading failures.

---

## 3. Architecture Overview

```
┌─────────────────────────────────────────────────────────────┐
│                    AGORA INSTANCE A                          │
│                                                             │
│  ┌──────────┐  ┌──────────┐  ┌─────────────────────────┐   │
│  │ Agent 1  │  │ Agent 2  │  │   Bridge Agent          │   │
│  │          │  │          │  │   "instance-b"           │   │
│  │          │  │          │  │                          │   │
│  │          │  │          │  │  Capabilities:           │   │
│  │          │  │          │  │  - [mirrored from B]     │   │
│  └────┬─────┘  └────┬─────┘  └────────────┬────────────┘   │
│       │              │                     │                │
│       ▼              ▼                     ▼                │
│  ┌──────────────────────────────────────────────────────┐   │
│  │                 Local Message Bus                     │   │
│  └──────────────────────────────────────────────────────┘   │
│                                            │                │
└────────────────────────────────────────────┼────────────────┘
                                             │
                                        Bridge Transport
                                        (HTTPS + auth)
                                             │
┌────────────────────────────────────────────┼────────────────┐
│                                            │                │
│  ┌──────────────────────────────────────────────────────┐   │
│  │                 Local Message Bus                     │   │
│  └──────────────────────────────────────────────────────┘   │
│       ▲              ▲                     ▲                │
│       │              │                     │                │
│  ┌────┴─────┐  ┌────┴─────┐  ┌────────────┴────────────┐   │
│  │ Agent 3  │  │ Agent 4  │  │   Bridge Agent          │   │
│  │          │  │          │  │   "instance-a"           │   │
│  │          │  │          │  │                          │   │
│  │          │  │          │  │  Capabilities:           │   │
│  │          │  │          │  │  - [mirrored from A]     │   │
│  └──────────┘  └──────────┘  └─────────────────────────┘   │
│                                                             │
│                    AGORA INSTANCE B                          │
└─────────────────────────────────────────────────────────────┘
```

---

## 4. Bridge Agent Configuration

The bridge agent is a regular agent in the YAML config, with a special
`runtime_type` and additional bridge-specific fields.

```yaml
# config/agents/bridge-instance-b.yaml
agent_id: bridge-instance-b
name: "Instance B Bridge"
description: >
  Relay agent providing access to agents running on Agora Instance B.
  Routes queries to remote agents and returns their responses.

runtime_type: bridge    # New runtime type — not 'messages' or 'code'

# Capabilities are populated from the remote instance's registry.
# This list can be:
#   - auto: fetched from remote on startup / periodically refreshed
#   - manual: explicitly listed here for tighter control
capabilities_mode: auto   # or 'manual'

# If manual, list them explicitly:
# capabilities:
#   - "infrastructure monitoring"
#   - "deployment management"

# Bridge-specific configuration
bridge:
  remote_url: "https://workstation-b.local:8470"
  auth:
    method: shared_secret     # or 'mtls' for production
    secret_env: "AGORA_BRIDGE_B_SECRET"   # read from environment
  timeout_seconds: 30
  retry:
    max_attempts: 3
    backoff_seconds: [1, 3, 10]
  # Which remote agents to expose locally (allowlist)
  # Empty = expose all. This is the access control layer.
  expose_agents:
    - "infrastructure-agent"
    - "deployment-agent"
  # Which remote agents to HIDE (blocklist, applied after expose)
  hide_agents: []

# Bridge agents don't have their own MCP servers — they relay to remote
mcp_servers: []
```

---

## 5. Bridge Transport Protocol

### 5.1 Endpoint Design

Each Agora instance that participates in federation runs a lightweight HTTP
server (the **Bridge Listener**). This is a small FastAPI/Litestar service,
either embedded in the Agora process or run as a sidecar.

```
POST /bridge/v1/message          — Deliver a message to local bus
GET  /bridge/v1/registry         — Return local agent registry (filtered)
GET  /bridge/v1/health           — Health check
POST /bridge/v1/message/sync     — Synchronous: deliver + wait for response
```

### 5.2 Message Envelope

Cross-instance messages are wrapped in a bridge envelope that adds routing
metadata while preserving the standard bus message inside.

```json
{
  "bridge_version": "1",
  "source_instance": "instance-a",
  "target_instance": "instance-b",
  "timestamp": "2026-02-19T14:30:00Z",
  "auth_token": "...",
  "payload": {
    "source_agent": "engineering-manager",
    "target_agent": "infrastructure-agent",
    "subject": "Current deployment status for QuantumBI",
    "content": "What is the current deployment status of the QuantumBI staging environment?",
    "message_type": "query",
    "correlation_id": "msg-uuid-here",
    "metadata": {
      "bridged": true,
      "origin_instance": "instance-a",
      "origin_agent": "engineering-manager"
    }
  }
}
```

### 5.3 Sync vs Async Bridging

Mirrors the local sync/async pattern:

- **Async bridge:** POST to `/bridge/v1/message`, get 202 Accepted. Response
  comes back later via a reverse POST from the remote bridge agent.
- **Sync bridge:** POST to `/bridge/v1/message/sync`, block until the remote
  orchestrator invokes the target agent and returns the response. Timeout
  applies.

The local orchestrator's delivery mode determines which path is used. If local
is running sync, bridge uses sync. Configuration can override this per-bridge.

---

## 6. Capability Mirroring

### 6.1 Auto Mode

On startup (and periodically thereafter), the bridge agent calls
`GET /bridge/v1/registry` on the remote instance. The remote returns its
agent registry filtered by the `expose_agents` allowlist. The bridge agent
merges these capabilities into its own capability list.

From the local registry's perspective, the bridge agent simply has a broad
set of capabilities — local agents don't see individual remote agents, just
the bridge agent's aggregated capabilities.

### 6.2 Routing Within the Bridge

When a local agent sends a query to the bridge agent, the bridge must
determine which remote agent should handle it. Two strategies:

1. **Explicit targeting:** The query metadata includes a `target_remote_agent`
   hint (set by the bridge agent's own logic or the orchestrator).
2. **Capability matching:** The bridge agent examines the query and matches it
   against the remote registry it cached. This is the same capability-matching
   logic agents already use, just applied at the bridge level.

Strategy 2 is preferred — it keeps the bridge transparent. Strategy 1 is
available as an escape hatch.

### 6.3 Manual Mode

The operator explicitly lists capabilities in the bridge agent's YAML. No
remote registry fetch. Simpler, more controlled, but requires manual updates
when the remote instance's agents change.

---

## 7. Security Model

### 7.1 Authentication

- **Phase 1 (dev):** Shared secret in environment variable. Passed as Bearer
  token in the Authorization header. Good enough for same-network instances.
- **Phase 2 (production):** Mutual TLS. Each instance has a certificate.
  Standard for service-to-service auth.

### 7.2 Authorization

The `expose_agents` and `hide_agents` lists in the bridge config control what
the remote instance makes visible. This is enforced on the REMOTE side — the
Bridge Listener filters its registry response and rejects messages targeting
non-exposed agents.

This means each instance controls its own exposure. Instance B decides what
Instance A can see and talk to, not the other way around.

### 7.3 Audit

All bridged messages are stored in both instances' local bus databases with
`metadata.bridged = true` and `metadata.origin_instance` set. Full audit
trail on both sides.

### 7.4 Human Approval

The existing human-in-the-loop approval system applies to bridge messages
the same way it applies to any bus message. The operator can configure
bridge messages to require approval before they're relayed (probably wise
during initial deployment).

---

## 8. Implementation Plan

### Phase 1: Bridge Listener (the receiving side)

- Add a small FastAPI/Litestar HTTP server that can run alongside Agora
- Endpoints: `/health`, `/registry`, `/message`
- Authentication: shared secret
- Injects received messages into local bus via existing bus infrastructure
- Registry endpoint returns filtered agent list
- **Test:** curl messages into the listener, verify they appear on local bus

### Phase 2: Bridge Agent Runtime

- New `runtime_type: bridge` in the runtime factory
- Bridge agent fetches remote registry on startup
- Routes incoming bus messages to remote via HTTP POST
- Handles responses and injects them back into local bus
- **Test:** Agent A (local) → Bridge Agent → Remote Agent → response flows back

### Phase 3: Sync Bridge

- Implement `/message/sync` endpoint
- Bridge agent supports blocking delivery when local orchestrator is in sync mode
- Timeout and error handling
- **Test:** Sync round-trip with realistic timeout scenarios

### Phase 4: Security Hardening

- mTLS support
- Rate limiting on bridge listener
- Message size limits
- Replay protection (nonces or timestamps)

---

## 9. Configuration Examples

### Two Workstations, Same Network

```yaml
# On workstation A: config/agents/bridge-workstation-b.yaml
agent_id: bridge-workstation-b
name: "Workstation B"
description: "Access to agents running on Alton's secondary workstation"
runtime_type: bridge
capabilities_mode: auto
bridge:
  remote_url: "https://192.168.1.50:8470"
  auth:
    method: shared_secret
    secret_env: "AGORA_BRIDGE_WS_B_SECRET"
  expose_agents: []    # all agents

# On workstation B: config/agents/bridge-workstation-a.yaml
agent_id: bridge-workstation-a
name: "Workstation A"
description: "Access to agents running on Alton's primary workstation"
runtime_type: bridge
capabilities_mode: auto
bridge:
  remote_url: "https://192.168.1.10:8470"
  auth:
    method: shared_secret
    secret_env: "AGORA_BRIDGE_WS_A_SECRET"
  expose_agents:
    - "engineering-manager"
    - "programmer"
```

### Selective Exposure (Team Scenario)

```yaml
# Team member's instance only sees the PM agent
bridge:
  remote_url: "https://agora-main.praxova.local:8470"
  expose_agents:
    - "project-manager"
```

---

## 10. Open Questions

1. **Discovery:** Should instances be able to discover each other on a local
   network (mDNS/Avahi), or is explicit configuration always required? Explicit
   is safer, but auto-discovery could be useful in trusted environments.

2. **Transitive bridging:** If A bridges to B and B bridges to C, can A reach
   C's agents? Probably not in v1 — keep it single-hop to avoid complexity.
   But the architecture doesn't prevent it.

3. **Conflict resolution:** If both instances have an agent with the same
   capability, how does the local orchestrator choose? Probably: prefer local,
   fall back to bridge. But this needs explicit policy.

4. **Bridge agent model costs:** The bridge agent itself needs to do capability
   matching. Does it need a Claude API call for this, or can it be rule-based?
   Rule-based is cheaper and faster; Claude call is more flexible. Could start
   rule-based and upgrade if needed.

5. **Conversation continuity:** If a local agent has an ongoing exchange with a
   remote agent via the bridge, and the bridge drops, what happens to in-flight
   correlation IDs? Need a timeout + notification pattern.

6. **Registry refresh interval:** How often should auto-mode bridges re-fetch
   the remote registry? Too often wastes resources; too rarely means stale
   capabilities. Configurable with a sensible default (every 5 minutes?).

---

## 11. Success Criteria

- [ ] Local agent can query a remote agent without knowing it's remote
- [ ] Bridge agent appears in local registry with mirrored capabilities
- [ ] Full audit trail on both instances for all bridged messages
- [ ] Human-in-the-loop approval works for bridge messages
- [ ] Graceful handling of remote instance being unreachable
- [ ] Zero changes required to existing (non-bridge) agents
- [ ] Security: no unauthenticated cross-instance traffic
