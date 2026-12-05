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

"""Client for the Whisper STT service.

Whisper server exposes an OpenAI-compatible API at http://localhost:8890.
This client posts audio and receives transcribed text back.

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


@dataclass
class STTClient:
    """Client for Whisper STT service.

    Uses sync httpx internally to avoid QtAsyncio event loop limitations.
    Async methods use asyncio.to_thread() to stay non-blocking.

    Usage:
        async with STTClient() as stt:
            text = await stt.transcribe(audio_bytes)
    """

    base_url: str = "http://localhost:8890"
    language: str | None = None  # None = auto-detect
    timeout: float = 30.0
    _client: Optional[httpx.Client] = field(default=None, repr=False)

    async def __aenter__(self) -> "STTClient":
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
            raise RuntimeError("STTClient not opened. Use 'async with STTClient() as stt:'")
        return self._client

    def _transcribe_sync(
        self,
        audio_data: bytes,
        filename: str,
        language: str | None,
        response_format: str,
    ) -> str:
        """Synchronous transcription — runs in thread via to_thread()."""
        client = self._get_client()
        lang = language or self.language

        files = {"file": (filename, audio_data, "audio/wav")}
        data = {
            "model": "whisper-large-v3",
            "response_format": response_format,
        }
        if lang:
            data["language"] = lang

        logger.debug(f"STT request: {len(audio_data)} bytes, lang={lang}")

        response = client.post(
            "/v1/audio/transcriptions",
            files=files,
            data=data,
        )
        response.raise_for_status()

        if response_format == "text":
            text = response.text
        else:
            result = response.json()
            text = result.get("text", "")

        logger.info(f"STT transcribed {len(audio_data)} bytes → '{text[:80]}...'")
        return text

    async def transcribe(
        self,
        audio_data: bytes,
        filename: str = "audio.wav",
        language: str | None = None,
        response_format: str = "json",
    ) -> str:
        """Transcribe audio bytes to text (async, thread-safe).

        Args:
            audio_data: Raw audio bytes (WAV, MP3, FLAC, etc.).
            filename: Filename hint for the server.
            language: Language code (e.g., "en"). None = auto-detect.
            response_format: "json", "text", or "verbose_json".

        Returns:
            Transcribed text string.
        """
        return await asyncio.to_thread(
            self._transcribe_sync,
            audio_data, filename, language, response_format,
        )

    async def transcribe_verbose(
        self,
        audio_data: bytes,
        filename: str = "audio.wav",
        language: str | None = None,
    ) -> dict:
        """Transcribe with full segment-level detail.

        Returns dict with: task, language, duration, text, segments[]
        """
        def _verbose():
            client = self._get_client()
            lang = language or self.language
            files = {"file": (filename, audio_data, "audio/wav")}
            data = {
                "model": "whisper-large-v3",
                "response_format": "verbose_json",
            }
            if lang:
                data["language"] = lang
            response = client.post(
                "/v1/audio/transcriptions",
                files=files,
                data=data,
            )
            response.raise_for_status()
            return response.json()

        return await asyncio.to_thread(_verbose)

    async def health(self) -> dict:
        """Check service health."""
        def _check():
            client = self._get_client()
            response = client.get("/health")
            response.raise_for_status()
            return response.json()
        return await asyncio.to_thread(_check)
