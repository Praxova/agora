# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Agora CLI — command-line interface for the orchestration platform.

Both the CLI and the GUI (Phase 3+) are active interfaces to Agora.
The CLI is suitable for scripting, automation, and headless deployments;
the GUI provides the interactive agent conversation and monitoring experience.
"""

from __future__ import annotations

import asyncio
import logging
import os

import click
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

from agora.core.bus import MessageBus
from agora.core.config import AGENTS_CONFIG_DIR, DATABASE_URL, DB_PATH
from agora.core.database import Database
from agora.core.models import BusMessage, MessageType
from agora.core.orchestrator import Orchestrator
from agora.core.registry import AgentRegistry
from agora.core.runtime import AgentRuntime

console = Console()


def run_async(coro):
    """Helper to run async code from synchronous Click commands."""
    return asyncio.run(coro)


async def _load_system() -> tuple[Database, AgentRegistry, MessageBus]:
    """Spin up database, registry, and message bus."""
    db = Database(DATABASE_URL)
    await db.connect()
    registry = AgentRegistry(db)
    await registry.load_from_directory(AGENTS_CONFIG_DIR)
    bus = MessageBus(db)
    return db, registry, bus


# ---------------------------------------------------------------------------
# Top-level group
# ---------------------------------------------------------------------------

@click.group()
@click.option("--debug", is_flag=True, help="Enable debug logging")
@click.version_option(package_name="agora")
def cli(debug: bool) -> None:
    """Agora — Multi-agent orchestration platform for Claude."""
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


# ---------------------------------------------------------------------------
# Agent commands
# ---------------------------------------------------------------------------

@cli.command()
def agents() -> None:
    """List all registered agents and their capabilities."""

    async def _run():
        db, registry, _ = await _load_system()
        try:
            agent_list = registry.list_agents()
            if not agent_list:
                console.print("[dim]No agents configured. Add YAML files to config/agents/[/dim]")
                return

            table = Table(title="Registered Agents")
            table.add_column("ID", style="cyan", no_wrap=True)
            table.add_column("Name", style="bold")
            table.add_column("Model", style="dim")
            table.add_column("Capabilities", style="green")
            table.add_column("Artifacts", style="yellow")

            for agent in agent_list:
                table.add_row(
                    agent.agent_id,
                    agent.name,
                    agent.model.split("-")[-1][:12],
                    ", ".join(agent.capabilities[:3])
                    + ("..." if len(agent.capabilities) > 3 else ""),
                    ", ".join(agent.can_provide_artifacts[:2])
                    + ("..." if len(agent.can_provide_artifacts) > 2 else ""),
                )
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


@cli.command()
@click.argument("capability")
def find(capability: str) -> None:
    """Find agents that match a capability keyword."""

    async def _run():
        db, registry, _ = await _load_system()
        try:
            matches = registry.find_by_capability(capability)
            if not matches:
                console.print(f"[dim]No agents match capability: {capability}[/dim]")
                return

            console.print(f"[bold]Agents matching '{capability}':[/bold]\n")
            for agent in matches:
                console.print(f"  [cyan]{agent.agent_id}[/cyan] — {agent.description.strip()}")
        finally:
            await db.close()

    run_async(_run())


@cli.command("registry-prompt")
def registry_prompt() -> None:
    """Show the registry prompt that gets injected into agent system prompts."""

    async def _run():
        db, registry, _ = await _load_system()
        try:
            prompt = registry.build_registry_prompt()
            console.print(prompt)
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Bus commands
# ---------------------------------------------------------------------------

@cli.group()
def bus() -> None:
    """View and manage the inter-agent message bus."""
    pass


@bus.command("list")
@click.option("--agent", "-a", help="Filter by agent ID (source or target)")
@click.option(
    "--type", "-t", "msg_type",
    type=click.Choice(["query", "response", "artifact", "notification"]),
    help="Filter by message type",
)
@click.option("--limit", "-n", default=20, help="Number of messages to show")
def bus_list(agent: str | None, msg_type: str | None, limit: int) -> None:
    """List messages on the bus."""

    async def _run():
        db, _, message_bus = await _load_system()
        try:
            mt = MessageType(msg_type) if msg_type else None
            history = await message_bus.get_history(
                agent_id=agent, message_type=mt, limit=limit
            )

            if not history:
                console.print("[dim]No messages on the bus.[/dim]")
                return

            table = Table(title=f"Message Bus ({len(history)} messages)")
            table.add_column("ID", style="dim", no_wrap=True, max_width=8)
            table.add_column("Type", style="bold", no_wrap=True)
            table.add_column("From", style="cyan", no_wrap=True)
            table.add_column("To", style="cyan", no_wrap=True)
            table.add_column("Subject", style="white")
            table.add_column("Status", no_wrap=True)
            table.add_column("Time", style="dim", no_wrap=True)

            status_colors = {
                "queued": "yellow",
                "delivered": "blue",
                "read": "green",
                "failed": "red",
            }

            for msg in history:
                color = status_colors.get(msg.status.value, "white")
                table.add_row(
                    msg.message_id[:8],
                    msg.message_type.value,
                    msg.source_agent,
                    msg.target_agent,
                    msg.subject,
                    f"[{color}]{msg.status.value}[/{color}]",
                    msg.created_at.strftime("%H:%M:%S"),
                )
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


@bus.command("send")
@click.argument("source")
@click.argument("target")
@click.argument("subject")
@click.option(
    "--type", "-t", "msg_type",
    type=click.Choice(["query", "response", "artifact", "notification"]),
    default="query",
    help="Message type (default: query)",
)
@click.option("--content", "-c", help="Message body (prompted if omitted)")
@click.option("--correlation", help="Correlation ID to link to a previous message")
def bus_send(
    source: str,
    target: str,
    subject: str,
    msg_type: str,
    content: str | None,
    correlation: str | None,
) -> None:
    """Manually send a message between agents.

    Example: agora bus send engineering-manager programmer "Review the schema"
    """

    async def _run():
        db, registry, message_bus = await _load_system()
        try:
            if not registry.get(source):
                console.print(f"[red]Unknown source agent: {source}[/red]")
                console.print(
                    f"Available: {', '.join(a.agent_id for a in registry.list_agents())}"
                )
                return
            if not registry.get(target):
                console.print(f"[red]Unknown target agent: {target}[/red]")
                console.print(
                    f"Available: {', '.join(a.agent_id for a in registry.list_agents())}"
                )
                return

            body = content
            if not body:
                body = click.edit(
                    f"# Message from {source} to {target}\n"
                    f"# Subject: {subject}\n"
                    f"# Type: {msg_type}\n"
                    f"# Lines starting with # are removed.\n\n"
                )
                if body:
                    body = "\n".join(
                        line for line in body.splitlines()
                        if not line.startswith("#")
                    ).strip()

                if not body:
                    console.print("[dim]No content provided. Message cancelled.[/dim]")
                    return

            msg = BusMessage(
                message_type=MessageType(msg_type),
                source_agent=source,
                target_agent=target,
                subject=subject,
                content=body,
                correlation_id=correlation,
            )
            result = await message_bus.publish(msg)

            console.print(
                f"[green]✓ Published {msg_type}[/green] "
                f"[cyan]{source}[/cyan] → [cyan]{target}[/cyan]: {subject}"
            )
            console.print(f"  [dim]ID: {result.message_id}[/dim]")
        finally:
            await db.close()

    run_async(_run())


@bus.command("pending")
@click.argument("agent_id")
def bus_pending(agent_id: str) -> None:
    """Show queued messages waiting for an agent."""

    async def _run():
        db, _, message_bus = await _load_system()
        try:
            pending = await message_bus.get_pending(agent_id)
            if not pending:
                console.print(f"[dim]No pending messages for {agent_id}.[/dim]")
                return

            console.print(f"[bold]Pending messages for {agent_id}:[/bold]\n")
            for msg in pending:
                panel = Panel(
                    msg.content,
                    title=(
                        f"[bold]{msg.message_type.value}[/bold] "
                        f"from [cyan]{msg.source_agent}[/cyan]"
                    ),
                    subtitle=(
                        f"ID: {msg.message_id[:8]} | "
                        f"{msg.created_at.strftime('%Y-%m-%d %H:%M:%S')}"
                    ),
                    border_style="yellow",
                )
                console.print(f"  [bold]{msg.subject}[/bold]")
                console.print(panel)
                console.print()
        finally:
            await db.close()

    run_async(_run())


@bus.command("stats")
def bus_stats() -> None:
    """Show message bus statistics."""

    async def _run():
        db, registry, message_bus = await _load_system()
        try:
            stats = await message_bus.get_stats()
            total = sum(stats.values()) if stats else 0

            table = Table(title="Message Bus Statistics")
            table.add_column("Metric", style="cyan")
            table.add_column("Count", style="bold", justify="right")

            table.add_row("Total messages", str(total))
            table.add_row("Queued", str(stats.get("queued", 0)))
            table.add_row("Delivered", str(stats.get("delivered", 0)))
            table.add_row("Read", str(stats.get("read", 0)))
            table.add_row("Failed", str(stats.get("failed", 0)))
            console.print(table)

            agents = registry.list_agents()
            if agents:
                console.print()
                agent_table = Table(title="Pending by Agent")
                agent_table.add_column("Agent", style="cyan")
                agent_table.add_column("Pending", justify="right")

                for agent in agents:
                    pending = await message_bus.get_pending(agent.agent_id)
                    count = len(pending)
                    style = "yellow bold" if count > 0 else "dim"
                    agent_table.add_row(agent.agent_id, f"[{style}]{count}[/{style}]")
                console.print(agent_table)
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Broadcast
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("subject")
@click.option("--content", "-c", help="Message body (prompted if omitted)")
@click.option("--from", "source", default="human", help="Sender ID (default: human)")
def broadcast(subject: str, content: str | None, source: str) -> None:
    """Send a notification to all agents."""

    async def _run():
        db, registry, message_bus = await _load_system()
        try:
            agents = registry.list_agents()
            if not agents:
                console.print("[dim]No agents to broadcast to.[/dim]")
                return

            body = content or subject
            sent = 0
            for agent in agents:
                msg = BusMessage(
                    message_type=MessageType.NOTIFICATION,
                    source_agent=source,
                    target_agent=agent.agent_id,
                    subject=subject,
                    content=body,
                )
                await message_bus.publish(msg)
                sent += 1

            console.print(
                f"[green]✓ Broadcast sent to {sent} agent(s):[/green] {subject}"
            )
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Local task commands
# ---------------------------------------------------------------------------

@cli.group()
def tasks() -> None:
    """View and manage local LLM task delegations."""
    pass


@tasks.command("list")
@click.option("--agent", "-a", help="Filter by requesting agent ID")
@click.option("--status", "-s",
    type=click.Choice(["pending", "running", "completed", "failed", "delivered"]),
    help="Filter by task status",
)
@click.option("--limit", "-n", default=20, help="Number of tasks to show")
def tasks_list(agent: str | None, status: str | None, limit: int) -> None:
    """List delegated local LLM tasks."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.local_tasks import LocalTaskManager
            from agora.core.models import LocalTaskStatus
            mgr = LocalTaskManager(db)

            if agent:
                all_tasks = await mgr.get_agent_tasks(agent, limit=limit)
            else:
                # Fetch by status or all recent
                if status:
                    rows = await db.fetch(
                        """SELECT * FROM local_tasks
                           WHERE status = $1
                           ORDER BY created_at DESC LIMIT $2""",
                        status, limit,
                    )
                else:
                    rows = await db.fetch(
                        "SELECT * FROM local_tasks ORDER BY created_at DESC LIMIT $1",
                        limit,
                    )
                all_tasks = [mgr._row_to_task(r) for r in rows]

            if not all_tasks:
                console.print("[dim]No local tasks found.[/dim]")
                return

            table = Table(title=f"Local Tasks ({len(all_tasks)})")
            table.add_column("ID", style="dim", no_wrap=True, max_width=8)
            table.add_column("Agent", style="cyan", no_wrap=True)
            table.add_column("Type", style="bold", no_wrap=True)
            table.add_column("Status", no_wrap=True)
            table.add_column("Model", style="dim", no_wrap=True)
            table.add_column("Prompt", style="white", max_width=40)
            table.add_column("Time", style="dim", no_wrap=True)

            status_colors = {
                "pending": "yellow",
                "running": "blue",
                "completed": "green",
                "failed": "red",
                "delivered": "dim",
            }

            for t in all_tasks:
                color = status_colors.get(t.status.value, "white")
                prompt_preview = t.prompt[:37] + "..." if len(t.prompt) > 40 else t.prompt
                table.add_row(
                    t.task_id[:8],
                    t.requesting_agent,
                    t.task_type,
                    f"[{color}]{t.status.value}[/{color}]",
                    t.model or "-",
                    prompt_preview,
                    t.created_at.strftime("%H:%M:%S"),
                )
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


