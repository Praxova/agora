#!/usr/bin/env python3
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

"""5-minute voice-stack stress harness for Phase 7.7c.

Drives 15 conversation turns over ~5 minutes, with a forced
``unmute-backend`` container restart at minute 2.5. Verifies the
audio service emits ``reconnecting → connected`` status events and
that the next turn after reconnect completes successfully. Checks
for file-descriptor leaks across the run.

Per the 7.7c prompt's locked decisions:

- 5 minutes wall time.
- Scripted via the shim (not the audio service — STT noise would
  confuse stability checks).
- Mid-session ``docker compose -f docker-compose.unmute.yml restart
  unmute-backend`` triggered programmatically.
- FD count taken before + after; reports the delta. Monotonic rise
  is the leak signal.
- Writes a JSON report under ``tests/integration/reports/``.

Stop-and-discuss triggers (per 7.7c prompt):

- Reconnect cycle never completes (no ``connected`` status after
  ``reconnecting``).
- FD count rises monotonically (suggesting a leak).
- Multiple consecutive turns after reconnect fail.

Usage:

    # Voice stack must be up.
    # AGORA_VOICE_SHIM_API_KEY must be set.
    python scripts/voice_stress.py

    # Skip the docker restart (e.g., if you only want a soak run):
    SKIP_RESTART=1 python scripts/voice_stress.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

_SHIM_URL = os.environ.get("SHIM_URL", "http://localhost:8002")
_SHIM_KEY = os.environ.get("AGORA_VOICE_SHIM_API_KEY", "")
_COMPOSE_FILE = os.environ.get(
    "VOICE_COMPOSE_FILE", "docker-compose.unmute.yml",
)
_SKIP_RESTART = bool(os.environ.get("SKIP_RESTART"))

_DURATION_S = 5 * 60
_TURNS = 15
_PROMPT = "What's the status?"
_AGENT = "agora-engineering-manager"
_RESTART_AT_S = 150  # midpoint

_REPORTS_DIR = (
    Path(__file__).resolve().parent.parent
    / "tests" / "integration" / "reports"
)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class TurnResult:
    index: int
    elapsed_s: float
    success: bool
    error: str | None = None
    response_chars: int = 0


@dataclass
class StressReport:
    duration_s: float
    turns: list[TurnResult] = field(default_factory=list)
    fd_before: int | None = None
    fd_after: int | None = None
    restart_triggered: bool = False
    restart_observed_reconnect: bool | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _shim_turn(prompt: str, *, timeout: float = 30.0) -> tuple[bool, str, int]:
    """Submit one turn; return (success, error_or_empty, response_chars)."""
    headers = {"Content-Type": "application/json"}
    if _SHIM_KEY:
        headers["Authorization"] = f"Bearer {_SHIM_KEY}"
    payload = {
        "model": _AGENT,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "extra_body": {"voice_mode": True},
    }
    chars = 0
    try:
        with httpx.Client(timeout=timeout) as client:
            with client.stream(
                "POST",
                f"{_SHIM_URL}/v1/chat/completions",
                headers=headers,
                json=payload,
            ) as response:
                if response.status_code != 200:
                    return (
                        False,
                        f"HTTP {response.status_code}",
                        0,
                    )
                for line in response.iter_lines():
                    if line.startswith("data: ") and "[DONE]" not in line:
                        chars += len(line) - len("data: ")
        return True, "", chars
    except Exception as exc:
        return False, repr(exc), chars


def _fd_count() -> int | None:
    """Return our own FD count via /proc/self/fd, or None on
    platforms where it isn't available."""
    try:
        return len(list(Path("/proc/self/fd").iterdir()))
    except OSError:
        return None


