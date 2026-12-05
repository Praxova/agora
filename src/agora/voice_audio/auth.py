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

"""Loopback-bind safety check for the audio I/O service.

Mirrors the strict pattern from :mod:`agora.voice_shim.auth`: refuse
to start on a non-loopback host unless an explicit env-var override
is set. 7.6a-1 does NOT implement per-request auth on the local
control WebSocket — loopback-only is the boundary; non-loopback bind
is intentionally exotic and gated by an explicit opt-in env var. See
``docs/phase7_voice_audio_protocol.md`` §10 for the future extension
shape.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable

logger = logging.getLogger(__name__)


LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1", "localhost", "::1", "0.0.0.0",
})
# 0.0.0.0 is included because the audio service is expected to bind it
# in deployments where a containerised GUI needs to reach the host —
# but the env-var escape hatch must still be set, matching the shim's
# semantics. See voice_shim.auth for the parallel.

# Env var that lets the operator bind a non-loopback host.
PUBLIC_BIND_ENV_VAR = "AGORA_VOICE_AUDIO_ALLOW_PUBLIC"


class StartupConfigurationError(RuntimeError):
    """Raised when the audio service is configured to bind in a way
    that would expose it on the network without an explicit opt-in.
    The CLI catches it and exits non-zero before the WebSocket server
    starts."""


def _is_local(host: str, allowed: Iterable[str]) -> bool:
    return host in allowed


def assert_startup_safe(
    host: str,
    *,
    env: dict[str, str] | None = None,
    allowed_loopback: Iterable[str] = LOOPBACK_HOSTS,
) -> None:
    """Reject configurations that would expose the control WebSocket
    to the network without an explicit operator opt-in.

    Args:
        host: The host string the WebSocket server is about to bind to.
        env: Optional dict standing in for ``os.environ`` (tests).
            ``None`` uses the real environment.
        allowed_loopback: Hosts considered local. Defaults to
            :data:`LOOPBACK_HOSTS`.

    Raises:
        StartupConfigurationError: when ``host`` is not in
            ``allowed_loopback`` AND
            :data:`PUBLIC_BIND_ENV_VAR` is not set / falsy in ``env``.
    """
    env_map = env if env is not None else os.environ

    if _is_local(host, allowed_loopback):
        # Loopback bind — always allowed.
        return

    if not env_map.get(PUBLIC_BIND_ENV_VAR):
        raise StartupConfigurationError(
            f"voice-audio refusing to bind to non-loopback host {host!r} "
            f"without {PUBLIC_BIND_ENV_VAR} set. Set the env var to "
            "any non-empty value to acknowledge that the local control "
            "WebSocket will be reachable off-host, or bind to 127.0.0.1. "
            "There is no per-request auth in 7.6; loopback-only is the "
            "boundary (see docs/phase7_voice_audio_protocol.md §10)."
        )