@tasks.command("status")
def tasks_status() -> None:
    """Show local task system status and statistics."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            counts = {}
            for status_val in ("pending", "running", "completed", "failed", "delivered"):
                count = await db.fetchval(
                    "SELECT COUNT(*) FROM local_tasks WHERE status = $1",
                    status_val,
                )
                counts[status_val] = count

            total = sum(counts.values())
            console.print(Panel(
                f"[bold]Local Task Statistics[/bold]\n\n"
                f"  Total tasks:  {total}\n"
                f"  [yellow]Pending:[/yellow]    {counts['pending']}\n"
                f"  [blue]Running:[/blue]    {counts['running']}\n"
                f"  [green]Completed:[/green]  {counts['completed']}\n"
                f"  [red]Failed:[/red]     {counts['failed']}\n"
                f"  [dim]Delivered:[/dim]  {counts['delivered']}",
                title="Local Task Delegation",
            ))
        finally:
            await db.close()

    run_async(_run())


@tasks.command("show")
@click.argument("task_id")
def tasks_show(task_id: str) -> None:
    """Show details of a specific task (accepts partial ID)."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.local_tasks import LocalTaskManager
            mgr = LocalTaskManager(db)

            # Support partial IDs by prefix match
            row = await db.fetchrow(
                "SELECT * FROM local_tasks WHERE task_id LIKE $1 ORDER BY created_at DESC LIMIT 1",
                f"{task_id}%",
            )
            if not row:
                console.print(f"[red]No task found matching '{task_id}'[/red]")
                return

            task = mgr._row_to_task(row)
            elapsed = ""
            if task.started_at and task.completed_at:
                secs = (task.completed_at - task.started_at).total_seconds()
                elapsed = f"\n  Elapsed:     {secs:.1f}s"

            result_preview = ""
            if task.result:
                preview = task.result[:200] + "..." if len(task.result) > 200 else task.result
                result_preview = f"\n\n[bold]Result:[/bold]\n{preview}"

            error_info = ""
            if task.error:
                error_info = f"\n\n[red]Error:[/red] {task.error}"

            console.print(Panel(
                f"[bold]Task {task.task_id[:8]}...[/bold]\n\n"
                f"  Agent:       {task.requesting_agent}\n"
                f"  Type:        {task.task_type}\n"
                f"  Status:      {task.status.value}\n"
                f"  Model:       {task.model or '-'}\n"
                f"  Created:     {task.created_at.strftime('%Y-%m-%d %H:%M:%S')}"
                f"{elapsed}"
                f"\n\n[bold]Prompt:[/bold]\n{task.prompt}"
                f"{result_preview}"
                f"{error_info}",
                title="Local Task Detail",
            ))
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Chat — interactive conversation with an agent (streaming)
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("agent_id")
@click.option("--clear", is_flag=True, help="Clear conversation history before starting")
@click.option("--no-history", is_flag=True, help="Start fresh without loading prior history")
@click.option("--sync", is_flag=True, help="Enable sync delivery (agents respond in real-time)")
@click.option("--no-stream", is_flag=True, help="Disable streaming (wait for full response)")
def chat(agent_id: str, clear: bool, no_history: bool, sync: bool, no_stream: bool) -> None:
    """Start an interactive conversation with an agent.

    Example: agora chat engineering-manager
             agora chat programmer --sync
             agora chat engineering-manager --clear --no-stream

    Special commands during chat:
      /quit or /exit  — End the session
      /history        — Show conversation history
      /clear          — Clear history and start fresh
      /bus            — Show pending bus messages for this agent
      /agents         — List available agents
      /tools          — List tools available to this agent
      /sync           — Toggle sync delivery mode
      /help           — Show these commands
    """

    async def _run():
        if not os.environ.get("ANTHROPIC_API_KEY"):
            console.print(
                "[red bold]ANTHROPIC_API_KEY not set.[/red bold]\n"
                "Set it with: export ANTHROPIC_API_KEY=sk-ant-...\n"
                "Get yours at: https://console.anthropic.com/settings/keys"
            )
            return

        db, registry, message_bus = await _load_system()
        try:
            config = registry.get(agent_id)
            if not config:
                console.print(f"[red]Unknown agent: {agent_id}[/red]")
                console.print(
                    f"Available: {', '.join(a.agent_id for a in registry.list_agents())}"
                )
                return

            # Create orchestrator and get runtime
            orch = Orchestrator(
                db=db, registry=registry, bus=message_bus, sync_mode=sync
            )

            # Wire project manager for tick daemon (auto-processes bus messages)
            from agora.core.project_manager import ProjectManager
            pm = ProjectManager(registry)
            try:
                pm.load_projects()
                orch.set_project_manager(pm)
            except Exception:
                pass  # Projects dir may not exist in all environments

            await orch.start_local_tasks()
            # Start the event-driven daemon (dispatcher + source adapters)
            # when ENABLE_EVENT_SYSTEM is on. Noop otherwise.
            await orch.start_event_system()
            runtime = await orch.get_runtime(agent_id)

            # Handle history
            if clear:
                count = await runtime.clear_history()
                console.print(f"[dim]Cleared {count} history message(s).[/dim]")
            elif not no_history:
                await runtime.load_history()
                if runtime._history:
                    console.print(
                        f"[dim]Loaded {len(runtime._history)} message(s) from prior session.[/dim]"
                    )

            # Check for pending bus messages
            pending = await message_bus.get_pending(config.agent_id)
            if pending:
                console.print(
                    f"[yellow]📨 {len(pending)} pending bus message(s) will be "
                    f"delivered to {config.name}.[/yellow]"
                )

            # Delivery mode indicator
            mode = "[green]sync[/green]" if orch.sync_mode else "[yellow]async[/yellow]"

            # MCP info
            mcp_info = ""
            if runtime.mcp_manager and runtime.mcp_manager.is_started:
                status = runtime.mcp_manager.get_status()
                servers = ", ".join(status["servers"].keys())
                mcp_info = (
                    f"\n[dim]MCP: {servers} "
                    f"({status['total_tools']} tools)[/dim]"
                )

            # Welcome banner
            console.print()
            console.print(Panel(
                f"[bold]{config.name}[/bold] ({config.agent_id})\n"
                f"[dim]Model: {config.model}[/dim]\n"
                f"[dim]Capabilities: {', '.join(config.capabilities[:4])}[/dim]\n"
                f"[dim]Delivery: {mode}[/dim]"
                f"{mcp_info}\n\n"
                f"Type your message and press Enter. Type [bold]/help[/bold] for commands.",
                title="[bold green]Agora Chat[/bold green]",
                border_style="green",
            ))
            console.print()

            use_streaming = not no_stream

            # REPL loop
            while True:
                try:
                    user_input = console.input("[bold cyan]You:[/bold cyan] ").strip()
                except (EOFError, KeyboardInterrupt):
                    console.print("\n[dim]Session ended.[/dim]")
                    break

                if not user_input:
                    continue

                # Slash commands
                if user_input.startswith("/"):
                    should_continue = await _handle_slash_command(
                        user_input, runtime, config, message_bus, registry, orch
                    )
                    if should_continue is None:
                        break  # /quit
                    continue

                # Send to agent
                console.print()

                if use_streaming:
                    await _stream_response(runtime, config, user_input)
                else:
                    await _blocking_response(runtime, config, user_input)

                console.print()

        finally:
            await db.close()

    run_async(_run())


