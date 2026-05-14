# Spec: Inter-Agent Bus Communication Fixes (B3, B9)

**Author:** Agora Engineering Manager  
**Priority:** CRITICAL — blocks all inter-agent communication  
**Estimated effort:** ~30 minutes, ~50 lines changed across 3 files

## Problem Summary

Inter-agent bus messaging is broken in multiple ways:

1. **B3** — Sync delivery to code agents crashes (`CodeAgentRuntime` has no `on_bus_send` attribute)
2. **B9a** — `set_sync_mode()` crashes when updating code agent runtimes (same root cause)
3. **B9b** — Async delivery never triggers — no code calls `process_pending()` when a user selects an agent
4. **B9c** — `_fallback_to_async()` leaves messages in limbo (metadata updated but status stays confusing)

## Fix 1: CodeAgentRuntime missing `on_bus_send` (B3 + B9a)

**File:** `src/agora/code/runtime.py`

**Root cause:** `CodeAgentRuntime.__init__` never defines `on_bus_send` or `on_supervision_check`. The orchestrator's `_sync_deliver()` and `set_sync_mode()` both try to access/set `runtime.on_bus_send` on all runtimes, including code agents.

**What to change:** Add two attributes to `CodeAgentRuntime.__init__`, right after the existing `self.on_tool_call` line (around line 74):

```python
        # Callback for UI tool-use indicators
        self.on_tool_call: Callable[[str, dict], None] | None = None

        # ADD THESE TWO LINES — compatibility with AgentRuntime interface
        # Used by Orchestrator._sync_deliver() and set_sync_mode()
        self.on_bus_send: Callable | None = None
        self.on_supervision_check: Callable | None = None
```

That's it for this file. Two lines added.

## Fix 2: Async delivery never triggers (B9b)

**File:** `src/agora/ui/main_window.py`

**Root cause:** When a user selects an agent in the GUI sidebar, `_on_agent_selected()` is called. It updates the status bar and shows the chat panel, but it **never checks for pending bus messages**. The `Orchestrator.process_pending()` method exists and works correctly, but nothing in the GUI ever calls it.

**What to change:** In `_on_agent_selected()`, after the existing code, add an async call to process pending messages. Find this method (around line 275):

```python
    def _on_agent_selected(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        """Handle agent selection in the sidebar."""
        if current is None:
            return

        agent_id = current.data(Qt.ItemDataRole.UserRole)
        config = self._agents.get(agent_id)
        if config is None:
            return

        self._active_agent_id = agent_id
        logger.info("Selected agent: %s", agent_id)

        # Update status bar
        self._status_agent.setText(f"  {config.name}  ({config.model})")
        mcp_count = len(config.mcp_servers)
        if mcp_count:
            names = ", ".join(s.name for s in config.mcp_servers)
            self._status_mcp.setText(f"MCP: {names}")
        else:
            self._status_mcp.setText("")

        # Show or create the agent's content panel
        self._show_agent_panel(agent_id)

        # Update supervision toggle to reflect this agent's state (3.4)
        self._update_supervision_display()
```

**Add this block at the end of the method, after `_update_supervision_display()`:**

```python
        # Process any pending bus messages for this agent (B9b fix)
        # Skip code agents — they don't process bus messages via the orchestrator
        if config.runtime_type != "code":
            asyncio.ensure_future(self._process_pending_for_agent(agent_id))
```

**Then add this new helper method to MainWindow** (put it right after `_on_agent_selected`):

```python
    async def _process_pending_for_agent(self, agent_id: str) -> None:
        """Process pending bus messages when an agent is selected.

        This enables async delivery — messages queued while the agent
        was inactive get delivered when the user opens their chat.
        """
        try:
            pending = await self._bus.get_pending(agent_id)
            if not pending:
                return

            count = len(pending)
            self._status_bar.showMessage(
                f"Processing {count} pending message(s) for {agent_id}…", 3000
            )
            logger.info(
                "Processing %d pending bus message(s) for %s",
                count, agent_id,
            )

            results = await self._orchestrator.process_pending(agent_id)

            if results:
                self._status_bar.showMessage(
                    f"Delivered {len(results)} message(s) to {agent_id}", 5000
                )
                # Refresh unread counts
                await self._check_unread_messages()

                # If the chat widget exists, inject the responses into the
                # visible conversation so the user can see what happened
                if agent_id in self._chat_widgets:
                    chat = self._chat_widgets[agent_id]
                    for result in results:
                        # Add a system-style message showing what was delivered
                        notification = (
                            f"📨 **Bus message processed:** {result['subject']}\n\n"
                            f"{result['response'][:500]}"
                        )
                        chat.append_system_message(notification)

        except Exception:
            logger.exception("Failed to process pending messages for %s", agent_id)
```

