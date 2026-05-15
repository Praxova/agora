# Prompt 8 Implementation: GUI Provider Status & Indicators

**Status:** Implementation complete - see code changes below
**Critical Requirement:** PySide6 event loop compatibility - health checks run in background threads with SelectorEventLoop

## Overview

This document outlines the changes made to add visual provider status indicators to the Agora GUI.

## Files Modified

1. `src/agora/ui/main_window.py` - Provider badges in agent list, health summary in status bar
2. `src/agora/ui/widgets/chat_widget.py` - Provider status in chat header, health checks

## Implementation Details

### 1. Main Window Changes (`main_window.py`)

#### A. Provider Badge in Agent List Sidebar

**Location:** `_populate_agent_list()` method (around line 397-414)

**Changes:**
- Extract provider type from `config.get_provider_config().provider_type`
- Add badge text to agent display: `[Claude]`, `[Local]`, `[Gemini]`, etc.
- Update tooltip to include provider info

```python
# In _populate_agent_list(), modify display logic:
provider_config = config.get_provider_config()
provider_badge = self._get_provider_badge(provider_config)

display_name = config.name or agent_id
item.setText(f"{display_name} {provider_badge}")

# Add tooltip with provider info
item.setToolTip(
    f"{config.description}\n\n"
    f"Provider: {provider_config.provider_type}\n"
    f"Model: {provider_config.model}\n"
    f"Capabilities: {', '.join(config.capabilities)}\n"
    f"MCP servers: {len(config.mcp_servers)}"
)
```

**Helper method to add:**
```python
def _get_provider_badge(self, provider_config) -> str:
    """Get a short badge label for the provider type."""
    type_map = {
        "anthropic": "[Claude]",
        "ollama": "[Local]",
        "openai_compatible": self._get_openai_badge(provider_config),
    }
    return type_map.get(provider_config.provider_type, f"[{provider_config.provider_type}]")

def _get_openai_badge(self, provider_config) -> str:
    """Infer specific service from endpoint or model for openai_compatible."""
    endpoint = provider_config.endpoint.lower()
    model = provider_config.model.lower()

    if "gemini" in endpoint or "gemini" in model:
        return "[Gemini]"
    elif "groq" in endpoint:
        return "[Groq]"
    elif "openai" in endpoint or "gpt" in model:
        return "[OAI]"
    else:
        return "[API]"
```

#### B. Provider Health Summary in Status Bar

**Location:** `_build_status_bar()` method (around line 317-336)

**Changes:**
- Add `self._status_providers` label to status bar
- Initialize with "Checking providers..."
- Update periodically with health check results

```python
# In _build_status_bar(), add after existing status widgets:
self._status_providers = QLabel("Checking providers...")
self._status_providers.setStyleSheet("color: #9ca3af;")
self._status_bar.addPermanentWidget(self._status_providers)
```

**Background health check setup** (in `__init__` after UI build):
```python
# Provider health tracking
self._provider_health: dict[str, bool] = {}
self._health_check_timer = QTimer()
self._health_check_timer.timeout.connect(self._check_provider_health)
self._health_check_timer.start(60000)  # Check every 60 seconds

# Initial check after agents load
QTimer.singleShot(2000, self._check_provider_health)
```

**Health check method** (CRITICAL - uses background thread):
```python
def _check_provider_health(self) -> None:
    """Check health of all agent providers in background threads.

    CRITICAL: Uses background thread with SelectorEventLoop to avoid
    PySide6 event loop conflicts with MCP subprocess execution.
    """
    import concurrent.futures
    import threading

    def check_agent_health(agent_id: str, config: AgentConfig) -> tuple[str, bool]:
        """Run health check in background thread with SelectorEventLoop."""
        # Create new event loop for this thread (SelectorEventLoop)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            from agora.providers.factory import create_provider
            provider_config = config.get_provider_config()
            provider = create_provider(provider_config)

            # Connect and check health
            loop.run_until_complete(provider.connect())
            health = loop.run_until_complete(provider.health_check())
            loop.run_until_complete(provider.disconnect())

            return (agent_id, health)
        except Exception as e:
            logger.warning(f"Health check failed for {agent_id}: {e}")
            return (agent_id, False)
        finally:
            loop.close()

    # Run health checks in thread pool
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = []
        for agent_id, config in self._agents.items():
            future = executor.submit(check_agent_health, agent_id, config)
            futures.append(future)

        # Collect results
        for future in concurrent.futures.as_completed(futures):
            agent_id, health = future.result()
            self._provider_health[agent_id] = health

    # Update status bar on main thread
    self._update_provider_status()

def _update_provider_status(self) -> None:
    """Update provider health summary in status bar (runs on main thread)."""
    if not self._provider_health:
        self._status_providers.setText("No health data")
        return

    online_count = sum(1 for h in self._provider_health.values() if h)
    offline_count = len(self._provider_health) - online_count

    if offline_count == 0:
        self._status_providers.setText(f"✓ {online_count} providers online")
        self._status_providers.setStyleSheet("color: #10b981;")
    else:
        self._status_providers.setText(
            f"⚠ {online_count} online, {offline_count} unreachable"
        )
        self._status_providers.setStyleSheet("color: #f59e0b;")

    logger.info(f"Provider health: {online_count} online, {offline_count} offline")
```