async def _handle_slash_command(
    user_input: str,
    runtime: AgentRuntime,
    config,
    message_bus: MessageBus,
    registry: AgentRegistry,
    orch: Orchestrator,
) -> bool | None:
    """Handle a slash command. Returns True to continue, None to quit."""
    cmd = user_input.lower().split()[0]

    if cmd in ("/quit", "/exit"):
        console.print("[dim]Session ended.[/dim]")
        return None
    elif cmd == "/help":
        console.print(
            "[dim]/quit, /exit  — End session\n"
            "/history      — Show conversation history\n"
            "/clear        — Clear history and start fresh\n"
            "/bus          — Show pending bus messages\n"
            "/agents       — List available agents\n"
            "/tools        — List tools available to this agent\n"
            "/sync         — Toggle sync/async delivery mode[/dim]"
        )
    elif cmd == "/history":
        if not runtime._history:
            console.print("[dim]No conversation history.[/dim]")
        else:
            for turn in runtime._history:
                role = turn["role"]
                prefix = (
                    "[cyan]You:[/cyan]"
                    if role == "user"
                    else f"[green]{config.name}:[/green]"
                )
                text = turn["content"][:200]
                if len(turn["content"]) > 200:
                    text += "..."
                console.print(f"  {prefix} {text}")
    elif cmd == "/clear":
        count = await runtime.clear_history()
        console.print(f"[dim]Cleared {count} message(s).[/dim]")
    elif cmd == "/bus":
        p = await message_bus.get_pending(config.agent_id)
        if not p:
            console.print(f"[dim]No pending messages for {config.agent_id}.[/dim]")
        else:
            for msg in p:
                console.print(
                    f"  [yellow]{msg.message_type.value}[/yellow] from "
                    f"[cyan]{msg.source_agent}[/cyan]: {msg.subject}"
                )
    elif cmd == "/agents":
        for a in registry.list_agents():
            console.print(f"  [cyan]{a.agent_id}[/cyan] — {a.name}")
    elif cmd == "/sync":
        new_mode = not orch.sync_mode
        orch.set_sync_mode(new_mode)
        label = "[green]sync[/green]" if new_mode else "[yellow]async[/yellow]"
        console.print(f"  Delivery mode: {label}")
    elif cmd == "/tools":
        tools_list = runtime._get_all_tools()
        console.print(f"[dim]{len(tools_list)} tool(s) available:[/dim]")
        for t in tools_list:
            desc = t.get("description", "")[:60]
            console.print(f"  [cyan]{t['name']}[/cyan] — {desc}")
    else:
        console.print(f"[dim]Unknown command: {cmd}. Type /help for options.[/dim]")

    return True


