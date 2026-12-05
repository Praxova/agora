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

"""Tests for voice service clients (TTS + STT)."""

import io
import wave
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from agora.voice.audio import AudioPlayer, AudioRecorder, audio_to_wav_bytes
from agora.voice.stt_client import STTClient
from agora.voice.tts_client import DEFAULT_VOICE, RECOMMENDED_VOICES, TTSClient

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_wav_bytes(duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    """Generate silent WAV bytes for testing."""
    samples = np.zeros(int(sample_rate * duration_s), dtype=np.int16)
    return audio_to_wav_bytes(samples, sample_rate)


# ---------------------------------------------------------------------------
# TTS Client Tests
# ---------------------------------------------------------------------------

class TestTTSClient:
    """Tests for the Kokoro TTS client."""

    @pytest.mark.asyncio
    async def test_context_manager(self):
        """Client opens and closes cleanly."""
        async with TTSClient() as tts:
            assert tts._client is not None
        assert tts._client is None

    @pytest.mark.asyncio
    async def test_not_opened_raises(self):
        """Calling methods without context manager raises."""
        tts = TTSClient()
        with pytest.raises(RuntimeError, match="not opened"):
            await tts.synthesize("hello")

    @pytest.mark.asyncio
    async def test_synthesize(self):
        """Synthesize returns audio bytes from mock server."""
        fake_audio = b"RIFF" + b"\x00" * 100  # fake audio data

        mock_response = MagicMock()
        mock_response.content = fake_audio
        mock_response.raise_for_status = MagicMock()

        async with TTSClient() as tts:
            tts._client.post = MagicMock(return_value=mock_response)
            result = await tts.synthesize("Hello world")

            assert result == fake_audio
            tts._client.post.assert_called_once()
            call_kwargs = tts._client.post.call_args
            payload = call_kwargs.kwargs.get("json") or call_kwargs[1].get("json")
            assert payload["voice"] == DEFAULT_VOICE
            assert payload["input"] == "Hello world"

    @pytest.mark.asyncio
    async def test_synthesize_custom_voice(self):
        """Synthesize respects voice parameter."""
        mock_response = MagicMock()
        mock_response.content = b"audio"
        mock_response.raise_for_status = MagicMock()

        async with TTSClient() as tts:
            tts._client.post = MagicMock(return_value=mock_response)
            await tts.synthesize("Test", voice="am_adam")

            payload = tts._client.post.call_args.kwargs.get("json") or \
                      tts._client.post.call_args[1].get("json")
            assert payload["voice"] == "am_adam"

    @pytest.mark.asyncio
    async def test_health(self):
        """Health check returns dict."""
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value={"status": "healthy"})
        mock_response.raise_for_status = MagicMock()

        async with TTSClient() as tts:
            tts._client.get = MagicMock(return_value=mock_response)
            result = await tts.health()
            assert result["status"] == "healthy"

    @pytest.mark.asyncio
    async def test_list_voices(self):
        """List voices returns voice IDs."""
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value={"voices": ["af_heart", "am_adam"]})
        mock_response.raise_for_status = MagicMock()

        async with TTSClient() as tts:
            tts._client.get = MagicMock(return_value=mock_response)
            voices = await tts.list_voices()
            assert "af_heart" in voices

    def test_recommended_voices_exist(self):
        """Recommended voices dict is populated."""
        assert len(RECOMMENDED_VOICES) > 0
        assert DEFAULT_VOICE in RECOMMENDED_VOICES


# ---------------------------------------------------------------------------
# STT Client Tests
# ---------------------------------------------------------------------------