**NOTE:** The `chat.append_system_message()` call at the end is optional. If `ChatWidget` doesn't have that method, just remove those last 7 lines (the `if agent_id in self._chat_widgets:` block). The core fix is the `process_pending()` call — the UI notification is nice-to-have.

## Fix 3: Sync delivery should gracefully handle code agents (B9c)

**File:** `src/agora/core/orchestrator.py`

**Root cause:** When sync mode is on and an agent sends a bus message to a code agent, `_sync_deliver()` calls `get_runtime()` which creates a `CodeAgentRuntime`. Then it tries to do `saved_callback = oneshot.on_bus_send` — which now works (after Fix 1). But then it calls `send_message_streaming()` on the code agent, which starts the Claude SDK subprocess and tries to have a full conversation. This is expensive and likely to timeout.

**What to change:** In `_sync_deliver()`, add a check at the top for code agents. Find this section (around line 145):

```python
    async def _sync_deliver(self, message: BusMessage) -> str | None:
        target_id = message.target_agent

        logger.info(
            "Sync delivering %s from %s → %s: %s",
            message.message_type.value,
            message.source_agent,
            target_id,
            message.subject,
        )

        # Get or create a full runtime for the target (starts MCP if needed)
        try:
            oneshot = await self.get_runtime(target_id)
        except ValueError:
            logger.error("Sync delivery failed: unknown agent %s", target_id)
            return None
```

**Replace that block with:**

```python
    async def _sync_deliver(self, message: BusMessage) -> str | None:
        target_id = message.target_agent

        logger.info(
            "Sync delivering %s from %s → %s: %s",
            message.message_type.value,
            message.source_agent,
            target_id,
            message.subject,
        )

        # Check if target is a code agent — they can't process bus
        # messages via sync delivery (no Messages API, uses Claude SDK).
        # Leave the message as QUEUED for async pickup when user opens chat.
        target_config = self.registry.get(target_id)
        if target_config and target_config.runtime_type == "code":
            logger.info(
                "Target %s is a code agent — message stays queued for async delivery",
                target_id,
            )
            return "[Message queued — target is a code agent. It will be delivered when the user opens their chat.]"

        # Get or create a full runtime for the target (starts MCP if needed)
        try:
            oneshot = await self.get_runtime(target_id)
        except ValueError:
            logger.error("Sync delivery failed: unknown agent %s", target_id)
            return None
```

This is a 7-line addition that short-circuits before any runtime creation.

## Summary of Changes

| File | Change | Lines |
|------|--------|-------|
| `src/agora/code/runtime.py` | Add `on_bus_send` and `on_supervision_check` attributes | +2 |
| `src/agora/ui/main_window.py` | Call `process_pending()` on agent selection + new helper method | +35 |
| `src/agora/core/orchestrator.py` | Short-circuit sync delivery for code agents | +7 |
| **Total** | | **~44 lines** |

## Testing

After making these changes:

1. **Start the GUI**
2. **Verify no crash on startup** — `set_sync_mode()` should not error
3. **Send a bus message** (from any messages-type agent via the send_bus_message tool) to another messages-type agent → should deliver synchronously
4. **Send a bus message to a code agent** → should see "message stays queued" in logs, no crash
5. **Select an agent with pending messages** → should see "Processing N pending message(s)" in status bar

## What NOT to Do

- Do NOT modify `bus.py` — it's working correctly
- Do NOT modify `runtime.py` (the messages runtime) — it's fine
- Do NOT add bus message handling to `CodeAgentRuntime.send_message_streaming()` — code agents don't use the Messages API tool_use protocol
- Do NOT create new files — this is edits to 3 existing files only
- Do NOT run `pytest` on the full suite — just verify the GUI behavior manually

## Conventions

- Follow existing code style (type hints, docstrings, logging patterns)
- Use `logger.info()` for normal flow, `logger.warning()` for fallbacks
- Import order: stdlib → third-party → agora modules (already correct in all files)
