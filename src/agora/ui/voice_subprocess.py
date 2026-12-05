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

"""Lifecycle manager for the local audio service subprocess.

Owns the at-most-one ``agora voice-audio`` process the GUI may launch.
Honours the operator-managed-vs-GUI-launched distinction: if something
is already listening on the configured port when the first OPEN_MIC
session starts, the lifecycle manager assumes that's the operator's
service and never tries to start (or stop) it.

This is GUI-side state. The audio service itself is unaware of how it
was started; the operator-managed-vs-GUI-launched distinction lives
only here, tracked with a single bool set at launch time.

Threading model: ``ensure_running`` and ``shutdown`` are async (they
do non-blocking TCP probes + run the subprocess termination on a
thread executor so the Qt loop is never blocked). The state mutation
is single-loop, so no explicit locking is required.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass

logger = logging.getLogger(__name__)


# Defaults — both env-overridable. The shape mirrors the 7.6a-1 CLI's
# own defaults, so the operator-managed path and the GUI-launched path
# resolve identical service URLs.
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8003

# Graceful-termination budget. Long enough to let the audio service
# close its WebSocket cleanly + tear down sounddevice; short enough
# that a stuck process doesn't delay GUI quit.
_TERMINATE_GRACE_S = 5.0


@dataclass
class _ServiceState:
    """Snapshot of what the lifecycle manager believes is true."""

    gui_launched: bool = False
    operator_managed: bool = False
    pid: int | None = None


class VoiceServiceLifecycle:
    """Manages the lifecycle of the local audio service subprocess.

    One instance per :class:`MainWindow`. Each chat widget holds a
    reference so OPEN_MIC activation can call
    :meth:`ensure_running` — idempotent across widgets, so concurrent
    activations don't race-spawn multiple processes.

    Usage::

        lifecycle = VoiceServiceLifecycle()
        await lifecycle.ensure_running()    # idempotent
        ...                                  # any number of clients
        await lifecycle.shutdown()           # on GUI exit
    """

    def __init__(
        self,
        host: str = _DEFAULT_HOST,
        port: int = _DEFAULT_PORT,
    ) -> None:
        self._host = host
        self._port = port
        self._state = _ServiceState()
        # Reentrancy guard: a second ensure_running while the first is
        # in flight should not double-spawn.
        self._ensure_lock = asyncio.Lock()
        # Cached probe result — only meaningful while the GUI runs and
        # the operator hasn't manually restarted the service. We don't
        # try to re-probe between calls; the initial decision (launched
        # vs operator-managed) is sticky for the lifetime of the GUI.
        self._initial_check_done = False

    # ------------------------------------------------------------------
    # Public properties — read by the chat widget for status display.
    # ------------------------------------------------------------------

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def gui_launched(self) -> bool:
        return self._state.gui_launched

    @property
    def operator_managed(self) -> bool:
        return self._state.operator_managed

    @property
    def pid(self) -> int | None:
        return self._state.pid

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def ensure_running(self) -> None:
        """Make sure SOMETHING is listening on ``host:port``.

        On first call: probe the port. If open → mark
        ``operator_managed``; do not launch. If closed → spawn
        ``agora voice-audio`` and mark ``gui_launched``.

        Subsequent calls are no-ops — the manager remembers its
        initial decision. This keeps the GUI from racing to launch a
        second process when two chat widgets enter OPEN_MIC at once.
        """
        async with self._ensure_lock:
            if self._initial_check_done:
                return

            if await self._port_listening():
                self._state.operator_managed = True
                self._initial_check_done = True
                logger.info(
                    "voice-audio: operator-managed (already listening on "
                    "%s:%d), not launching",
                    self._host, self._port,
                )
                return

            await self._launch_subprocess()
            self._initial_check_done = True

    async def shutdown(self) -> None:
        """Tear down the subprocess we launched (if any).

        No-op when the audio service was operator-managed — leaves the
        operator's process running for use after this GUI session.
        """
        if not self._state.gui_launched:
            if self._state.operator_managed:
                logger.info(
                    "voice-audio: operator-managed instance left running"
                )
            return

        pid = self._state.pid
        if pid is None:
            return

        logger.info("voice-audio: terminating GUI-launched PID %d", pid)
        await self._terminate_subprocess(pid)
        self._state.pid = None
        self._state.gui_launched = False
        logger.info("voice-audio: terminated PID %d on GUI exit", pid)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _port_listening(self) -> bool:
        """Return True if a TCP connect to ``host:port`` succeeds."""
        loop = asyncio.get_running_loop()

        def _probe() -> bool:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                try:
                    sock.connect((self._host, self._port))
                    return True
                except (OSError, TimeoutError):
                    return False

        return await loop.run_in_executor(None, _probe)

    async def _launch_subprocess(self) -> None:
        """Spawn ``agora voice-audio`` as a non-blocking subprocess."""
        cmd = self._build_command()
        try:
            proc = subprocess.Popen(  # noqa: S603 — fixed argv from sys/cli
                cmd,
                stdin=subprocess.DEVNULL,
                # Inherit stdout/stderr so logs go to the GUI's terminal.
                stdout=None,
                stderr=None,
                start_new_session=True,  # decouple from GUI's process group
            )
        except OSError as exc:
            logger.error(
                "voice-audio: failed to launch subprocess: %s", exc,
            )
            return

        self._state.pid = proc.pid
        self._state.gui_launched = True
        logger.info(
            "voice-audio: launched as PID %d (log → %s)",
            proc.pid, self._log_file_path(),
        )

    def _build_command(self) -> list[str]:
        """The argv for spawning the audio service.

        Prefers the ``agora`` entry-point script when it's on PATH —
        this is the case in a normal ``pip install -e .`` venv setup.

        Falls back to ``python -c "from agora.cli.main import cli;
        cli()" …`` when the script isn't found. We can NOT use
        ``python -m agora.cli.main`` because that loads the module as
        ``__main__``, while sub-command registration imports
        ``agora.cli.main`` as a regular module — the two end up with
        SEPARATE ``cli`` Click groups and the sub-command isn't found.
        See commit message for the full trace.

        Adds ``--log-file <path>`` so the audio service writes a
        ``tail``-able log file at :func:`_log_file_path` — without it,
        voice-service log records vanish into the GUI's stderr along
        with whatever else (Discord MCP notification spam, Qt
        warnings, etc.) is printing there.
        """
        log_file = self._log_file_path()
        common_tail = [
            "voice-audio",
            "--host", self._host,
            "--port", str(self._port),
            "--log-file", log_file,
        ]

        import shutil
        agora_script = shutil.which("agora")
        if agora_script:
            return [agora_script, *common_tail]
        # Fallback: import-and-call form using the current interpreter.
        # This loads agora.cli.main as a regular module, so the
        # side-effect import at the bottom of main.py registers
        # voice-audio on the same `cli` group that's then invoked.
        return [
            sys.executable,
            "-c",
            "from agora.cli.main import cli; cli()",
            *common_tail,
        ]

    @staticmethod
    def _log_file_path() -> str:
        """Where the GUI-launched audio service writes its log.

        XDG-compliant: ``$XDG_CACHE_HOME/agora/voice-audio.log`` when
        the env var is set, else ``~/.cache/agora/voice-audio.log``.
        The CLI truncates the file on every start, so each GUI
        session's log stands alone — no rotation needed.

        Parent directory is created here (not in the CLI) so a
        ``FileHandler`` open failure in the child is purely a
        permission / disk issue, not a "missing directory" race.
        """
        from pathlib import Path
        cache_root = os.environ.get("XDG_CACHE_HOME") or str(
            Path.home() / ".cache"
        )
        log_dir = Path(cache_root) / "agora"
        log_dir.mkdir(parents=True, exist_ok=True)
        return str(log_dir / "voice-audio.log")

    async def _terminate_subprocess(self, pid: int) -> None:
        """SIGTERM the subprocess; wait up to grace; SIGKILL if needed.

        Runs the wait on a thread executor so we never block the Qt
        event loop. SIGTERM (not killpg) — we used
        ``start_new_session=True`` at spawn, so the audio service is
        its own session leader and SIGTERM reaches its Python
        interpreter cleanly. The audio service installs SIGTERM
        handlers (7.6a-1's CLI), so it tears down gracefully.
        """
        loop = asyncio.get_running_loop()

        def _term_and_wait() -> None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                # Already gone — nothing to do.
                return
            except OSError as exc:
                logger.warning(
                    "voice-audio: SIGTERM failed on PID %d: %s", pid, exc,
                )
                return

            # Poll for exit. os.waitpid would race other PIDs; this
            # poll-via-signal-0 pattern is portable.
            deadline = _monotonic_deadline(_TERMINATE_GRACE_S)
            while not _deadline_passed(deadline):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
                _sleep_busy(0.1)

            logger.warning(
                "voice-audio: PID %d did not exit within %.0fs; "
                "sending SIGKILL", pid, _TERMINATE_GRACE_S,
            )
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            except OSError as exc:
                logger.warning(
                    "voice-audio: SIGKILL failed on PID %d: %s", pid, exc,
                )

        await loop.run_in_executor(None, _term_and_wait)


# ---------------------------------------------------------------------------
# Internal helpers — kept module-level so tests can monkeypatch them.
# ---------------------------------------------------------------------------


def _monotonic_deadline(seconds: float) -> float:
    """Compute a wall-clock deadline ``seconds`` from now."""
    import time
    return time.monotonic() + seconds


def _deadline_passed(deadline: float) -> bool:
    import time
    return time.monotonic() >= deadline


def _sleep_busy(seconds: float) -> None:
    import time
    time.sleep(seconds)