class TestSTTClient:
    """Tests for the Whisper STT client."""

    @pytest.mark.asyncio
    async def test_context_manager(self):
        """Client opens and closes cleanly."""
        async with STTClient() as stt:
            assert stt._client is not None
        assert stt._client is None

    @pytest.mark.asyncio
    async def test_not_opened_raises(self):
        """Calling methods without context manager raises."""
        stt = STTClient()
        with pytest.raises(RuntimeError, match="not opened"):
            await stt.transcribe(b"audio")

    @pytest.mark.asyncio
    async def test_transcribe(self):
        """Transcribe returns text from mock server."""
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value={"text": "Hello world"})
        mock_response.raise_for_status = MagicMock()

        async with STTClient() as stt:
            stt._client.post = MagicMock(return_value=mock_response)
            text = await stt.transcribe(b"fake-audio-data")

            assert text == "Hello world"
            stt._client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_transcribe_with_language(self):
        """Transcribe passes language parameter."""
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value={"text": "Bonjour"})
        mock_response.raise_for_status = MagicMock()

        async with STTClient(language="fr") as stt:
            stt._client.post = MagicMock(return_value=mock_response)
            text = await stt.transcribe(b"french-audio")
            assert text == "Bonjour"

    @pytest.mark.asyncio
    async def test_transcribe_verbose(self):
        """Verbose transcription returns full detail dict."""
        verbose_result = {
            "task": "transcribe",
            "language": "en",
            "duration": 2.5,
            "text": "Hello",
            "segments": [{"id": 0, "start": 0.0, "end": 2.5, "text": "Hello"}],
        }
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value=verbose_result)
        mock_response.raise_for_status = MagicMock()

        async with STTClient() as stt:
            stt._client.post = MagicMock(return_value=mock_response)
            result = await stt.transcribe_verbose(b"audio-data")
            assert result["language"] == "en"
            assert len(result["segments"]) == 1

    @pytest.mark.asyncio
    async def test_health(self):
        """Health check returns dict."""
        mock_response = MagicMock()
        mock_response.json = MagicMock(return_value={
            "status": "ok", "device": "cuda"
        })
        mock_response.raise_for_status = MagicMock()

        async with STTClient() as stt:
            stt._client.get = MagicMock(return_value=mock_response)
            result = await stt.health()
            assert result["status"] == "ok"


# ---------------------------------------------------------------------------
# Audio Module Tests
# ---------------------------------------------------------------------------

