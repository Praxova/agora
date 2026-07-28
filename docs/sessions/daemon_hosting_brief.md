# Daemon Hosting — Scheduler wiring + dispatch-rule CLI (session brief)

**Repo:** agora, branch `main`. **Touches:** `src/agora/core/orchestrator.py`,
`src/agora/cli/main.py`, `tests/unit/`, README (flags section).
**Does NOT touch:** `scheduler.py`, `schedules.py`, `dispatcher.py`,
`dispatch_rules.py` internals (this is hosting + CLI only), no GUI work,
no adapter/triage/notification enablement.

## Context (the finding and the ruling)

Verification pass (architecture thread, 2026-07-14) found that the
Scheduler is built, tested, and flag-guarded but **hosted by nothing**:
`Orchestrator.start_event_system()` constructs the Dispatcher and
adapters, but never a `Scheduler`. Repo-wide, the class is imported only
by tests and `scripts/manual_test_scheduler_restart.py`. So
`AGORA_ENABLE_SCHEDULER=1` is currently a no-op in every production
process. Second gap: `DispatchRuleManager` has no CLI, and a schedule's
envelope carries no `intended_agent` — so a schedule without a matching
dispatch rule fires into `event_log` and resolves `no_route`. Silent
void, twice over.

Ruling: host the Scheduler in-process, mirroring the Dispatcher pattern
exactly (Gall; single-instance box; `FOR UPDATE SKIP LOCKED` makes even
accidental double-hosting safe). Add an `agora dispatch-rule` CLI group
symmetric with the existing `agora schedule` group so the operational
runbook is pure CLI with no hand-SQL. This lands before the
ContextProvider work so schedule/execution history starts accruing.

## Unit 1 — host the Scheduler in `start_event_system()`

In `src/agora/core/orchestrator.py`:

- `__init__`: add `self.scheduler = None` next to the existing
  `self.dispatcher` attribute initialization.
- In `start_event_system()`, after the Dispatcher block (~line 517),
  add a mirrored block:

  ```python
  if _config.ENABLE_SCHEDULER and self.scheduler is None:
      from agora.core.event_log import EventLog
      from agora.core.scheduler import Scheduler
      from agora.core.schedules import ScheduleManager

      self.scheduler = Scheduler(
          db=self.db,
          event_log=EventLog(self.db),
          schedule_manager=ScheduleManager(self.db),
      )
      try:
          await self.scheduler.start()
          logger.info("Scheduler started")
      except Exception:
          logger.exception("Failed to start scheduler")
          self.scheduler = None
  ```

  Note: `Scheduler.start()` already no-ops internally when the flag is
  off — the outer guard is belt-and-suspenders and matches the
  Dispatcher block's shape. Keep both.
- Shutdown symmetry: in `release_all()` (~line 386), add a scheduler
  stop block AFTER the adapter_manager stop and BEFORE the dispatcher
  stop (producers stop before the consumer), mirroring the existing
  try/except/None pattern:

  ```python
  if self.scheduler is not None:
      try:
          await self.scheduler.stop()
      except Exception:
          logger.exception("Error stopping scheduler")
      self.scheduler = None
  ```

## Unit 2 — `agora dispatch-rule` CLI group

In `src/agora/cli/main.py`, mirror the `schedule` group (~line 1210):
same click group style, same rich-table listing, same id-prefix
resolver helper pattern (see `_resolve_schedule`-style helper above the
schedule group). Subcommands: `list`, `add`, `remove`, `enable`,
`disable` — the same verb set the schedule group carries.

`add` options:
- `--source-type` required, `click.Choice(_EVENT_SOURCE_TYPE_VALUES)`
  (reuse the existing module-level list, ~line 1180).
- `--source-instance` OPTIONAL with default None. Omitted → the rule is
  type-wide (`source_instance IS NULL` — matches any instance of the
  type at lower precedence than exact rules). Pass None through to
  `DispatchRuleManager.create(source_instance=None)`; do NOT coerce to
  empty string — the matcher distinguishes NULL from ''.