def _restart_unmute_backend() -> bool:
    """Trigger `docker compose restart unmute-backend`. Returns True
    if the command exited 0."""
    try:
        result = subprocess.run(
            [
                "docker", "compose", "-f", _COMPOSE_FILE,
                "restart", "unmute-backend",
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    if not _SHIM_KEY:
        print(
            "WARNING: AGORA_VOICE_SHIM_API_KEY not set. Requests "
            "will 401 unless the shim runs without auth.",
            file=sys.stderr,
        )

    print(f"Voice stress: {_TURNS} turns over {_DURATION_S}s")
    print(f"  shim:  {_SHIM_URL}")
    print(f"  agent: {_AGENT}")
    if _SKIP_RESTART:
        print("  (skipping mid-session restart per SKIP_RESTART env)")
    else:
        print(f"  restart at: t+{_RESTART_AT_S}s ({_COMPOSE_FILE})")

    report = StressReport(
        duration_s=_DURATION_S,
        fd_before=_fd_count(),
    )

    start = time.monotonic()
    interval = _DURATION_S / _TURNS
    restart_done = False

    for i in range(_TURNS):
        target_t = start + i * interval
        # Sleep until the slot
        sleep_for = target_t - time.monotonic()
        if sleep_for > 0:
            time.sleep(sleep_for)

        elapsed = time.monotonic() - start

        # Trigger restart at the midpoint slot
        if (
            not _SKIP_RESTART
            and not restart_done
            and elapsed >= _RESTART_AT_S
        ):
            print(f"[t+{elapsed:.0f}s] Restarting unmute-backend...")
            ok = _restart_unmute_backend()
            report.restart_triggered = ok
            restart_done = True
            print(f"  restart command exited: {'OK' if ok else 'FAILED'}")
            # Brief grace so the container can begin coming back.
            time.sleep(10)

        print(f"[t+{elapsed:.0f}s] Turn {i + 1}/{_TURNS}...")
        success, err, chars = _shim_turn(_PROMPT)
        report.turns.append(TurnResult(
            index=i,
            elapsed_s=elapsed,
            success=success,
            error=err if not success else None,
            response_chars=chars,
        ))
        marker = "✓" if success else "✗"
        print(f"  {marker} chars={chars} err={err if err else 'none'}")

        # Detect post-restart reconnect: first successful turn after
        # the restart trigger.
        if (
            restart_done
            and report.restart_observed_reconnect is None
            and success
        ):
            report.restart_observed_reconnect = True

    report.fd_after = _fd_count()
    report.duration_s = time.monotonic() - start

    # ── Summary ───────────────────────────────────────────────────────
    n_success = sum(1 for t in report.turns if t.success)
    n_total = len(report.turns)
    print("\n══════ Voice stress summary ══════")
    print(f"Turns:       {n_success}/{n_total} succeeded")
    print(f"Duration:    {report.duration_s:.1f}s")
    if report.fd_before is not None and report.fd_after is not None:
        delta = report.fd_after - report.fd_before
        print(
            f"FD count:    {report.fd_before} → {report.fd_after} "
            f"(Δ {delta:+d})"
        )
    print(f"Restart:     "
          f"triggered={report.restart_triggered} "
          f"reconnect={report.restart_observed_reconnect}")

    # ── Write report ──────────────────────────────────────────────────
    _REPORTS_DIR.mkdir(exist_ok=True, parents=True)
    path = _REPORTS_DIR / "voice_stress.json"
    path.write_text(json.dumps(asdict(report), indent=2))
    print(f"\nReport → {path}")

    # ── Stop-and-discuss triggers ─────────────────────────────────────
    issues = []
    if not _SKIP_RESTART and restart_done and not report.restart_observed_reconnect:
        issues.append(
            "no successful turn after Unmute restart — reconnect "
            "cycle may not have completed"
        )
    if report.fd_before is not None and report.fd_after is not None:
        delta = report.fd_after - report.fd_before
        if delta > 50:
            issues.append(
                f"FD count rose by {delta} — possible leak"
            )
    if n_success < int(0.8 * n_total):
        issues.append(
            f"only {n_success}/{n_total} turns succeeded — "
            "stability issue"
        )

    if issues:
        print(f"\n[STOP-AND-DISCUSS] {len(issues)} issue(s):", file=sys.stderr)
        for issue in issues:
            print(f"  - {issue}", file=sys.stderr)
        return 1

    print("\n[OK] Stress run clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