class TestAudioToWav:
    """Tests for the WAV conversion utility."""

    def test_produces_valid_wav(self):
        """audio_to_wav_bytes produces a parseable WAV file."""
        samples = np.zeros(8000, dtype=np.int16)  # 0.5s at 16kHz
        wav_bytes = audio_to_wav_bytes(samples, sample_rate=16000)

        # Should start with RIFF header
        assert wav_bytes[:4] == b"RIFF"

        # Should be parseable
        buf = io.BytesIO(wav_bytes)
        with wave.open(buf, "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getframerate() == 16000
            assert wf.getsampwidth() == 2
            assert wf.getnframes() == 8000

    def test_custom_sample_rate(self):
        """Respects custom sample rate."""
        samples = np.zeros(44100, dtype=np.int16)
        wav_bytes = audio_to_wav_bytes(samples, sample_rate=44100)
        buf = io.BytesIO(wav_bytes)
        with wave.open(buf, "rb") as wf:
            assert wf.getframerate() == 44100

    def test_empty_audio(self):
        """Handles zero-length audio."""
        samples = np.array([], dtype=np.int16)
        wav_bytes = audio_to_wav_bytes(samples)
        assert wav_bytes[:4] == b"RIFF"


class TestAudioRecorder:
    """Tests for AudioRecorder (without actual audio devices)."""

    def test_initial_state(self):
        """Recorder starts in non-recording state."""
        recorder = AudioRecorder()
        assert not recorder.is_recording

    def test_stop_without_start(self):
        """Stopping without starting returns empty bytes."""
        recorder = AudioRecorder()
        result = recorder.stop()
        assert result == b""

    @patch("agora.voice.audio._lazy_import_sounddevice")
    def test_start_creates_stream(self, mock_import):
        """Starting opens an InputStream."""
        mock_sd = MagicMock()
        mock_stream = MagicMock()
        mock_sd.InputStream.return_value = mock_stream
        mock_import.return_value = mock_sd

        recorder = AudioRecorder()
        recorder.start()

        assert recorder.is_recording
        mock_sd.InputStream.assert_called_once()
        mock_stream.start.assert_called_once()

        # Clean up
        recorder._recording = False
        recorder.stop()


class TestAudioPlayer:
    """Tests for AudioPlayer (without actual audio devices)."""

    def test_initial_state(self):
        """Player starts not playing."""
        player = AudioPlayer()
        assert not player.is_playing

    def test_play_empty_returns(self):
        """Playing empty bytes does nothing."""
        player = AudioPlayer()
        player.play(b"")  # Should not raise

    @patch("agora.voice.audio._lazy_import_sounddevice")
    def test_play_valid_wav(self, mock_import):
        """Playing valid WAV calls sounddevice.play."""
        mock_sd = MagicMock()
        mock_sd.wait = MagicMock()
        mock_import.return_value = mock_sd

        player = AudioPlayer()
        wav_bytes = _make_wav_bytes(0.1)
        player.play(wav_bytes)

        mock_sd.play.assert_called_once()

    def test_stop_when_not_playing(self):
        """Stopping when not playing is a no-op."""
        player = AudioPlayer()
        player.stop()  # Should not raise


# ---------------------------------------------------------------------------
# Voice Controls Widget Tests
# ---------------------------------------------------------------------------

class TestRecordingIndicator:
    """Tests for the RecordingIndicator widget."""

    def test_initial_state_hidden(self):
        """Indicator starts hidden."""
        from agora.ui.widgets.voice_controls import RecordingIndicator

        # Need a QApplication for widget tests — skip if not available
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None:
                pytest.skip("No QApplication available")
        except Exception:
            pytest.skip("PySide6 not available")

        indicator = RecordingIndicator()
        assert not indicator.isVisible()

    def test_start_shows_indicator(self):
        """Starting makes indicator visible."""
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None:
                pytest.skip("No QApplication available")
        except Exception:
            pytest.skip("PySide6 not available")

        from agora.ui.widgets.voice_controls import RecordingIndicator
        indicator = RecordingIndicator()
        indicator.start()
        assert indicator.isVisible()
        indicator.stop()

    def test_stop_hides_indicator(self):
        """Stopping hides the indicator."""
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None:
                pytest.skip("No QApplication available")
        except Exception:
            pytest.skip("PySide6 not available")

        from agora.ui.widgets.voice_controls import RecordingIndicator
        indicator = RecordingIndicator()
        indicator.start()
        indicator.stop()
        assert not indicator.isVisible()

    def test_set_level_clamps(self):
        """Level values are clamped to 0.0–1.0."""
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None:
                pytest.skip("No QApplication available")
        except Exception:
            pytest.skip("PySide6 not available")

        from agora.ui.widgets.voice_controls import RecordingIndicator
        indicator = RecordingIndicator()
        indicator.set_level(1.5)
        assert indicator._level == 1.0
        indicator.set_level(-0.5)
        assert indicator._level == 0.0


# ---------------------------------------------------------------------------
# AgentConfig voice field
# ---------------------------------------------------------------------------

class TestAgentConfigVoice:
    """Tests for the voice field on AgentConfig."""

    def test_default_voice(self):
        """AgentConfig has a default voice."""
        from agora.core.models import AgentConfig
        config = AgentConfig(
            agent_id="test",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
        )
        # Phase 7.7b: AgentConfig.voice is now a VoiceConfig sub-model.
        # The Kokoro voice lives at .default_voice.
        assert config.voice.default_voice == "af_heart"

    def test_custom_voice(self):
        """Voice can be set to a custom value."""
        from agora.core.models import AgentConfig, VoiceConfig
        config = AgentConfig(
            agent_id="test",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            voice=VoiceConfig(default_voice="am_adam"),
        )
        assert config.voice.default_voice == "am_adam"

    def test_voice_in_serialization(self):
        """Voice field round-trips through dict serialization."""
        from agora.core.models import AgentConfig, VoiceConfig
        config = AgentConfig(
            agent_id="test",
            name="Test",
            description="Test agent",
            capabilities=["testing"],
            system_prompt="You are a test agent.",
            voice=VoiceConfig(default_voice="bm_george"),
        )
        data = config.model_dump()
        # The voice field now serialises as a dict, not a bare string.
        assert isinstance(data["voice"], dict)
        assert data["voice"]["default_voice"] == "bm_george"

        restored = AgentConfig(**data)
        assert restored.voice.default_voice == "bm_george"
