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

"""Phase 7.6a — Agora Audio I/O Service.

Standalone process that owns the microphone, the speakers, and the
WebSocket to the Unmute backend. Exposes a single local control
WebSocket on ``ws://127.0.0.1:8003/control`` that the GUI (Phase 7.6b)
consumes.

Wire format and lifecycle are specified in
``docs/phase7_voice_audio_protocol.md`` — that document is the
contract; this package implements it.

Architecture note (Rust-portability constraint, §12 Q1): audio I/O
runs in worker threads driven by PortAudio callbacks; the asyncio
event loop owns the WebSockets. The boundary is a bounded
``queue.Queue`` for thread→thread plus ``loop.call_soon_threadsafe``
for thread→asyncio. NO async generators cross that boundary.

7.6a-1 ships the package skeleton: the protocol surface, the audio I/O
plumbing with worker-thread + queue shape, a single-shot Unmute
client (NO reconnect), and the control WebSocket server. 7.6a-2 adds
reconnect, real 30 Hz mic_level cadence, and verified Unmute payload
sourcing.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
