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

"""Phase 7.4 — Agora Voice Shim.

OpenAI-compatible HTTP/SSE adapter in front of the Agora orchestrator.
Anything that speaks ``POST /v1/chat/completions`` (Unmute, OpenAI
SDK, third-party automation, local TUIs) can drive Agora through this
service. The shim is a separate process from the GUI; both share
persistent state at the Postgres + bus layer only (see
``docs/phase7_voice_redesign.md`` §3 and §7 for the canonical spec).

Phase 7.4a (this module's first iteration) ships the request/response
plumbing, auth, lifespan, CLI entry point, and the non-voice path
end-to-end. ``voice_mode=true`` is parsed and logged but always
downcast to ``False`` before reaching the runtime — voice translation
lands in 7.4b.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
