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
@click.option(
    "--inject-pcm",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Phase 7.7c — test-injection mode. When set, bypass the real "
    "microphone and replay the given WAV file (resampled to 24 kHz "
    "mono int16) into the audio pipeline. Intended for offline E2E "
    "smoke; production paths use the real mic.",
)
@click.option(
    "--log-file",
    default=None,
    type=click.Path(dir_okay=False),
    help="Path to a file the audio service writes its log into. The "
    "file is TRUNCATED on every start, so each session stands alone "
    "and `tail -f` shows only the current run. When unset, logs only "
    "go to stderr (inherited from the launcher). The GUI's subprocess "
    "launcher passes ~/.cache/agora/voice-audio.log by default — see "
    "`agora.ui.voice_subprocess._log_file_path` — so the operator can "
    "isolate the voice service's output from anything else printing "
    "to the GUI's terminal (e.g. the Discord MCP server's notification "
    "validation spam). Stays unset on the operator-managed path.",
)
def voice_audio(
    host: str,
    port: int,
    unmute_url: str,
    input_device: str | None,
    output_device: str | None,
    inject_pcm: str | None,
    log_file: str | None,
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

    # V1+ debug ergonomics — when launched by the GUI's subprocess
    # manager, write a copy of every log record to a dedicated file so
    # the operator can `tail -f` it without the GUI's other stderr
    # (MCP notification validation warnings from the Discord server,
    # etc.) drowning it out. Truncated on every start: each session's
    # log stands alone. Stderr keeps working — the FileHandler is
    # additive on top of `cli.main`'s basicConfig StreamHandler.
    if log_file is not None:
        from pathlib import Path
        log_path = Path(log_file)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(
                log_path, mode="w", encoding="utf-8",
            )
            file_handler.setFormatter(logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
            ))
            root = logging.getLogger()
            root.addHandler(file_handler)
            # cli.main's basicConfig sets INFO; honour it as a floor so
            # a future `--debug` on the parent group lowers the bar.
            if root.level == logging.NOTSET or root.level > logging.INFO:
                root.setLevel(logging.INFO)
            click.echo(f"voice-audio: log → {log_path} (truncated on start)")
        except OSError as exc:
            click.echo(
                f"voice-audio: could not open log file {log_path}: {exc} "
                "(falling back to stderr only)",
                err=True,
            )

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
        inject_pcm=inject_pcm,
    ))


async def _run(
    *,
    host: str,
    port: int,
    unmute_url: str,
    input_device: int | str | None,
    output_device: int | str | None,
    inject_pcm: str | None = None,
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
    ) as server:
        if inject_pcm is not None:
            # Test-injection mode: pre-load + resample the WAV, then
            # arm a one-shot replay that fires on first `start` command.
            from agora.voice_audio.audio_io import load_pcm_for_injection
            from agora.voice_audio.session import attach_pcm_replayer
            pcm = load_pcm_for_injection(inject_pcm)
            click.echo(
                f"voice-audio: inject-pcm armed ({len(pcm)} bytes "
                "of 24kHz mono int16); will replay on first `start`."
            )
            attach_pcm_replayer(server, pcm)
        await stop_event.wait()
    click.echo("voice-audio: clean shutdown complete")
