Agora: Event Watcher Service — New Sprint
I need to design and build an event watcher service for the Agora multi-agent platform. This is a background service that polls external sources (initially Microsoft 365 email and Discord) on a schedule and injects events into the Agora message bus when something relevant arrives, waking up the appropriate agent autonomously without human involvement.
Current state relevant to this sprint:

Agora is at /home/alton/projects/agora
Microsoft 365 email is working via elyxlz/microsoft-mcp (local clone at ~/projects/microsoft-mcp), using cached device-code tokens in ~/.microsoft_mcp_token_cache.json
Discord is handled by a discord-bridge service (check /home/alton/projects/agora/services/discord_bridge/ for its current implementation — it may already have event listening capability)
The Agora message bus is SQLite-backed with async delivery — bus messages trigger agent responses
The platform uses asyncio throughout, PySide6/Qt6 for GUI, aiosqlite for DB

What I need:
A lightweight, always-on watcher service that:

Polls configured external sources per-agent on a schedule (e.g. every 5 min for email)
Detects new/relevant events (new email, new Discord message in a watched channel)
Emits a bus message to the appropriate target agent with the event content
Is configurable per-agent (which sources to watch, poll interval, filters)
Integrates cleanly with Agora's existing asyncio architecture
Survives restarts gracefully (tracks what it has already seen)

Start by: Reading the project prompt at /mnt/project/agora-project-prompt.md, then examining the discord-bridge service and the existing bus/orchestrator code to understand the integration points before designing anything.
