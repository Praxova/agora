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

"""Auth + non-loopback startup enforcement for the Phase 7.4 voice shim.

Two enforcement points, both strict (no ``--insecure`` flag, no dev
override — design decision Q5):

1. **Startup validation** (:func:`assert_startup_safe`). Called before
   uvicorn starts serving. If ``host`` is not a loopback address
   ({"127.0.0.1", "localhost", "::1"}) and ``AGORA_VOICE_SHIM_API_KEY``
   is not set in the environment, raise :class:`StartupConfigurationError`.
   The CLI catches it, logs a clear message, and exits non-zero. No
   traffic is ever served on a non-loopback bind without an API key.

2. **Per-request validation** (:func:`verify_request_auth`). FastAPI
   dependency that runs on every request. When the env var is set,
   require ``Authorization: Bearer <key>``; reject missing/wrong with
   the OpenAI-format 401. When the env var is unset and the bind is
   loopback (i.e. startup validation let us through), all requests are
   accepted — local-only deployment, no auth needed.

This module is intentionally self-contained: 7.4b does not need to
touch it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)


# Hosts considered local — bind to any of these and the API key
# requirement is relaxed (still honoured if the env var is set, but
# not enforced at startup).
LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1", "localhost", "::1",
})

# Env var holding the static API key.
API_KEY_ENV_VAR = "AGORA_VOICE_SHIM_API_KEY"


class StartupConfigurationError(RuntimeError):
    """Raised by :func:`assert_startup_safe` when the shim is
    configured in a way that would expose it to the network without
    authentication. The CLI catches this and exits non-zero before
    any traffic is served.
    """


def _is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


def assert_startup_safe(
    host: str,
    *,
    env: dict[str, str] | None = None,
    allowed_loopback: Iterable[str] = LOOPBACK_HOSTS,
) -> None:
    """Reject configurations that would expose the shim unauthenticated.

    Args:
        host: The host string uvicorn is about to bind to.
        env: Optional dict standing in for ``os.environ`` (tests).
            ``None`` uses the real environment.
        allowed_loopback: Hosts considered local. Defaults to
            :data:`LOOPBACK_HOSTS`.

    Raises:
        StartupConfigurationError: when ``host`` is not loopback AND
            ``AGORA_VOICE_SHIM_API_KEY`` is unset in ``env``.
    """
    env_map = env if env is not None else os.environ
    api_key = env_map.get(API_KEY_ENV_VAR, "")

    if host in allowed_loopback:
        # Loopback bind — always allowed, with or without an API key.
        return

    if not api_key:
        raise StartupConfigurationError(
            f"voice-shim refusing to bind to non-loopback host {host!r} "
            f"without {API_KEY_ENV_VAR} set. Set the env var to a long "
            "random string or bind to 127.0.0.1 / localhost. There is "
            "no --insecure override; this is by design (Phase 7 §13)."
        )


def verify_request_auth(request: Request) -> None:
    """FastAPI dependency — validate the ``Authorization`` header.

    When the env var is set, every request must carry
    ``Authorization: Bearer <key>`` matching the configured value.
    When the env var is unset (loopback deployment, startup already
    validated), all requests are accepted.

    Raises:
        HTTPException: 401 with OpenAI-format error body on missing or
            mismatched credentials.
    """
    api_key = os.environ.get(API_KEY_ENV_VAR, "")
    if not api_key:
        # Local deployment, no auth required. Startup validation
        # already ensured the bind is loopback.
        return

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": (
                        "Missing or malformed Authorization header. "
                        "Expected 'Bearer <token>'."
                    ),
                    "type": "invalid_request_error",
                    "code": "missing_authorization",
                }
            },
        )

    provided = header[len("Bearer "):].strip()
    if provided != api_key:
        logger.warning(
            "voice-shim rejected request from %s — bad token",
            request.client.host if request.client else "?",
        )
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "Invalid API key.",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
        )
