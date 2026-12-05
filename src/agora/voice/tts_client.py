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

"""Async client for the Kokoro TTS service.

Kokoro exposes an OpenAI-compatible API at http://localhost:8880.
This client posts text and receives audio bytes back.

Note: Uses synchronous httpx internally, wrapped in asyncio.to_thread(),
because QtAsyncio's event loop doesn't support getaddrinfo() which
httpx.AsyncClient needs for DNS resolution.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# Default voices — a curated subset of Kokoro's 67 voices
DEFAULT_VOICE = "af_heart"
RECOMMENDED_VOICES = {
    "af_heart": "Female, warm and friendly",
    "af_bella": "Female, clear and professional",
    "af_nova": "Female, energetic",
    "af_jessica": "Female, calm",
    "am_adam": "Male, neutral",
    "am_michael": "Male, warm",
    "am_echo": "Male, deep",
    "bm_george": "British male",
    "bf_emma": "British female",
}


@dataclass
class TTSClient:
    """Client for Kokoro TTS service.

    Uses sync httpx internally to avoid QtAsyncio event loop limitations.
    Async methods use asyncio.to_thread() to stay non-blocking.

    Usage:
        tts = TTSClient()
        audio = await tts.synthesize("Hello world")
    """

    base_url: str = "http://localhost:8880"
    default_voice: str = DEFAULT_VOICE
    default_format: str = "wav"  # wav for playback, mp3 for storage
    timeout: float = 30.0
    _client: Optional[httpx.Client] = field(default=None, repr=False)

    async def __aenter__(self) -> "TTSClient":
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            raise RuntimeError("TTSClient not opened. Use 'async with TTSClient() as tts:'")
        return self._client

    def _synthesize_sync(
        self,
        text: str,
        voice: str,
        response_format: str,
    ) -> bytes:
        """Synchronous synthesis — runs in thread via to_thread()."""
        client = self._get_client()
        payload = {
            "model": "kokoro",
            "input": text,
            "voice": voice,
            "response_format": response_format,
        }
        logger.debug(f"TTS request: voice={voice} format={response_format} len={len(text)}")
        response = client.post("/v1/audio/speech", json=payload)
        response.raise_for_status()
        audio_bytes = response.content
        logger.info(
            f"TTS synthesized {len(text)} chars → {len(audio_bytes)} bytes "
            f"({response_format}, voice={voice})"
        )
        return audio_bytes

    async def synthesize(
        self,
        text: str,
        voice: str | None = None,
        response_format: str | None = None,
    ) -> bytes:
        """Convert text to speech audio bytes (async, thread-safe).

        Args:
            text: Text to synthesize.
            voice: Kokoro voice ID (e.g., "af_heart"). Uses default if None.
            response_format: Audio format — "wav", "mp3", or "opus".

        Returns:
            Raw audio bytes in the requested format.
        """
        return await asyncio.to_thread(
            self._synthesize_sync,
            text,
            voice or self.default_voice,
            response_format or self.default_format,
        )

    async def health(self) -> dict:
        """Check service health."""
        def _check():
            client = self._get_client()
            response = client.get("/health")
            response.raise_for_status()
            return response.json()
        return await asyncio.to_thread(_check)

    async def list_voices(self) -> list[str]:
        """Get all available voice IDs from the service."""
        def _list():
            client = self._get_client()
            response = client.get("/v1/audio/voices")
            response.raise_for_status()
            return response.json().get("voices", [])
        return await asyncio.to_thread(_list)
