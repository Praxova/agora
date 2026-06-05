"""CLI subcommand `agora voice-audio` — starts the audio I/O service.

The service is a separate process from the GUI (Phase 7.6 protocol
spec §2). The GUI connects to it as a WebSocket client when voice
mode activates. See ``docs/phase7_voice_audio_protocol.md`` for the
wire contract and ``docs/phase7_voice_redesign.md`` §11 7.6a entry
for the implementation plan.

The auth module's loopback-safety check runs BEFORE the WebSocket
server starts — a non-loopback bind without the explicit opt-in env
var is rejected before any traffic is served. Mirrors the
``voice-shim`` precedent (Phase 7.4a Q5).
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

import click

from agora.cli.main import cli
from agora.voice_audio.auth import (
    StartupConfigurationError,
    assert_startup_safe,
)
from agora.voice_audio.server import running_service

logger = logging.getLogger(__name__)


def _parse_device(value: str | None) -> int | str | None:
    """sounddevice accepts ints (device index) or substrings (device
    name). Convert "12" → 12, leave other strings alone, treat empty
    / missing as None (default device)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return value


@cli.command("voice-audio")
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Host to bind the local control WebSocket. Non-loopback hosts "
    "require AGORA_VOICE_AUDIO_ALLOW_PUBLIC to be set in the environment.",
)
@click.option(
    "--port",
    default=8003,
    show_default=True,
    type=int,
    help="Port for the local control WebSocket.",
)
@click.option(
    "--unmute-url",
    default="ws://localhost:8000/v1/realtime",
    show_default=True,
    help="WebSocket URL of the Unmute backend (path `/v1/realtime` per "
    "the upstream pinned commit; `realtime` subprotocol added at "
    "handshake).",
)
@click.option(
    "--input-device",
    default=None,
    help="Input device index (int) or substring of device name. "
    "Defaults to the system default input.",
)
@click.option(
    "--output-device",
    default=None,
    help="Output device index (int) or substring of device name. "
    "Defaults to the system default output.",
)
def voice_audio(
    host: str,
    port: int,
    unmute_url: str,
    input_device: str | None,
    output_device: str | None,
) -> None:
    """Run the audio I/O service.

    Owns the microphone, the speakers, and the WebSocket to Unmute.
    Exposes a single control WebSocket at ``/control`` on the given
    host/port. The GUI connects as a client when open-mic voice mode
    activates.
    """
    try:
        assert_startup_safe(host)
    except StartupConfigurationError as exc:
        click.echo(f"voice-audio refusing to start: {exc}", err=True)
        sys.exit(1)

    click.echo(
        f"Starting Agora voice-audio on ws://{host}:{port}/control "
        f"(unmute={unmute_url})..."
    )

    asyncio.run(_run(
        host=host,
        port=port,
        unmute_url=unmute_url,
        input_device=_parse_device(input_device),
        output_device=_parse_device(output_device),
    ))


async def _run(
    *,
    host: str,
    port: int,
    unmute_url: str,
    input_device: int | str | None,
    output_device: int | str | None,
) -> None:
    """Async entry point — set up signal handlers and run the service
    until SIGINT / SIGTERM."""
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows / some test runners — ignore; SIGINT via Ctrl-C
            # still raises KeyboardInterrupt inside asyncio.run.
            pass

    async with running_service(
        host=host,
        port=port,
        unmute_url=unmute_url,
        input_device=input_device,
        output_device=output_device,
    ):
        await stop_event.wait()
    click.echo("voice-audio: clean shutdown complete")
