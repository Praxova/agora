# Triage rule configuration (Phase 5)

One YAML file per rule (or a multi-rule YAML with a `rules:` list). The
loader (`agora.core.triage_rules.TriageRuleLoader`) reads every `*.yaml`
file in this directory on orchestrator startup and upserts each rule by
natural key.

Rules in the DB that are not in any YAML file are left alone — the
loader **converges** toward YAML but **never deletes** rules it didn't
create. Operators can still add rules via direct SQL (or a future CLI)
without fear of a YAML reload wiping them.

## Single-rule shape

```yaml
source_type: discord              # one of the EventSourceType values
source_instance: "<id-or-name>"   # or null for a type-wide rule
target_agent: bluewriter-em
classification_prompt: |
  ... multi-line prompt text; the triage agent reads this first ...
forward_threshold: moderate       # informational; reserved for future use
active: true
notes: "short operator-facing note"
```

## Multi-rule shape

```yaml
rules:
  - source_type: discord
    source_instance: "thread-1"
    target_agent: bluewriter-em
    classification_prompt: |
      ...
  - source_type: discord
    source_instance: "thread-2"
    target_agent: other-em
    classification_prompt: |
      ...
```

## Natural key

`(source_type, source_instance)`. A `source_instance: null` rule is a
distinct key from any non-null rule under the same `source_type`
(per Section 7.9's "type-wide fallback" semantics).

## Feature-flag layering

Three gates must all be open for the triage layer to fire at runtime:

1. `AGORA_ENABLE_EVENT_SYSTEM=1` — the top-level event-system kill switch.
2. `AGORA_ENABLE_DISPATCHER=1` — the dispatcher loop must be running.
3. `AGORA_ENABLE_TRIAGE=1` — the triage-layer feature flag (this phase).

Rules are **applied** only when all three are on. CRUD and the loader
always work — operators can stage rules in the DB without enabling the
runtime path.

## When rules are loaded

Wiring into the orchestrator startup lands in a later Phase 5 prompt.
Once wired, the loader runs once at boot after `ENABLE_TRIAGE` is
checked; the result is logged.

## Timeout

`AGORA_TRIAGE_TIMEOUT_SECONDS` (default `60`) caps how long an event
may sit in `dispatched_to_triage` before the dispatcher falls back.
Per Section 7.7: strict mode escalates the event to the operator;
permissive mode forwards it to the target agent, bypassing triage.
The mode is a field (`triage_mode`) on the tool-proxy agent's YAML and
is consulted by the dispatcher at fallback time.