async def _stream_response(runtime: AgentRuntime, config, user_input: str) -> None:
    """Get a streaming response from the agent."""
    console.print(f"[bold green]{config.name}:[/bold green]")

    full_response = ""
    try:
        async for chunk in runtime.send_message_streaming(user_input):
            print(chunk, end="", flush=True)
            full_response += chunk
        print()  # Final newline
    except Exception as e:
        console.print(f"\n[red bold]API Error:[/red bold] {e}")


async def _blocking_response(runtime: AgentRuntime, config, user_input: str) -> None:
    """Get a blocking (non-streaming) response from the agent."""
    with console.status(
        f"[bold green]{config.name} is thinking...[/bold green]",
        spinner="dots",
    ):
        try:
            response = await runtime.send_message(user_input)
        except Exception as e:
            console.print(f"[red bold]API Error:[/red bold] {e}")
            return

    console.print(
        Panel(
            Markdown(response),
            title=f"[bold green]{config.name}[/bold green]",
            border_style="green",
            padding=(1, 2),
        )
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("agent_id")
def tools(agent_id: str) -> None:
    """Show MCP tools available to an agent.

    Starts the agent's configured MCP servers, discovers their tools,
    then displays them. Servers are stopped after discovery.

    Example: agora tools programmer
    """

    async def _run():
        db, registry, _ = await _load_system()
        try:
            config = registry.get(agent_id)
            if not config:
                console.print(f"[red]Unknown agent: {agent_id}[/red]")
                available = [a.agent_id for a in registry.list_agents()]
                console.print(f"Available: {', '.join(available)}")
                return

            if not config.mcp_servers:
                console.print(
                    f"[dim]{config.name} has no MCP servers configured.[/dim]"
                )
                return

            from agora.mcp.manager import MCPManager

            mgr = MCPManager(agent_id=agent_id, servers=config.mcp_servers)

            console.print(
                f"[dim]Starting MCP servers for {config.name}...[/dim]"
            )
            result = await mgr.start()

            # Always include bus tools in the display
            console.print()
            table = Table(title=f"Tools for {config.name} ({agent_id})")
            table.add_column("Tool", style="cyan", no_wrap=True)
            table.add_column("Source", style="bold")
            table.add_column("Description", style="dim", max_width=60)

            # Bus tools first
            table.add_row(
                "send_bus_message",
                "[green]bus (built-in)[/green]",
                "Send a message to another agent via the message bus",
            )

            # MCP tools
            for server_name, tool_names in result.items():
                if not tool_names:
                    table.add_row(
                        "[dim](none)[/dim]",
                        f"[red]{server_name} (failed)[/red]",
                        "",
                    )
                    continue
                for tool in mgr.get_all_tools():
                    if tool.name in tool_names:
                        desc = (tool.description or "")[:60]
                        table.add_row(
                            tool.name,
                            f"[blue]{server_name}[/blue]",
                            desc,
                        )

            console.print(table)

            # Summary
            total_mcp = sum(len(t) for t in result.values())
            console.print(
                f"\n[dim]{len(result)} server(s), "
                f"{total_mcp} MCP tool(s) + 1 bus tool = "
                f"{total_mcp + 1} total[/dim]"
            )

            await mgr.stop()
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Project activation — auto-process pending messages for all agents
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("project_id", default="_all")
def activate(project_id: str) -> None:
    """Activate a project: process all pending bus messages for its agents.

    This is the KAIROS-inspired project activation sweep. When you start
    work on a project, run this to catch up all agents on their pending
    messages without manually opening each chat.

    If no project is specified, activates all agents.
    """

    async def _run():
        db, registry, message_bus = await _load_system()
        try:
            from agora.core.orchestrator import Orchestrator
            from agora.core.project_manager import ProjectManager

            orch = Orchestrator(db=db, registry=registry, bus=message_bus, sync_mode=True)
            pm = ProjectManager(registry)
            pm.load_projects()
            orch.set_project_manager(pm)

            if project_id != "_all":
                pm.set_active(project_id)
                console.print(f"[cyan]Activating project: {pm.active_project.name}[/cyan]")
            else:
                console.print("[cyan]Activating all agents...[/cyan]")

            results = await orch.tick_daemon.activate_project(project_id)

            if results:
                total = sum(results.values())
                for agent_id, count in results.items():
                    console.print(f"  [green]✓[/green] {agent_id}: {count} message(s) processed")
                console.print(f"\n[bold]Total: {total} message(s) across {len(results)} agent(s)[/bold]")
            else:
                console.print("[dim]No pending messages for any agent.[/dim]")

            await orch.release_all()
        finally:
            await db.close()

    run_async(_run())


@cli.command()
def status() -> None:
    """Show system status: agents, bus stats, MCP servers."""

    async def _run():
        db, registry, message_bus = await _load_system()
        try:
            agents = registry.list_agents()
            agent_count = len(agents)
            bus_stats_data = await message_bus.get_stats()
            total_messages = sum(bus_stats_data.values()) if bus_stats_data else 0
            queued = bus_stats_data.get("queued", 0)

            table = Table(title="Agora System Status")
            table.add_column("Component", style="cyan")
            table.add_column("Status", style="green")

            table.add_row("Database", f"[green]Connected[/green] ({DATABASE_URL})")
            table.add_row("Agent Registry", f"{agent_count} agent(s) loaded")

            bus_status = f"{total_messages} message(s)"
            if queued > 0:
                bus_status += f" ([yellow]{queued} queued[/yellow])"
            table.add_row("Message Bus", bus_status)

            # MCP server summary from agent configs
            mcp_agents = [a for a in agents if a.mcp_servers]
            if mcp_agents:
                mcp_lines = []
                for a in mcp_agents:
                    names = [s.name for s in a.mcp_servers]
                    mcp_lines.append(f"{a.agent_id}: {', '.join(names)}")
                table.add_row(
                    "MCP Servers",
                    f"{len(mcp_agents)} agent(s) configured\n"
                    + "\n".join(mcp_lines),
                )
            else:
                table.add_row("MCP Servers", "[dim]None configured[/dim]")

            table.add_row("GUI", "[green]agora gui[/green]")
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# Compaction commands
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("agent_id")
@click.option("--instructions", "-i", default=None,
              help="Custom instructions for the compaction summary")
def compact(agent_id: str, instructions: str | None) -> None:
    """Compact an agent's conversation history.

    Summarizes the conversation into a structured summary, replacing the
    full history. Tries tool result clearing first (free), then LLM
    summarization if needed.

    Example: agora compact engineering-manager
             agora compact programmer -i "Focus on the database changes"
    """
    async def _run():
        from agora.core.compaction import (
            clear_tool_results,
            compact_conversation,
            estimate_message_tokens,
        )

        db, registry, bus = await _load_system()
        try:
            config = registry.get(agent_id)
            if not config:
                console.print(f"[red]Unknown agent: {agent_id}[/red]")
                console.print(
                    f"Available: {', '.join(a.agent_id for a in registry.list_agents())}"
                )
                return

            # Create a runtime and load history
            orch = Orchestrator(db=db, registry=registry, bus=bus)
            runtime = await orch.get_runtime(agent_id)
            await runtime.load_history()

            msg_count = len(runtime._history)
            pre_tokens = estimate_message_tokens(runtime._history)

            if msg_count < 4:
                console.print(
                    f"[yellow]Agent {agent_id} has only {msg_count} messages — "
                    f"too few to compact.[/yellow]"
                )
                return

            console.print(
                f"Agent [bold]{agent_id}[/bold]: "
                f"{msg_count} messages, ~{pre_tokens:,} tokens"
            )

            # Step 1: Try tool result clearing
            clearing = clear_tool_results(runtime._history)
            if clearing.tokens_saved > 0:
                console.print(
                    f"[green]✓ Tool result clearing:[/green] "
                    f"cleared {clearing.messages_cleared} results, "
                    f"saved ~{clearing.tokens_saved:,} tokens"
                )
                post_clear = estimate_message_tokens(runtime._history)
                console.print(f"  After clearing: ~{post_clear:,} tokens")
            else:
                console.print("[dim]No tool results to clear.[/dim]")

            # Step 2: Full compaction
            console.print("\n[bold]Running full compaction...[/bold]")
            result = await compact_conversation(
                runtime,
                custom_instructions=instructions,
                suppress_followup=False,
            )

            if result.success:
                reduction = (
                    (1 - result.post_compact_tokens / max(result.pre_compact_tokens, 1))
                    * 100
                )
                console.print(
                    f"\n[green bold]✓ Compaction complete![/green bold]\n"
                    f"  Messages: {msg_count} → 1\n"
                    f"  Tokens: ~{result.pre_compact_tokens:,} → "
                    f"~{result.post_compact_tokens:,} "
                    f"([green]{reduction:.0f}% reduction[/green])"
                )
            else:
                console.print(
                    f"\n[red bold]✗ Compaction failed:[/red bold] {result.error}"
                )
        finally:
            await orch.release_all()
            await db.close()

    run_async(_run())


@cli.command(name="context")
@click.argument("agent_id")
def context_usage(agent_id: str) -> None:
    """Show context window usage for an agent.

    Displays estimated token usage and auto-compact status.

    Example: agora context engineering-manager
    """
    async def _run():
        from agora.core.compaction import estimate_message_tokens

        db, registry, bus = await _load_system()
        try:
            config = registry.get(agent_id)
            if not config:
                console.print(f"[red]Unknown agent: {agent_id}[/red]")
                return

            orch = Orchestrator(db=db, registry=registry, bus=bus)
            runtime = await orch.get_runtime(agent_id)
            await runtime.load_history()

            usage = runtime.get_context_usage()

            table = Table(title=f"Context Usage: {agent_id}")
            table.add_column("Metric", style="bold")
            table.add_column("Value")

            table.add_row("Messages", str(usage["message_count"]))
            table.add_row("Est. Message Tokens", f"~{usage['message_tokens']:,}")
            table.add_row("Context Window", f"{usage['context_window']:,}")
            table.add_row("Usage", f"{usage['usage_pct']}%")
            table.add_row("Auto-Compact Limit", f"~{usage['auto_compact_limit']:,}")

            status = (
                "[red bold]OVER THRESHOLD[/red bold]"
                if usage["message_tokens"] >= usage["auto_compact_limit"]
                else "[green]OK[/green]"
            )
            table.add_row("Status", status)

            console.print(table)
        finally:
            await orch.release_all()
            await db.close()

    run_async(_run())


@cli.command()
def gui() -> None:
    """Launch the Agora graphical interface (Qt6)."""
    from agora.ui.app import main as gui_main
    gui_main()


# ---------------------------------------------------------------------------
# Schedule commands (Phase 2: event-driven daemon architecture)
# ---------------------------------------------------------------------------

_EVENT_SOURCE_TYPE_VALUES = [
    "email", "discord", "servicenow", "webhook", "schedule", "teams", "bus",
]


def _format_ts(ts) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S UTC") if ts else "-"


async def _resolve_schedule_prefix(manager, prefix: str):
    """Resolve a full ID or 8+ char prefix to a unique Schedule.

    Returns (schedule, error_message). On success, error_message is None.
    On failure, schedule is None and error_message is the string to display.
    """
    all_schedules = await manager.list_all()
    matches = [s for s in all_schedules if s.schedule_id.startswith(prefix)]
    if len(matches) == 0:
        return None, f"No schedule matches '{prefix}'."
    if len(matches) > 1:
        listing = "\n".join(
            f"  [dim]{s.schedule_id}[/dim]  {s.name}" for s in matches
        )
        return None, (
            f"Ambiguous prefix '{prefix}' matches {len(matches)} schedules:\n"
            f"{listing}"
        )
    return matches[0], None


@cli.group()
def schedule() -> None:
    """Manage scheduled event triggers (Phase 2)."""
    pass


@schedule.command("list")
@click.option("--enabled-only", is_flag=True, help="Only show enabled schedules")
def schedule_list(enabled_only: bool) -> None:
    """List configured schedules."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.schedules import ScheduleManager
            mgr = ScheduleManager(db)
            rows = await mgr.list_all(enabled_only=enabled_only)

            if not rows:
                console.print("[dim]No schedules configured.[/dim]")
                return

            table = Table(title=f"Schedules ({len(rows)})")
            table.add_column("ID", style="dim", no_wrap=True)
            table.add_column("Name", style="bold")
            table.add_column("Expression", style="cyan")
            table.add_column("Source", style="magenta")
            table.add_column("Enabled", no_wrap=True)
            table.add_column("Next Fire", style="green", no_wrap=True)
            table.add_column("Last Fired", style="dim", no_wrap=True)
            table.add_column("Owner", style="yellow")

            for s in rows:
                enabled_cell = (
                    "[green]yes[/green]" if s.enabled else "[red]no[/red]"
                )
                source_cell = f"{s.source_type}:{s.source_instance}" if s.source_instance else str(s.source_type)
                table.add_row(
                    s.schedule_id[:8],
                    s.name,
                    s.cron_expression,
                    source_cell,
                    enabled_cell,
                    _format_ts(s.next_fire_at),
                    _format_ts(s.last_fired_at),
                    s.owner_agent or "-",
                )
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


@schedule.command("add")
@click.option("--name", required=True, help="Human-friendly schedule name")
@click.option("--expression", required=True,
              help='Cron (e.g. "0 * * * *") or interval (e.g. "every 15 minutes")')
@click.option("--source-type", required=True,
              type=click.Choice(_EVENT_SOURCE_TYPE_VALUES),
              help="EventSourceType value the fired event carries")
@click.option("--source-instance", default="", help="Specific source instance identifier")
@click.option("--owner-agent", default="", help="Informational agent_id this schedule serves")
@click.option("--payload", default="{}", help="JSON payload template for the fired event")
@click.option("--disabled", is_flag=True, help="Create in a disabled state")
def schedule_add(
    name: str,
    expression: str,
    source_type: str,
    source_instance: str,
    owner_agent: str,
    payload: str,
    disabled: bool,
) -> None:
    """Create a new schedule."""

    import json as _json
    try:
        payload_dict = _json.loads(payload)
    except _json.JSONDecodeError as exc:
        console.print(f"[red]Invalid --payload JSON: {exc}[/red]")
        raise click.exceptions.Exit(code=1)

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.models import EventSourceType
            from agora.core.schedules import ScheduleManager
            mgr = ScheduleManager(db)
            try:
                s = await mgr.create(
                    name=name,
                    cron_expression=expression,
                    source_type=EventSourceType(source_type),
                    source_instance=source_instance,
                    payload=payload_dict,
                    owner_agent=owner_agent,
                    enabled=not disabled,
                )
            except ValueError as exc:
                console.print(f"[red]Invalid schedule expression: {exc}[/red]")
                raise click.exceptions.Exit(code=1)
            console.print(
                f"Created schedule {s.schedule_id} ('{s.name}'), "
                f"next fire at {_format_ts(s.next_fire_at)}."
            )
        finally:
            await db.close()

    run_async(_run())


@schedule.command("remove")
@click.argument("schedule_id")
def schedule_remove(schedule_id: str) -> None:
    """Remove a schedule by ID or 8+ char prefix."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.schedules import ScheduleManager
            mgr = ScheduleManager(db)
            target, err = await _resolve_schedule_prefix(mgr, schedule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            deleted = await mgr.delete(target.schedule_id)
            if not deleted:
                console.print(
                    f"[red]Failed to delete schedule {target.schedule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            console.print(f"Deleted schedule {target.schedule_id}.")
        finally:
            await db.close()

    run_async(_run())


@schedule.command("enable")
@click.argument("schedule_id")
def schedule_enable(schedule_id: str) -> None:
    """Enable a schedule (recomputes next_fire_at from current time)."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.schedules import ScheduleManager
            mgr = ScheduleManager(db)
            target, err = await _resolve_schedule_prefix(mgr, schedule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            ok = await mgr.enable(target.schedule_id)
            if not ok:
                console.print(
                    f"[red]Could not enable schedule {target.schedule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            refreshed = await mgr.get(target.schedule_id)
            console.print(
                f"Enabled schedule {target.schedule_id}; next fire at "
                f"{_format_ts(refreshed.next_fire_at)}."
            )
        finally:
            await db.close()

    run_async(_run())


@schedule.command("disable")
@click.argument("schedule_id")
def schedule_disable(schedule_id: str) -> None:
    """Disable a schedule (leaves next_fire_at unchanged)."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.schedules import ScheduleManager
            mgr = ScheduleManager(db)
            target, err = await _resolve_schedule_prefix(mgr, schedule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            ok = await mgr.disable(target.schedule_id)
            if not ok:
                console.print(
                    f"[red]Could not disable schedule {target.schedule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            console.print(f"Disabled schedule {target.schedule_id}.")
        finally:
            await db.close()

    run_async(_run())


# ---------------------------------------------------------------------------
# `agora dispatch-rule` group (daemon-host Unit 2)
# ---------------------------------------------------------------------------
#
# Symmetric with the `agora schedule` group above. Rules answer
# "which agent handles an event fired by <source_type, source_instance>?"
# — the runbook lands a schedule via ``agora schedule add`` and pairs
# it with a rule here so ``dispatcher.route_event`` resolves the
# handler at fire time.
#
# NULL vs empty source_instance is the load-bearing distinction:
# the matcher (dispatch_rules.route_event) treats a NULL
# source_instance as a type-wide rule that matches any instance of
# the type at LOWER PRECEDENCE than an exact ``type:instance`` rule.
# We map an omitted ``--source-instance`` flag to Python ``None``
# so DispatchRuleManager.create() persists NULL — do NOT coerce to
# empty string.


async def _resolve_dispatch_rule_prefix(manager, prefix: str):
    """Resolve a full ID or 8+ char prefix to a unique DispatchRule.

    Returns ``(rule, error_message)``. On success, error_message is None.
    On failure, rule is None and error_message is the string to display.
    Mirrors :func:`_resolve_schedule_prefix` exactly — same UX for
    ambiguous / unknown prefixes.
    """
    all_rules = await manager.list_all()
    matches = [r for r in all_rules if r.rule_id.startswith(prefix)]
    if len(matches) == 0:
        return None, f"No dispatch rule matches '{prefix}'."
    if len(matches) > 1:
        listing = "\n".join(
            f"  [dim]{r.rule_id}[/dim]  "
            f"{r.source_type}:{r.source_instance or '*'} → {r.agent_id}"
            for r in matches
        )
        return None, (
            f"Ambiguous prefix '{prefix}' matches {len(matches)} rules:\n"
            f"{listing}"
        )
    return matches[0], None


@cli.group("dispatch-rule")
def dispatch_rule() -> None:
    """Manage event → agent routing rules (Phase 3).

    A rule pairs an event source (``--source-type`` +
    ``--source-instance``) with the ``--agent`` that should handle
    events from it. When a scheduled event fires without an
    ``intended_agent`` hint on its envelope, the dispatcher's
    ``route_event`` walks the rule table looking for a match; a
    missing rule surfaces as ``no_route`` in ``event_log`` —
    silent-void territory this group closes.

    Rule precedence: exact ``type:instance`` matches beat
    type-wide (``instance IS NULL``) matches. To WIDEN a rule from
    exact to type-wide, ``remove`` and ``add`` — the ``update``
    verb cannot clear ``source_instance`` to NULL because the
    manager's signature reserves ``None`` for "unchanged".
    """
    pass


@dispatch_rule.command("list")
@click.option("--active-only", is_flag=True, help="Only show active rules")
def dispatch_rule_list(active_only: bool) -> None:
    """List configured dispatch rules."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.dispatch_rules import DispatchRuleManager
            mgr = DispatchRuleManager(db)
            rows = await mgr.list_all(active_only=active_only)

            if not rows:
                console.print("[dim]No dispatch rules configured.[/dim]")
                return

            table = Table(title=f"Dispatch rules ({len(rows)})")
            table.add_column("ID", style="dim", no_wrap=True)
            table.add_column("Source", style="magenta")
            table.add_column("Agent", style="bold")
            table.add_column("Priority", justify="right")
            table.add_column("Active", no_wrap=True)
            table.add_column("Notes", style="dim")

            for r in rows:
                active_cell = (
                    "[green]yes[/green]" if r.active else "[red]no[/red]"
                )
                # NULL source_instance renders as ``type:*`` (the
                # matcher's "any instance of this type" wildcard);
                # empty-string would render identically but means
                # something different at the SQL level, so DON'T
                # collapse the two here.
                source_cell = (
                    f"{r.source_type}:{r.source_instance}"
                    if r.source_instance
                    else f"{r.source_type}:*"
                )
                table.add_row(
                    r.rule_id[:8],
                    source_cell,
                    r.agent_id,
                    str(r.priority),
                    active_cell,
                    r.notes or "-",
                )
            console.print(table)
        finally:
            await db.close()

    run_async(_run())


@dispatch_rule.command("add")
@click.option("--source-type", required=True,
              type=click.Choice(_EVENT_SOURCE_TYPE_VALUES),
              help="EventSourceType value this rule matches")
@click.option("--source-instance", default=None,
              help="Specific source instance identifier. Omit for a "
                   "type-wide rule (matches any instance at lower "
                   "precedence than exact rules).")
@click.option("--agent", required=True,
              help="Agent id to route matching events to. WARNING is "
                   "printed (not fatal) if the id is not in the "
                   "registry — the dispatcher does not registry-"
                   "validate rule targets, so a typo silently "
                   "no-routes at fire time.")
@click.option("--priority", default=100, show_default=True,
              type=int, help="Lower number = higher precedence")
@click.option("--notes", default="",
              help="Free-form operator-facing description")
@click.option("--inactive", is_flag=True,
              help="Create with active=False (still visible in "
                   "``list``; skip during matching)")
def dispatch_rule_add(
    source_type: str,
    source_instance: str | None,
    agent: str,
    priority: int,
    notes: str,
    inactive: bool,
) -> None:
    """Create a new dispatch rule."""

    async def _run():
        db, registry, _bus = await _load_system()
        try:
            from agora.core.dispatch_rules import DispatchRuleManager
            from agora.core.models import EventSourceType

            # Registry warn — non-fatal because a rule can legitimately
            # reference an agent that will be loaded later, and the
            # dispatcher's route_event() never registry-validates
            # rule targets anyway. But loudly print so a typo
            # ("dev-op" vs "dev-ops") doesn't silently no-route
            # every future fire.
            if registry.get(agent) is None:
                console.print(
                    f"[yellow]Warning: agent {agent!r} is not in the "
                    "registry. The rule will be created, but events "
                    "matching it will no-route at dispatch time until "
                    "the agent exists.[/yellow]"
                )

            mgr = DispatchRuleManager(db)
            rule = await mgr.create(
                source_type=EventSourceType(source_type),
                agent_id=agent,
                source_instance=source_instance,   # None → NULL, load-bearing
                priority=priority,
                active=not inactive,
                notes=notes,
            )
            source_display = (
                f"{rule.source_type}:{rule.source_instance}"
                if rule.source_instance else f"{rule.source_type}:*"
            )
            console.print(
                f"Created dispatch rule {rule.rule_id} "
                f"({source_display} → {rule.agent_id}, "
                f"priority={rule.priority}, "
                f"active={rule.active})."
            )
        finally:
            await db.close()

    run_async(_run())


@dispatch_rule.command("remove")
@click.argument("rule_id")
def dispatch_rule_remove(rule_id: str) -> None:
    """Remove a dispatch rule by ID or 8+ char prefix."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.dispatch_rules import DispatchRuleManager
            mgr = DispatchRuleManager(db)
            target, err = await _resolve_dispatch_rule_prefix(mgr, rule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            deleted = await mgr.delete(target.rule_id)
            if not deleted:
                console.print(
                    f"[red]Failed to delete dispatch rule "
                    f"{target.rule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            console.print(f"Deleted dispatch rule {target.rule_id}.")
        finally:
            await db.close()

    run_async(_run())


@dispatch_rule.command("enable")
@click.argument("rule_id")
def dispatch_rule_enable(rule_id: str) -> None:
    """Enable a dispatch rule (sets active=True)."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.dispatch_rules import DispatchRuleManager
            mgr = DispatchRuleManager(db)
            target, err = await _resolve_dispatch_rule_prefix(mgr, rule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            updated = await mgr.update(target.rule_id, active=True)
            if updated is None:
                console.print(
                    f"[red]Could not enable dispatch rule "
                    f"{target.rule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            console.print(f"Enabled dispatch rule {target.rule_id}.")
        finally:
            await db.close()

    run_async(_run())


@dispatch_rule.command("disable")
@click.argument("rule_id")
def dispatch_rule_disable(rule_id: str) -> None:
    """Disable a dispatch rule (sets active=False; row is kept)."""

    async def _run():
        db, _registry, _bus = await _load_system()
        try:
            from agora.core.dispatch_rules import DispatchRuleManager
            mgr = DispatchRuleManager(db)
            target, err = await _resolve_dispatch_rule_prefix(mgr, rule_id)
            if target is None:
                console.print(f"[red]{err}[/red]")
                raise click.exceptions.Exit(code=1)
            updated = await mgr.update(target.rule_id, active=False)
            if updated is None:
                console.print(
                    f"[red]Could not disable dispatch rule "
                    f"{target.rule_id}.[/red]"
                )
                raise click.exceptions.Exit(code=1)
            console.print(f"Disabled dispatch rule {target.rule_id}.")
        finally:
            await db.close()

    run_async(_run())


# --- Side-effect-only imports: subcommands defined in sibling modules
# attach themselves to the `cli` group via @cli.command() decorators at
# import time. Keep these at the bottom so `cli` is fully defined first.
from agora.cli import voice_shim as _voice_shim  # noqa: E402, F401
from agora.cli import voice_audio as _voice_audio  # noqa: E402, F401


if __name__ == "__main__":
    cli()
