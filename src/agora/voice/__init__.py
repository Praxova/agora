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


def parse_voice_summary(text: str) -> tuple[str, str | None]:
    """Extract voice summary from agent response.

    Returns:
        Tuple of (display_text, voice_text):
        - display_text: Response with <voice_summary> tags stripped
        - voice_text: The summary to speak, or None if no summary needed

    If the response contains a <voice_summary> tag, the summary is extracted
    and the tag is stripped from the display text.

    If NO tag is present and the response is short (< SHORT_RESPONSE_THRESHOLD
    words), the full text is returned as the voice_text (speak it all).

    If NO tag is present and the response is long, voice_text is None
    (don't speak anything — let the user read).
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

    return text, None  # Too long, don't speak
