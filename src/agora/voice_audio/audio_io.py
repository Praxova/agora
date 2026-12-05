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

"""Microphone + speaker I/O for the audio service.

Lives entirely in worker threads driven by PortAudio's native callback
threads. The interface to the asyncio side is two bounded
``queue.Queue`` instances + a thread-safe callback hook for level
events. NO async generators cross this boundary — the Rust-portability
constraint from `docs/phase7_voice_redesign.md` §12 Q1.

Sample format is locked at 24 kHz / 16-bit / mono — Unmute's expected
ingest. Phase 5's :mod:`agora.voice.audio` uses 16 kHz for Whisper;
that path is independent and stays as-is.

7.6a-1 scope: plumbing + shape. The mic_level emitter computes a
periodic RMS and pushes ``MicLevelEvent``-shaped values through the
caller-supplied callback. Cadence and value verification are 7.6a-2.
The output stream is wired but receives no audio frames in 7.6a-1
(the Unmute client doesn't decode real audio yet).
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


# Locked sample format. See docstring above.
SAMPLE_RATE_HZ = 24_000
CHANNELS = 1
DTYPE = "int16"
# Block size: ~33 ms at 24 kHz. Drives both PortAudio callback cadence
# AND mic_level emission rate — at this size, callbacks naturally fire
# at ~30 Hz which is the protocol's target.
BLOCK_FRAMES = 800  # 800 / 24000 ≈ 33.3 ms

# Bounded queue depths. Backpressure: drop-oldest with a counter.
_INPUT_QUEUE_MAX = 50   # ~1.6 s of audio at 33 ms blocks
# V1 (AGORA-003) — output queue deepened to ≈16 s. Unmute's TTS
# decoder bursts faster than real-time playback (~3-5× speed for
# short utterances), and the prior 50-block ceiling (1.6 s)
# overflowed within a sentence — the drop-oldest fallback silently
# trimmed the START of every reply. 500 blocks fits a full multi-
# sentence response without dropping; the operator hears every word
# from "Let" through "?" with the same drop-oldest backstop in
# place for the genuinely pathological case.
_OUTPUT_QUEUE_MAX = 500

# Int16 full-scale reference for RMS → 0–1 normalisation.
_INT16_FULL_SCALE = 32767.0


def _lazy_import_sounddevice() -> Any:
    """Defer the sounddevice import so headless test environments do
    not pay the PortAudio probe cost. Mirrors the pattern from
    :mod:`agora.voice.audio`."""
    try:
        import sounddevice as sd  # type: ignore[import-untyped]
        return sd
    except (ImportError, OSError) as exc:
        logger.error("sounddevice not available: %s", exc)
        raise RuntimeError(
            "sounddevice is required for the audio service. "
            "Install with: pip install sounddevice"
        ) from exc


@dataclass
class AudioIOStats:
    """Counters surfaced for observability. Not part of the wire
    protocol; logged periodically and exposed for tests."""
    input_frames_dropped: int = 0
    output_frames_dropped: int = 0


@dataclass
class AudioIO:
    """PortAudio I/O wrapper with bounded queues + level callback.

    Lifecycle:
        io = AudioIO(on_level=my_cb)
        io.start()        # opens streams; PortAudio threads start
        ...               # producer pushes via io.enqueue_output()
                          # consumer pops via io.get_input_chunk()
        io.stop()         # closes streams cleanly

    Threading model:
        - PortAudio runs callbacks on its own native threads. Both
          input and output callbacks are short and lock-free against
          everything except the bounded queues + counter atomicity.
        - The asyncio side reads input via ``get_input_chunk()`` (a
          ``queue.Queue.get`` with timeout — blocking-safe to call
          from a thread executor) and writes output via
          ``enqueue_output()`` (non-blocking; drop-oldest on overflow).
        - ``on_level`` is invoked from the input callback thread.
          Callers MUST treat it as untrusted-thread code: schedule
          asyncio work via ``loop.call_soon_threadsafe``, do not block.
    """

    input_device: int | str | None = None
    output_device: int | str | None = None
    on_level: Callable[[float], None] | None = None

    sample_rate: int = SAMPLE_RATE_HZ
    channels: int = CHANNELS

    # Phase 7.7c — test/CI flag. When True, ``start()`` skips opening
    # real PortAudio streams (no sounddevice import attempted). Queues
    # still exist; the input queue can be populated externally (the
    # E2E test injects PCM directly), and the output queue's contents
    # are silently discarded.
    headless: bool = False

    _input_queue: queue.Queue[bytes] = field(
        default_factory=lambda: queue.Queue(maxsize=_INPUT_QUEUE_MAX),
        init=False, repr=False,
    )
    _output_queue: queue.Queue[bytes] = field(
        default_factory=lambda: queue.Queue(maxsize=_OUTPUT_QUEUE_MAX),
        init=False, repr=False,
    )

    _input_stream: Any = field(default=None, init=False, repr=False)
    _output_stream: Any = field(default=None, init=False, repr=False)
    _started: bool = field(default=False, init=False, repr=False)
    _start_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False,
    )

    # V2-diag — proof PortAudio's output callback actually drained
    # at least one PCM block from the queue. If V1's first-decoded-
    # block line appears in the log but this one doesn't, blocks
    # reach AudioIO's output queue but PortAudio never pulls them
    # (output device wrong, output stream not started, callback dead).
    # Flips once per AudioIO lifetime; reset to False in :meth:`stop`
    # so the next session re-logs.
    _logged_first_pull: bool = field(default=False, init=False, repr=False)

    stats: AudioIOStats = field(default_factory=AudioIOStats)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Open the input and output streams. Idempotent.

        Phase 7.7c: in :attr:`headless` mode (test/CI), skip opening
        real PortAudio streams entirely. The queues remain available
        for external injection (the E2E test populates the input
        queue directly).
        """
        with self._start_lock:
            if self._started:
                return

            if self.headless:
                self._started = True
                logger.info(
                    "voice-audio: streams started (HEADLESS — "
                    "PortAudio bypassed; queues remain populatable)"
                )
                return

            sd = _lazy_import_sounddevice()

            self._input_stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                dtype=DTYPE,
                blocksize=BLOCK_FRAMES,
                device=self.input_device,
                callback=self._input_callback,
            )
            self._output_stream = sd.OutputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                dtype=DTYPE,
                blocksize=BLOCK_FRAMES,
                device=self.output_device,
                callback=self._output_callback,
            )
            self._input_stream.start()
            self._output_stream.start()
            self._started = True
            logger.info(
                "voice-audio: streams started "
                "(sr=%d, ch=%d, block=%d frames, in=%r, out=%r)",
                self.sample_rate, self.channels, BLOCK_FRAMES,
                self.input_device, self.output_device,
            )

    def stop(self) -> None:
        """Close both streams. Idempotent."""
        with self._start_lock:
            if not self._started:
                return
            for stream in (self._input_stream, self._output_stream):
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        logger.exception("voice-audio: stream close failed")
            self._input_stream = None
            self._output_stream = None
            self._started = False
            # V2-diag — re-arm the first-pull log so the next session
            # gets its own proof-of-pull line.
            self._logged_first_pull = False
            logger.info("voice-audio: streams stopped")

    @property
    def started(self) -> bool:
        return self._started

    # ------------------------------------------------------------------
    # Producer/consumer interface (called from the asyncio side)
    # ------------------------------------------------------------------

    def get_input_chunk(self, timeout: float = 0.1) -> bytes | None:
        """Pull one PCM chunk from the mic queue. Returns ``None`` on
        timeout — caller decides whether to retry. Safe to call from a
        thread executor wrapping a blocking read."""
        try:
            return self._input_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def enqueue_output(self, pcm: bytes) -> None:
        """Push one PCM chunk to the playback queue. Drop-oldest on
        overflow with counter increment. Never blocks."""
        try:
            self._output_queue.put_nowait(pcm)
        except queue.Full:
            try:
                self._output_queue.get_nowait()
            except queue.Empty:
                pass
            self.stats.output_frames_dropped += 1
            try:
                self._output_queue.put_nowait(pcm)
            except queue.Full:
                # Another producer raced and re-filled it; drop and
                # log. Backpressure observability matters more than
                # the individual sample.
                self.stats.output_frames_dropped += 1

    # ------------------------------------------------------------------
    # PortAudio callbacks (run on PortAudio's threads — keep fast)
    # ------------------------------------------------------------------

    def _input_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: Any,
        status: Any,
    ) -> None:
        if status:
            # status carries CallbackFlags — log but don't crash.
            logger.warning("voice-audio: input status=%s", status)

        # RMS + normalise to 0–1 for the level callback.
        if self.on_level is not None:
            try:
                # indata is int16; cast to float for square-sum.
                squared = indata.astype(np.float32, copy=False) ** 2
                rms = float(np.sqrt(squared.mean()))
                level = min(1.0, rms / _INT16_FULL_SCALE)
                self.on_level(level)
            except Exception:
                # The level callback is user-supplied; isolate it.
                logger.exception("voice-audio: on_level callback raised")

        # Push raw PCM bytes to the input queue.
        try:
            self._input_queue.put_nowait(indata.tobytes())
        except queue.Full:
            try:
                self._input_queue.get_nowait()
            except queue.Empty:
                pass
            self.stats.input_frames_dropped += 1
            try:
                self._input_queue.put_nowait(indata.tobytes())
            except queue.Full:
                self.stats.input_frames_dropped += 1

    def _output_callback(
        self,
        outdata: np.ndarray,
        frames: int,
        time_info: Any,
        status: Any,
    ) -> None:
        if status:
            logger.warning("voice-audio: output status=%s", status)

        # Pull from the output queue; pad with silence if empty.
        try:
            pcm = self._output_queue.get_nowait()
            # V2-diag — first non-empty pull. Runs on PortAudio's
            # native thread; simple bool flip + a single logger call
            # is safe under the GIL.
            if not self._logged_first_pull:
                self._logged_first_pull = True
                logger.info(
                    "voice-audio: output queue first non-empty pull "
                    "(block_bytes=%d, queue_depth_after=%d)",
                    len(pcm), self._output_queue.qsize(),
                )
            arr = np.frombuffer(pcm, dtype=DTYPE)
            # Length must match `frames`; if mismatched, pad or trim.
            if arr.size >= frames:
                outdata[:] = arr[:frames].reshape(outdata.shape)
            else:
                outdata[:arr.size] = arr.reshape((arr.size, 1))[:arr.size]
                outdata[arr.size:] = 0
        except queue.Empty:
            outdata.fill(0)