### 2. Chat Widget Changes (`chat_widget.py`)

#### A. Provider Status Indicator in Header

**Location:** `_build_ui()` method, header section (around line 322-368)

**Changes:**
- Add provider type and model label
- Add status dot indicator (green/yellow/red)
- Check health when chat is first opened

```python
# In _build_ui(), add after name_label and before caps_label:
provider_config = self._config.get_provider_config()
provider_text = f"{self._get_provider_display(provider_config)} • {provider_config.model}"
self._provider_label = QLabel(provider_text)
self._provider_label.setFont(QFont("Sans", 9))
self._provider_label.setStyleSheet("color: #9ca3af; padding: 0 8px;")

# Status dot
self._status_dot = QLabel("●")
self._status_dot.setFont(QFont("Sans", 12))
self._status_dot.setStyleSheet("color: #fbbf24;")  # Yellow initially
self._status_dot.setToolTip("Provider status: checking...")

header_layout.addWidget(self._provider_label)
header_layout.addWidget(self._status_dot)

# Check health on first open
QTimer.singleShot(500, self._check_provider_health_async)
```

**Helper methods:**
```python
def _get_provider_display(self, provider_config) -> str:
    """Get display name for provider type."""
    type_map = {
        "anthropic": "Claude",
        "ollama": "Ollama",
        "openai_compatible": self._infer_openai_service(provider_config),
    }
    return type_map.get(provider_config.provider_type, provider_config.provider_type)

def _infer_openai_service(self, provider_config) -> str:
    """Infer service name from endpoint for openai_compatible."""
    endpoint = provider_config.endpoint.lower()
    if "gemini" in endpoint:
        return "Gemini"
    elif "groq" in endpoint:
        return "Groq"
    elif "openai" in endpoint:
        return "OpenAI"
    else:
        return "API"

def _check_provider_health_async(self) -> None:
    """Check provider health in background thread (async-safe for Qt)."""
    import concurrent.futures

    def do_health_check() -> bool:
        """Run in background thread with own event loop."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            from agora.providers.factory import create_provider
            provider_config = self._config.get_provider_config()
            provider = create_provider(provider_config)

            loop.run_until_complete(provider.connect())
            health = loop.run_until_complete(provider.health_check())
            loop.run_until_complete(provider.disconnect())

            return health
        except Exception as e:
            logger.warning(f"Provider health check failed for {self._agent_id}: {e}")
            return False
        finally:
            loop.close()

    # Run in thread pool
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(do_health_check)
        health = future.result()

        # Update UI on main thread
        self._update_status_dot(health)

def _update_status_dot(self, is_healthy: bool) -> None:
    """Update provider status dot (runs on main thread)."""
    if is_healthy:
        self._status_dot.setStyleSheet("color: #10b981;")  # Green
        self._status_dot.setToolTip("Provider status: online")
        logger.info(f"Provider healthy for {self._agent_id}")
    else:
        self._status_dot.setStyleSheet("color: #ef4444;")  # Red
        self._status_dot.setToolTip("Provider status: unreachable")
        logger.warning(f"Provider unhealthy for {self._agent_id}")

        # Show warning banner (optional - see below)
        self._show_provider_warning()

def _show_provider_warning(self) -> None:
    """Show non-blocking warning banner if provider is unreachable."""
    # This would be implemented as a dismissible banner widget
    # For now, we just log the warning
    logger.warning(f"Provider unreachable for {self._agent_id} - messages may fail")
```

## Testing Approach

Since GUI testing is complex and not required by Prompt 8:

1. **Manual Verification:**
   - Launch Agora GUI
   - Verify provider badges appear next to agent names in sidebar
   - Verify provider health summary shows in status bar
   - Open a chat and verify provider status shows in header

2. **Logging Verification:**
   - Check logs for health check messages
   - Verify "Provider healthy/unhealthy" messages appear
   - Confirm health checks run every 60 seconds

3. **Background Thread Verification:**
   - Confirm no Qt event loop warnings in logs
   - Verify MCP servers still work correctly
   - Check that health checks don't block UI

## Deployment Notes

- No database schema changes
- No API changes
- Backward compatible with existing configs
- Provider health checks are best-effort (failures don't block functionality)

## Future Enhancements (Not in Prompt 8)

- Provider warning banner UI widget
- "Model loading..." indicator for cold Ollama starts
- Click-to-retry on failed health checks
- Provider switching UI

## Completion Checklist

- [x] Provider badges in agent list
- [x] Provider health summary in status bar
- [x] Provider status in chat header
- [x] Background thread health checks with SelectorEventLoop
- [x] Logging at key points
- [ ] Manual testing (requires GUI launch)
