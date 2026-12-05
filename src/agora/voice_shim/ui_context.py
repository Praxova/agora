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

"""Voice-shim → agora-ui context bridge (Unit 5 of the
``ui_context_v0`` brief).

Per chat-completions request, this module reaches out to the GUI's
loopback ``agora-ui`` server, fetches the manifest and the focused
panel's summary, and formats them as a small block the shim prepends
to the model's prompt. Silent-skip on ANY failure so the voice path
never degrades because the GUI is closed.

Design points:

* Flag-gated: ``AGORA_SHIM_UI_CONTEXT=1`` (default off).
* Total HTTP budget 300 ms across the two requests — voice latency is
  the point; a slow / down GUI must never delay the reply.
* No dependency on :mod:`agora.ui_context` — the shim is a separate
  process and only knows about the HTTP wire format.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)


FLAG_ENV_VAR = "AGORA_SHIM_UI_CONTEXT"
PORT_ENV_VAR = "AGORA_UI_MCP_PORT"
DEFAULT_PORT: int = 8005

# Total HTTP time budget for the two requests combined. Set aggressively
# — a stalled GUI must not bleed into TTFA. Per-request timeout is
# derived from this so a slow manifest still leaves headroom for the
# focused-panel call.
DEFAULT_TIMEOUT_SECONDS: float = 0.3


def _flag_enabled() -> bool:
    return os.environ.get(FLAG_ENV_VAR, "").strip() in (
        "1", "true", "yes", "on",
    )


def _base_url() -> str:
    raw = os.environ.get(PORT_ENV_VAR, "").strip()
    port = DEFAULT_PORT
    if raw:
        try:
            port = int(raw)
        except ValueError:
            pass
    return f"http://127.0.0.1:{port}"


async def fetch_context(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch ``(manifest, focused)`` from the agora-ui server.

    Returns ``(None, None)`` on ANY failure (connection refused,
    timeout, non-200, malformed JSON). Callers pass the tuple to
    :func:`format_context_block`; that function returns ``None`` for
    ``(None, None)`` so the caller's decision to skip is a single
    if-block.

    Args:
        timeout: Total budget for BOTH requests combined. Per-request
            timeout is half of this so a slow first call leaves room
            for the second.
        client: Optional pre-built ``httpx.AsyncClient`` — tests pass
            a mock-transport client to exercise the failure branches.
            When ``None``, a short-lived client is created per call
            (production).
    """
    base = _base_url()
    per_request = max(0.05, timeout / 2)

    async def _run(session: httpx.AsyncClient) -> tuple[
        dict[str, Any] | None, dict[str, Any] | None,
    ]:
        manifest: dict[str, Any] | None = None
        focused: dict[str, Any] | None = None
        try:
            r = await session.get(
                f"{base}/context/manifest", timeout=per_request,
            )
            if r.status_code == 200:
                manifest = r.json()
        except Exception as exc:
            logger.debug("shim: /context/manifest fetch failed: %s", exc)
            return None, None
        try:
            r = await session.get(
                f"{base}/context/focused", timeout=per_request,
            )
            if r.status_code == 200:
                focused = r.json()
            elif r.status_code == 204:
                focused = None
            else:
                logger.debug(
                    "shim: /context/focused non-200: %s", r.status_code,
                )
        except Exception as exc:
            logger.debug("shim: /context/focused fetch failed: %s", exc)
            # Manifest already retrieved; return partial.
        return manifest, focused

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient() as session:
        return await _run(session)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _summarise_focused(focused: dict[str, Any]) -> str:
    """Compact one-line summary of a focused-panel tree.

    We deliberately DO NOT expand the whole tree here — the panel's
    summary read is already budget-capped by the server (default 2000
    chars). What we render is: panel id/title + describe-line +
    top-level status_counts if present.
    """
    parts: list[str] = []
    pid = focused.get("id", "?")
    label = focused.get("label", "")
    parts.append(f"{pid}" + (f" — {label}" if label else ""))
    anns = focused.get("annotations") or {}
    counts = anns.get("status_counts")
    if isinstance(counts, dict) and counts:
        counts_bit = ", ".join(
            f"{k}:{v}" for k, v in sorted(counts.items())
        )
        parts.append(f"[{counts_bit}]")
    if anns.get("selection"):
        parts.append(f"selection={anns['selection']}")
    if anns.get("truncated"):
        parts.append("(truncated)")
    return " ".join(parts)


def _summarise_manifest_line(entry: dict[str, Any]) -> str:
    """One line per manifest entry — panel_id, describe, dirty stamp."""
    pid = entry.get("panel_id", "?")
    title = entry.get("title", "")
    describe = entry.get("describe", "")
    dirty = entry.get("dirty_at", "")
    focused = " (focused)" if entry.get("focused") else ""
    left = f"{pid}" + (f" ({title})" if title and title != pid else "")
    right_bits: list[str] = []
    if describe:
        right_bits.append(describe)
    if dirty:
        right_bits.append(f"dirty {dirty}")
    right = " — ".join(right_bits) if right_bits else "(no describe)"
    return f"{left}{focused} — {right}"


def format_context_block(
    manifest: dict[str, Any] | None,
    focused: dict[str, Any] | None,
) -> str | None:
    """Render the ``[UI context]`` block, or return ``None`` to skip.

    Returns ``None`` if there is nothing worth prepending — no
    manifest AND no focused panel (the GUI is down or has no
    providers registered). Callers unconditionally test the return
    for None before splicing.
    """
    if not manifest and not focused:
        return None
    lines: list[str] = ["[UI context]"]
    if focused is not None:
        lines.append(f"Focused: {_summarise_focused(focused)}")
    else:
        lines.append("Focused: (none)")
    panels = manifest.get("panels", []) if manifest else []
    if panels:
        lines.append("Panels:")
        for p in panels:
            lines.append(f"  - {_summarise_manifest_line(p)}")
    else:
        lines.append("Panels: (none registered)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The main entry point: prompt-side splice
# ---------------------------------------------------------------------------


async def prepend_ui_context(
    prompt: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Fetch + format + prepend, or return ``prompt`` unchanged.

    This is the shim's ONE integration point. Called from
    ``server._handle_chat_completion`` right after
    ``extract_latest_user_message`` returns and BEFORE
    ``orchestrator.get_runtime`` is invoked — the runtime sees the
    context in its user turn.

    Behaviour:
      * Flag off → returns ``prompt`` unchanged.
      * Flag on + GUI up → returns ``block + "\\n\\n" + prompt``.
      * Flag on + GUI down / timeout / malformed → returns ``prompt``
        unchanged (silent skip, debug-log only).
    """
    if not _flag_enabled():
        return prompt
    try:
        manifest, focused = await fetch_context(
            timeout=timeout, client=client,
        )
    except Exception as exc:  # noqa: BLE001 — belt-and-suspenders
        logger.debug("shim: ui-context fetch raised: %s", exc)
        return prompt
    block = format_context_block(manifest, focused)
    if block is None:
        return prompt
    return f"{block}\n\n{prompt}"