- `--agent` required. Warn (do not fail) when the agent id is not in
  the registry: `route_event()` does not registry-validate rule
  targets, so a typo here silently no-routes at dispatch time. The
  warning is the only guard.
- `--priority` default 100; `--notes` default ""; `--inactive` flag to
  create with `active=False`.

`list` columns: short ID, Source (render `type:instance`, or `type:*`
for NULL instance), Agent, Priority, Active, Notes. `enable`/`disable`
go through `DispatchRuleManager.update(active=...)`.

Documented limitation (do not solve): `update()` cannot clear
source_instance to NULL (None means "unchanged" in its signature; the
module docstring blesses direct SQL for that edge). If an operator
needs to widen a rule, `remove` + `add` is the supported path — note
this in the group's help text.

## Unit 3 — flags, docs, acceptance

- `agora.core.config` reads flags from `os.environ` directly; there is
  no dotenv mechanism in this repo. Verify how the GUI and CLI are
  launched on this box and document the export lines there and in the
  README flags section:

  ```bash
  export AGORA_ENABLE_EVENT_SYSTEM=1
  export AGORA_ENABLE_DISPATCHER=1
  export AGORA_ENABLE_SCHEDULER=1
  ```

  Adding python-dotenv is OUT of scope.
- Acceptance (run it, then stand down): with the three flags exported,
  create a one-minute heartbeat routed to a LOCAL-model agent (dev-ops
  or the hybrid — zero cloud spend; do NOT point acceptance at a cloud
  agent):

  ```bash
  agora schedule add --name accept-heartbeat \
    --expression "every 1 minutes" --source-type schedule \
    --source-instance accept-heartbeat --payload '{"task": "reply OK"}'
  agora dispatch-rule add --source-type schedule \
    --source-instance accept-heartbeat --agent dev-ops
  ```

  Then start a CLI chat (`start_event_system()` runs at boot — see
  cli/main.py ~line 638) or the GUI, and confirm within ~2 minutes:
  log lines "Scheduler started" and dispatcher routing activity; a new
  `agent_executions` row for the heartbeat; `agora schedule list`
  showing last_fired/next_fire advancing. Finish by DISABLING (not
  deleting) `accept-heartbeat` — the row is future Mission Control
  test data. Real production schedules (board sweeps, inbox polls) are
  the operator's move after this lands, not part of this session.
- Note: the dispatcher's daily cost gating exists as a backstop, but
  acceptance must not lean on it — route local, disable after.

## Tests

- Wiring test mirroring the house pattern in
  `tests/unit/test_dispatcher.py` (monkeypatch the env flags, reload
  `agora.core.config`, drive `start_event_system()`): scheduler is
  constructed and started when EVENT_SYSTEM+SCHEDULER are on; remains
  None when SCHEDULER is off; `release_all()` stops it and nulls it.
- CLI tests for the dispatch-rule group at whatever depth the schedule
  group is covered — mirror, don't exceed.
- Full suite green before and after.

## Scope out (relitigation guards)

- No Mission Control / GUI panel (separate, later brief).
- No separate scheduler process or service unit — in-process hosting
  is the ruling.
- No dotenv, no adapter enablement, no triage/notifications flags, no
  changes to Scheduler/Dispatcher internals, no production schedules.

## Session start checklist

1. `git status` clean on `main`; full suite green as baseline.
2. Read this brief top to bottom; read the Dispatcher block in
   `start_event_system()` and the stop blocks in `release_all()`
   (orchestrator.py), plus the `schedule` CLI group and its resolver
   helper (cli/main.py ~1180–1330) before editing.
3. Units in order 1→3; commit per unit with `daemon-host:` prefix.

**Effort:** ~0.5 session. The diff is thin glue; the care is in exact
symmetry with the Dispatcher pattern (lazy imports, try/except/None,
stop ordering) and in the NULL-vs-empty source_instance distinction in
the CLI.