# ---------------------------------------------------------------------------
# Phase 7.7c — WAV loader for test PCM injection
# ---------------------------------------------------------------------------


def load_pcm_for_injection(wav_path: str) -> bytes:
    """Load a WAV file and resample to 24 kHz mono int16 raw bytes.

    Used by the ``--inject-pcm`` CLI flag and the E2E test fixture
    loader. Handles common consumer-recording formats (44.1 kHz
    stereo 16-bit, 48 kHz stereo, mono variants) by:

    1. Reading the WAV header to detect sample rate + channels.
    2. Downmixing to mono if necessary (channel-axis mean).
    3. Resampling to :data:`SAMPLE_RATE_HZ` (24 kHz) via
       ``scipy.signal.resample_poly`` — clean polyphase resampling.
    4. Re-casting to int16 and returning the raw PCM bytes.

    Args:
        wav_path: Path to the input WAV file.

    Returns:
        Raw PCM bytes in 24 kHz mono int16 — what the audio service
        and Unmute expect on the wire.
    """
    import wave

    from scipy.signal import resample_poly  # type: ignore[import-untyped]

    with wave.open(wav_path, "rb") as wf:
        n_channels = wf.getnchannels()
        sample_rate = wf.getframerate()
        sample_width = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sample_width != 2:
        raise ValueError(
            f"voice-audio: --inject-pcm expects 16-bit PCM; got "
            f"{sample_width * 8}-bit (file={wav_path})"
        )

    samples = np.frombuffer(raw, dtype=np.int16)

    if n_channels > 1:
        samples = samples.reshape(-1, n_channels)
        # Downmix to mono via mean — safer than picking channel 0.
        mono = samples.mean(axis=1).astype(np.int16)
    else:
        mono = samples

    if sample_rate != SAMPLE_RATE_HZ:
        # Polyphase resample preserves shape better than simple
        # decimation; up/down factors must be ints, so we use a
        # GCD-reduced fraction.
        from math import gcd
        common = gcd(sample_rate, SAMPLE_RATE_HZ)
        up = SAMPLE_RATE_HZ // common
        down = sample_rate // common
        resampled = resample_poly(mono.astype(np.float32), up, down)
        # Clip to int16 range, then cast.
        resampled = np.clip(resampled, -32768, 32767).astype(np.int16)
    else:
        resampled = mono

    return resampled.tobytes()
