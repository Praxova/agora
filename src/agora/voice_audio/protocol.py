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

"""Wire-format types for the local audio service control protocol.

Implements `docs/phase7_voice_audio_protocol.md` §3–§5 verbatim:

  - Commands (GUI → service): ``start`` / ``stop`` / ``set_voice`` /
    ``ping`` / ``hello`` (v2 stub).
  - Events (service → GUI): ``status`` / ``mic_level`` / ``speaking`` /
    ``transcript`` / ``error`` / ``pong`` / ``hello_ack`` (v2 stub).
  - Single JSON text frame per message; ``type`` is the discriminator.
  - Unknown fields tolerated (forward-compat); unknown ``type`` produces
    a structured error result that the server translates into an
    ``error`` event — errors are events, not connection-fatal.

The dataclasses are frozen so messages flowing through the service are
immutable by accident. Parsing is strict on required fields, lenient
on extras.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

# ---------------------------------------------------------------------------
# Commands (GUI → audio service)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StartCommand:
    type: Literal["start"] = "start"
    agent_id: str = ""
    voice_id: str = ""


@dataclass(frozen=True)
class StopCommand:
    type: Literal["stop"] = "stop"


@dataclass(frozen=True)
class SetVoiceCommand:
    type: Literal["set_voice"] = "set_voice"
    voice_id: str = ""


@dataclass(frozen=True)
class PingCommand:
    type: Literal["ping"] = "ping"


@dataclass(frozen=True)
class HelloCommand:
    """v2 protocol-version handshake. v1 doesn't send this; we accept
    ``protocol_version=1`` as a no-op for forward compatibility."""
    type: Literal["hello"] = "hello"
    protocol_version: int = 1


Command = StartCommand | StopCommand | SetVoiceCommand | PingCommand | HelloCommand


# ---------------------------------------------------------------------------
# Events (audio service → GUI)
# ---------------------------------------------------------------------------


ConnectionState = Literal[
    "disconnected", "connecting", "connected", "reconnecting",
]


@dataclass(frozen=True)
class StatusEvent:
    """Connection-state transition. Also emitted immediately after a
    new client connects, to bring it up to speed."""
    type: Literal["status"] = "status"
    connection: ConnectionState = "disconnected"
    agent_id: str | None = None
    voice_id: str | None = None
    attempt: int | None = None  # populated on `reconnecting`


@dataclass(frozen=True)
class MicLevelEvent:
    """RMS-normalised mic level in 0.0–1.0. Cadence target ~30 Hz,
    actual rate may drift under load — GUI must not assume exact timing."""
    type: Literal["mic_level"] = "mic_level"
    level: float = 0.0


@dataclass(frozen=True)
class SpeakingEvent:
    """Edge-triggered: True at start of TTS playback, False at end.
    Receiver maintains its own boolean state from the edges."""
    type: Literal["speaking"] = "speaking"
    value: bool = False


@dataclass(frozen=True)
class TranscriptEvent:
    """STT output from Unmute. ``final=False`` is a partial that may be
    revised; ``final=True`` is the committed user turn."""
    type: Literal["transcript"] = "transcript"
    text: str = ""
    final: bool = False


@dataclass(frozen=True)
class ErrorEvent:
    """Per protocol §7: errors are events, not connection-fatal. The
    WebSocket stays usable; the GUI surfaces ``message`` to the user."""
    type: Literal["error"] = "error"
    code: str = "internal_error"
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PongEvent:
    type: Literal["pong"] = "pong"


@dataclass(frozen=True)
class HelloAckEvent:
    """Response to a v2 ``hello``. Reserved; v1 implementation echoes
    the version back."""
    type: Literal["hello_ack"] = "hello_ack"
    protocol_version: int = 1


Event = (
    StatusEvent
    | MicLevelEvent
    | SpeakingEvent
    | TranscriptEvent
    | ErrorEvent
    | PongEvent
    | HelloAckEvent
)


# ---------------------------------------------------------------------------
# Parse + serialise
# ---------------------------------------------------------------------------


# Recognised error codes — protocol §7. Extensible; receivers MUST
# tolerate unknown codes (they're strings, not enums on the wire).
ERROR_CODES = frozenset({
    "unmute_unreachable",
    "unmute_disconnected",
    "audio_device_error",
    "invalid_command",
    "not_started",
    "voice_unknown",
    "agent_unknown",
    "internal_error",
    "unsupported_version",
})


class ParseError(Exception):
    """Raised by :func:`parse_command` on malformed input. The server
    catches this and emits an ``error`` event with code
    ``invalid_command`` — the WebSocket stays open per protocol §7."""

    def __init__(self, message: str, *, code: str = "invalid_command") -> None:
        super().__init__(message)
        self.code = code
        self.message_text = message


def parse_command(raw: str | bytes) -> Command:
    """Decode a single JSON text frame to a :data:`Command`.

    Args:
        raw: The raw WebSocket frame payload — either ``str`` or
            ``bytes`` (UTF-8). Both are tolerated; binary-frame
            decoding is the caller's responsibility (and a
            binary-frame arriving at all is a protocol violation per
            §3 — the caller should reject before reaching here).

    Returns:
        A frozen dataclass instance for the matched command type.

    Raises:
        ParseError: Malformed JSON, missing ``type``, unknown
            ``type``, or required field absent / wrong type.
    """
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ParseError(
                "Frame is not valid UTF-8."
            ) from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ParseError(f"Frame is not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise ParseError("Frame must be a JSON object.")

    msg_type = payload.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise ParseError("Missing or invalid 'type' field.")

    # Dispatch — unknown fields are silently tolerated (forward-compat).
    if msg_type == "start":
        agent_id = payload.get("agent_id", "")
        voice_id = payload.get("voice_id", "")
        if not isinstance(agent_id, str) or not agent_id:
            raise ParseError("'start' requires non-empty 'agent_id' (str).")
        if not isinstance(voice_id, str) or not voice_id:
            raise ParseError("'start' requires non-empty 'voice_id' (str).")
        return StartCommand(agent_id=agent_id, voice_id=voice_id)

    if msg_type == "stop":
        return StopCommand()

    if msg_type == "set_voice":
        voice_id = payload.get("voice_id", "")
        if not isinstance(voice_id, str) or not voice_id:
            raise ParseError("'set_voice' requires non-empty 'voice_id' (str).")
        return SetVoiceCommand(voice_id=voice_id)

    if msg_type == "ping":
        return PingCommand()

    if msg_type == "hello":
        version = payload.get("protocol_version", 1)
        if not isinstance(version, int) or version < 1:
            raise ParseError("'hello' protocol_version must be a positive int.")
        return HelloCommand(protocol_version=version)

    raise ParseError(f"Unknown command type: {msg_type!r}")


def event_to_json(event: Event) -> str:
    """Serialise an event to its JSON wire form.

    ``None`` fields are dropped so the on-wire payload matches the
    spec's "field present when populated" shape (e.g.,
    ``StatusEvent.attempt`` is only included on ``reconnecting``).
    """
    raw = asdict(event)
    cleaned = {k: v for k, v in raw.items() if v is not None}
    return json.dumps(cleaned, ensure_ascii=False)
