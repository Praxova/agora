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

"""CLI subcommand `agora voice-shim` — starts the FastAPI voice shim.

The shim is a separate process from the GUI (Phase 7.4a locked
decision Q3). State is shared with other Agora processes (GUI, other
shim instances, daemon) at the Postgres + bus layer only. See
``docs/phase7_voice_redesign.md`` §7 for the canonical service spec.

The auth module's startup validator runs BEFORE uvicorn boots — a
non-loopback bind without ``AGORA_VOICE_SHIM_API_KEY`` is rejected
with exit code 1 before any traffic is served (design Q5, no
override).
"""

from __future__ import annotations

import logging
import sys

import click
import uvicorn

from agora.cli.main import cli
from agora.voice_shim.auth import (
    StartupConfigurationError,
    assert_startup_safe,
)

logger = logging.getLogger(__name__)


@cli.command("voice-shim")
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Host to bind to. Non-loopback hosts require "
    "AGORA_VOICE_SHIM_API_KEY in the environment.",
)
@click.option(
    "--port",
    default=8002,
    show_default=True,
    type=int,
    help="Port to listen on (8002 by convention; 8001 reserved for "
    "future use).",
)
@click.option(
    "--workers",
    default=1,
    show_default=True,
    type=int,
    help="uvicorn worker count. Keep at 1 unless you have a clear "
    "reason — each worker spins up its own Orchestrator.",
)
def voice_shim(host: str, port: int, workers: int) -> None:
    """Run the OpenAI-compatible voice-shim HTTP/SSE service.

    Brings up a FastAPI app on the given host/port that exposes
    ``POST /v1/chat/completions``. Any OpenAI-compatible client can
    drive Agora agents through it. The shim instantiates its own
    Orchestrator on startup; state is shared with the rest of Agora
    via the Postgres + bus layer.
    """
    try:
        assert_startup_safe(host)
    except StartupConfigurationError as exc:
        click.echo(f"voice-shim refusing to start: {exc}", err=True)
        sys.exit(1)

    click.echo(
        f"Starting Agora voice-shim on {host}:{port} (workers={workers})..."
    )
    uvicorn.run(
        "agora.voice_shim.server:app",
        host=host,
        port=port,
        workers=workers,
        log_level="info",
    )
