"""Agora voice integration — STT, TTS, and audio I/O."""

from __future__ import annotations

import re

# Regex: match <voice_summary>...</voice_summary> with optional whitespace
_VOICE_SUMMARY_RE = re.compile(
    r'\s*<voice_summary>\s*(.*?)\s*</voice_summary>\s*',
    re.DOTALL,
)

# Threshold: responses under this word count are spoken directly
SHORT_RESPONSE_THRESHOLD = 60

# Max words for auto-generated fallback summary
_FALLBACK_MAX_WORDS = 40


def _extract_fallback_summary(text: str) -> str:
    """Extract first 1-2 sentences as a fallback spoken summary.

    Used when the agent doesn't produce a <voice_summary> tag but TTS
    is active. Better than silence — gives the user *something* to hear
    while they read the full response on screen.
    """
    # Split on sentence-ending punctuation followed by whitespace
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())

    # Take first sentence, add second if still under word limit
    fallback = sentences[0] if sentences else text[:200]
    if len(sentences) > 1:
        combined = f"{sentences[0]} {sentences[1]}"
        if len(combined.split()) <= _FALLBACK_MAX_WORDS:
            fallback = combined

    # Trim to word limit as safety net
    words = fallback.split()
    if len(words) > _FALLBACK_MAX_WORDS:
        fallback = " ".join(words[:_FALLBACK_MAX_WORDS]) + "…"

    return fallback


def parse_voice_summary(text: str) -> tuple[str, str | None]:
    """Extract voice summary from agent response.

    Returns:
        Tuple of (display_text, voice_text):
        - display_text: Response with <voice_summary> tags stripped
        - voice_text: The summary to speak, or None if TTS is not active

    Priority:
    1. If <voice_summary> tag present → use that (best quality)
    2. If response is short (< SHORT_RESPONSE_THRESHOLD words) → speak all
    3. If response is long with no tag → extract first 1-2 sentences as
       fallback (better than silence)
    """
    match = _VOICE_SUMMARY_RE.search(text)

    if match:
        # Extract summary, strip tags from display
        summary = match.group(1).strip()
        display = _VOICE_SUMMARY_RE.sub('', text).strip()
        return display, summary if summary else None

    # No tag found — check if response is short enough to speak directly
    word_count = len(text.split())
    if word_count <= SHORT_RESPONSE_THRESHOLD:
        return text, text  # Speak the whole thing

    # Long response, no tag — fallback to first 1-2 sentences
    # This prevents dead silence when agents don't comply with voice mode
    return text, _extract_fallback_summary(text)
