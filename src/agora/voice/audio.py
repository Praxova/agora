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

"""Audio I/O for voice integration — microphone capture and playback.

Uses sounddevice (PortAudio) for cross-platform audio I/O.
Works natively with PipeWire on Ubuntu 22.04/24.04.
"""

import io
import logging
import struct
import threading
import wave
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

# Audio settings for speech
SAMPLE_RATE = 16000       # 16kHz — Whisper's native rate
CHANNELS = 1              # Mono
DTYPE = "int16"           # 16-bit PCM
BLOCKSIZE = 1024          # Frames per callback block


def _lazy_import_sounddevice():
    """Import sounddevice lazily to avoid import errors in test/headless environments."""
    try:
        import sounddevice as sd
        return sd
    except (ImportError, OSError) as e:
        logger.error(f"sounddevice not available: {e}")
        raise RuntimeError(
            "sounddevice is required for audio I/O. "
            "Install with: pip install sounddevice"
        ) from e


def audio_to_wav_bytes(
    audio_data: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    channels: int = CHANNELS,
) -> bytes:
    """Convert a numpy audio array to WAV bytes.

    Args:
        audio_data: int16 numpy array of audio samples.
        sample_rate: Sample rate in Hz.
        channels: Number of channels.

    Returns:
        Complete WAV file as bytes (including header).
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit = 2 bytes
        wf.setframerate(sample_rate)
        wf.writeframes(audio_data.tobytes())
    return buf.getvalue()


@dataclass
class AudioRecorder:
    """Push-to-talk microphone recorder.

    Captures audio from the default input device while recording is active.
    Thread-safe — start/stop can be called from Qt GUI thread.

    Usage:
        recorder = AudioRecorder()
        recorder.start()       # Begin capturing
        # ... user holds button ...
        wav_bytes = recorder.stop()  # Returns WAV bytes
    """

    sample_rate: int = SAMPLE_RATE
    channels: int = CHANNELS
    blocksize: int = BLOCKSIZE
    on_level: Optional[Callable[[float], None]] = None  # Callback with RMS level (0.0-1.0)

    _recording: bool = field(default=False, init=False, repr=False)
    _chunks: list = field(default_factory=list, init=False, repr=False)
    _stream: object = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def start(self) -> None:
        """Start recording from the default microphone."""
        sd = _lazy_import_sounddevice()

        with self._lock:
            if self._recording:
                logger.warning("Already recording")
                return

            self._chunks = []
            self._recording = True

        def callback(indata, frames, time_info, status):
            if status:
                logger.warning(f"Audio input status: {status}")
            if self._recording:
                self._chunks.append(indata.copy())
                # Report audio level for visual feedback
                if self.on_level:
                    rms = np.sqrt(np.mean(indata.astype(np.float32) ** 2))
                    # Normalize to 0.0-1.0 range (int16 max = 32767)
                    level = min(rms / 8000.0, 1.0)
                    self.on_level(level)

        self._stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype=DTYPE,
            blocksize=self.blocksize,
            callback=callback,
        )
        self._stream.start()
        logger.info("Recording started")

    def stop(self) -> bytes:
        """Stop recording and return captured audio as WAV bytes.

        Returns:
            WAV file bytes, or empty bytes if nothing was recorded.
        """
        with self._lock:
            self._recording = False

        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

        if not self._chunks:
            logger.warning("No audio captured")
            return b""

        # Concatenate all chunks into a single array
        audio_data = np.concatenate(self._chunks, axis=0)
        # Flatten to 1D if needed (mono)
        if audio_data.ndim > 1:
            audio_data = audio_data[:, 0]

        duration = len(audio_data) / self.sample_rate
        logger.info(f"Recording stopped: {duration:.1f}s, {len(audio_data)} samples")

        return audio_to_wav_bytes(audio_data, self.sample_rate, self.channels)

    @property
    def is_recording(self) -> bool:
        """Whether the recorder is currently capturing audio."""
        return self._recording


@dataclass
class AudioPlayer:
    """Audio playback for TTS output.

    Plays WAV audio bytes through the default output device.
    Supports stop/interrupt for cancelling playback mid-stream.

    Usage:
        player = AudioPlayer()
        player.play(wav_bytes)     # Blocking playback
        # or
        player.play_async(wav_bytes)  # Non-blocking
        player.stop()              # Interrupt playback
    """

    _playing: bool = field(default=False, init=False, repr=False)
    _stop_event: threading.Event = field(
        default_factory=threading.Event, init=False, repr=False
    )
    _play_thread: Optional[threading.Thread] = field(
        default=None, init=False, repr=False
    )

    def play(self, wav_bytes: bytes) -> None:
        """Play WAV audio bytes (blocking).

        Args:
            wav_bytes: Complete WAV file as bytes.
        """
        sd = _lazy_import_sounddevice()

        if not wav_bytes:
            logger.warning("No audio to play")
            return

        self._stop_event.clear()
        self._playing = True

        try:
            # Parse WAV header to get format info
            buf = io.BytesIO(wav_bytes)
            with wave.open(buf, "rb") as wf:
                sample_rate = wf.getframerate()
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                frames = wf.readframes(wf.getnframes())

            # Convert to numpy array
            if sample_width == 2:
                audio = np.frombuffer(frames, dtype=np.int16)
            elif sample_width == 4:
                audio = np.frombuffer(frames, dtype=np.int32)
            else:
                audio = np.frombuffer(frames, dtype=np.uint8)

            if channels > 1:
                audio = audio.reshape(-1, channels)

            duration = len(audio) / sample_rate  # both mono (1D) and reshaped multi-channel (frames × channels) divide by sample_rate
            logger.info(f"Playing audio: {duration:.1f}s, {sample_rate}Hz, {channels}ch")

            # Play with sounddevice
            sd.play(audio, samplerate=sample_rate)

            # Wait for completion or stop signal
            # Check every 100ms so we can respond to stop()
            total_samples = len(audio) if audio.ndim == 1 else audio.shape[0]
            total_time = total_samples / sample_rate
            elapsed = 0.0
            while elapsed < total_time and not self._stop_event.is_set():
                self._stop_event.wait(timeout=0.1)
                elapsed += 0.1

            if self._stop_event.is_set():
                sd.stop()
                logger.info("Playback interrupted")
            else:
                sd.wait()  # Ensure playback completes
                logger.debug("Playback complete")

        except Exception as e:
            logger.error(f"Playback error: {e}", exc_info=True)
        finally:
            self._playing = False

    def play_async(self, wav_bytes: bytes) -> None:
        """Play WAV audio in a background thread (non-blocking).

        Args:
            wav_bytes: Complete WAV file as bytes.
        """
        self.stop()  # Stop any current playback first
        self._play_thread = threading.Thread(
            target=self.play, args=(wav_bytes,), daemon=True
        )
        self._play_thread.start()

    def stop(self) -> None:
        """Stop current playback if active."""
        if self._playing:
            self._stop_event.set()
            if self._play_thread and self._play_thread.is_alive():
                self._play_thread.join(timeout=1.0)

    @property
    def is_playing(self) -> bool:
        """Whether audio is currently playing."""
        return self._playing
