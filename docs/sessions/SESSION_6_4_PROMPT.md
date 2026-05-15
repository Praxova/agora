# Session 6.4 — GUI Integration

**Tool:** Claude Desktop (Agora GUI session, PySide6/Qt6 widget work)  
**Scope:** Add hybrid execution visibility to the Agora GUI.  
**Depends on:** Sessions 6.1 + 6.2 + 6.3 complete  
**Estimated:** 1 session  

---

## Context

Agora's hybrid cloud/local tool execution is fully wired:
- Hybrid module: `src/agora/hybrid/` (models, local_agent, compressor, bridge)
- Orchestrator handles `runtime_type="hybrid"` agents
- `tool-proxy` agent YAML exists in `config/agents/`

This session adds GUI support so users can see hybrid execution status, monitor task progress, and configure hybrid settings.

**Project root:** `/home/alton/projects/agora`  
**GUI entry point:** `agora gui` (launches `src/agora/ui/app.py`)  

---

## Agora GUI Architecture (Read First)

Read `docs/GUI.md` for the full widget inventory. Key patterns:

### Application structure
- `src/agora/ui/app.py` — `AgoraApp` class, creates QApplication, initializes core components
- `src/agora/ui/main_window.py` — `MainWindow` with left sidebar (agent directory) and right panel (stacked widgets)
- `src/agora/ui/widgets/` — individual panel widgets

### Widget pattern
Every panel widget follows this pattern:
```python
class SomePanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._setup_ui()
    
    def _setup_ui(self):
        layout = QVBoxLayout(self)
        # Build the UI
    
    async def refresh(self):
        # Reload data from orchestrator/DB
```

### Async in Qt
- `QtAsyncio` runs the async event loop
- `asyncio.ensure_future()` bridges Qt signals → async methods
- `QTimer.singleShot(0, ...)` defers async init
- Modal dialogs CANNOT be called from async methods (use sync confirmation + deferred async)


### Existing widgets to reference for patterns
- `src/agora/ui/widgets/mcp_dashboard.py` — MCP server status dashboard (similar to what we need for hybrid status)
- `src/agora/ui/widgets/usage_panel.py` — Usage/cost tracking panel (similar data-driven refresh pattern)
- `src/agora/ui/widgets/agent_directory.py` — Agent list with status indicators

---

## Your Task: Three GUI Changes

### Change 1: Hybrid badge in Agent Directory

**File:** `src/agora/ui/widgets/agent_directory.py`

In the agent list, hybrid agents should show a visual indicator. When populating the agent list, check `config.runtime_type`:

- `"messages"` → no badge (default, current behavior)
- `"code"` → existing code agent indicator (if any)
- `"hybrid"` → add a small "LOCAL" badge or icon next to the agent name

This should be minimal — a QLabel with a colored background, or a text suffix like `[LOCAL]` in a different color. Look at how the existing agent directory renders agents and add the indicator consistently.

### Change 2: Hybrid Status Panel

**File:** `src/agora/ui/widgets/hybrid_panel.py` (NEW)

A new panel widget showing the hybrid execution system status. Add it to the main window's panel stack alongside the existing MCP Dashboard and Usage panels.

**Panel contents:**

**Top section — Connection status:**
- Ollama model name and endpoint
- Connection status (connected / disconnected / not configured)
- MCP servers connected to the local agent (name + tool count)

**Middle section — Recent tasks:**
- A QTableWidget showing the last N tasks executed locally
- Columns: Task ID, Status, Tool Calls, Duration, Timestamp
- Data source: either in-memory list on the bridge, or a new `hybrid_tasks` DB table

**Bottom section — Configuration:**
- Current model selection (read-only display for now)
- Token budget setting
- Task timeout setting
- A "Test Connection" button that pings Ollama's health endpoint

**Refresh pattern:**
```python
async def refresh(self):
    """Refresh hybrid status from the orchestrator."""
    # Check if tool-proxy agent has an active runtime
    tool_proxy = self.orchestrator.registry.get("tool-proxy")
    if not tool_proxy:
        self._show_not_configured()
        return
    
    runtime = self.orchestrator._runtimes.get("tool-proxy")
    if runtime and hasattr(runtime, 'provider'):
        is_healthy = await runtime.provider.health_check()
        self._update_status(is_healthy, runtime)
    else:
        self._show_inactive()
```


### Change 3: Register Panel in Main Window

**File:** `src/agora/ui/main_window.py`

Add the hybrid panel to the main window's panel stack. Look at how existing panels (MCP Dashboard, Usage Panel) are added and follow the same pattern:

1. Import `HybridPanel` from widgets
2. Create it in `_setup_panels()` or equivalent
3. Add a sidebar entry or menu item to switch to it
4. Wire the refresh to trigger on panel activation

---

## Important: Qt/Async Constraints

Remember these critical patterns from Agora's architecture:

1. **Never call blocking I/O from the Qt main thread.** Use `asyncio.ensure_future()` or dispatch to background threads.

2. **Modal dialogs cannot be called from async methods.** The "Test Connection" button handler should be:
   ```python
   def _on_test_connection_clicked(self):
       asyncio.ensure_future(self._test_connection())
   
   async def _test_connection(self):
       # Do the actual async health check here
       is_healthy = await provider.health_check()
       # Update UI
       self._status_label.setText("Connected" if is_healthy else "Failed")
   ```

3. **`asyncio.sleep(0)` for Qt responsiveness.** If iterating over data in an async method, yield periodically.

4. **MCP under QtAsyncio** requires background thread with `SelectorEventLoop`. The `MCPManager` handles this internally — don't add your own threading.

---

## Coding Standards for Qt Widgets

- Match existing widget style (font sizes, spacing, color scheme)
- Use `QVBoxLayout` / `QHBoxLayout` for layout
- Status indicators: green = healthy, yellow = warning, red = error, gray = inactive
- Table widgets: alternating row colors, sortable columns where appropriate
- All labels should use sentence case
- Widget must be functional without Ollama running (graceful degradation — show "Not configured" or "Ollama not reachable")

---

## Deliverables

After completion, verify:
1. `agora gui` launches without errors
2. Tool-proxy agent shows `[LOCAL]` badge in agent directory
3. Hybrid panel is accessible from the sidebar/menu
4. Panel shows "Not configured" gracefully if Ollama is not running
5. If Ollama IS running: panel shows model, connection status, MCP servers
6. `make test` — existing tests still pass
7. Files created:
   - `src/agora/ui/widgets/hybrid_panel.py`
8. Files modified:
   - `src/agora/ui/widgets/agent_directory.py` — hybrid badge
   - `src/agora/ui/main_window.py` — panel registration
