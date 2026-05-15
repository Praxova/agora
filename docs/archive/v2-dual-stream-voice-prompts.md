# Dual-Stream Voice Output — Implementation Prompts

## Context

Read these files first to understand the current codebase:
- `/home/alton/projects/agora/docs/design/v2-dual-stream-voice.md` (feature design)
- `/home/alton/projects/agora/CLAUDE.md` (coding standards)

The feature adds "dual-stream" voice output: when TTS is enabled, agents produce
a full written response for the screen AND a brief spoken summary for TTS. The
spoken summary is 2-3 sentences (under 50 words) wrapped in `<voice_summary>` tags.

---

## Prompt 1: Voice Mode Flag + System Prompt Injection

### Goal
Add a `voice_mode` flag to the runtime and inject voice instructions into the
system prompt when active. This is the core plumbing that makes agents aware
they're being listened to.

### Files to Modify

**`src/agora/core/runtime.py`**

1. Add a `voice_mode: bool = False` parameter to `AgentRuntime.__init__()`.
   Store it as `self.voice_mode`.

2. Add a new method `_build_voice_instructions() -> str` that returns the voice
   instruction prompt block. The exact text:

```python
VOICE_MODE_INSTRUCTIONS = """
## Voice Mode Active

The human is listening via text-to-speech. You must include a spoken summary
in your response for the TTS system.

**Rules:**
- Write your full detailed response as normal (this goes to the screen)
- At the END of your response, add a `<voice_summary>` block
- The voice summary must be 2-3 sentences, under 50 words
- Speak as if handing someone a document — tell them what it is and what
  matters most, don't read it to them
- Be conversational, not robotic. This is speech, not text.
- If your response is very short (a yes/no, a single sentence, or under
  roughly 60 words), skip the voice_summary tag entirely — your full
  response will be spoken directly.

**Example format:**
Your detailed response text here...

<voice_summary>
Here's the deployment report. The main issue is the memory leak in the
worker pool — I've outlined three fixes on screen with trade-offs for each.
</voice_summary>
""".strip()
```

3. In `assemble_system_prompt()`, after the workspace injection and before the
   registry injection, add:

```python
# Inject voice mode instructions when TTS is active
if self.voice_mode:
    parts.append(VOICE_MODE_INSTRUCTIONS)
```

**`src/agora/ui/widgets/chat_widget.py`**

4. In `_on_tts_toggled()`, after setting `self._tts_enabled`, propagate the
   voice_mode to the runtime if it exists:

```python
if self._runtime:
    self._runtime.voice_mode = checked
```

5. In `_ensure_runtime()`, after the runtime is created, sync the voice_mode
   state:

```python
self._runtime.voice_mode = self._tts_enabled
```

### Testing

Add tests to `tests/unit/test_voice.py` (or create a new
`tests/unit/test_voice_dual_stream.py`):

- `test_voice_mode_flag_default_false` — runtime.voice_mode defaults to False
- `test_voice_mode_prompt_injection` — when voice_mode=True,
  `assemble_system_prompt()` output contains "Voice Mode Active"
- `test_voice_mode_prompt_absent` — when voice_mode=False, the voice
  instructions are NOT in the system prompt
- `test_voice_mode_prompt_position` — voice instructions appear AFTER the
  base system prompt and BEFORE the registry

### Verification
```bash
cd /home/alton/projects/agora
python -m pytest tests/unit/test_voice_dual_stream.py -v
```

---

## Prompt 2: Response Parser + TTS Routing

### Goal
Parse `<voice_summary>` tags from agent responses, route the summary to TTS,
and strip the tags from the displayed text.

### Files to Modify

**`src/agora/voice/__init__.py`** — Add the parser here as a utility:

1. Create a `parse_voice_summary(text: str) -> tuple[str, str | None]` function:

```python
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
```

**`src/agora/ui/widgets/chat_widget.py`**

2. Modify `_send_message()` — after streaming completes, use the parser before
   TTS. Replace the existing TTS block:

```python
# BEFORE (current code):
# Auto-TTS: speak the response if enabled
full_response = bubble.get_text()
if self._tts_enabled and full_response:
    asyncio.ensure_future(self._speak_response(full_response))

# AFTER (new code):
full_response = bubble.get_text()
if self._tts_enabled and full_response:
    from agora.voice import parse_voice_summary
    display_text, voice_text = parse_voice_summary(full_response)
    # Update the bubble to show cleaned text (tags stripped)
    if display_text != full_response:
        bubble.set_text(display_text)
    # Speak the summary (or short response)
    if voice_text:
        asyncio.ensure_future(self._speak_response(voice_text))
```

3. No changes to `_speak_response()` itself — it already takes text and sends
   it to Kokoro. The only difference is now it receives the summary instead
   of the full response.

### Testing

Add to `tests/unit/test_voice_dual_stream.py`:

- `test_parse_voice_summary_with_tag` — response with `<voice_summary>` tag
  returns stripped display text and the summary
- `test_parse_voice_summary_no_tag_short` — short response (< 60 words)
  returns full text as both display and voice
- `test_parse_voice_summary_no_tag_long` — long response returns full text
  as display and None as voice
- `test_parse_voice_summary_empty_tag` — `<voice_summary></voice_summary>`
  returns None voice text
- `test_parse_voice_summary_whitespace` — tags with extra whitespace are
  handled correctly
- `test_parse_voice_summary_tag_in_middle` — tag not at end still works
- `test_parse_voice_summary_multiple_tags` — only first tag pair is used
- `test_parse_voice_summary_no_closing_tag` — malformed tag is ignored,
  treated as no tag present

### Verification
```bash
cd /home/alton/projects/agora
python -m pytest tests/unit/test_voice_dual_stream.py -v
```

---

## Prompt 3: Integration Testing + Prompt Tuning

### Goal
End-to-end verification with real agents and prompt refinement based on actual
results. No major code changes — this is testing and tuning.

### Steps

1. **Manual integration test**: Start Agora GUI, enable TTS on an agent, ask
   a question that produces a long response. Verify:
   - Agent includes `<voice_summary>` tag in response
   - Screen shows full response WITHOUT the tags
   - TTS speaks only the summary
   - Summary is conversational and under ~20 seconds

2. **Short response test**: Ask a simple question ("What time is it?"). Verify:
   - Agent does NOT include `<voice_summary>` tag
   - TTS speaks the full (short) response directly

3. **Prompt tuning**: If agents produce summaries that are too long, too
   robotic, or miss the point, adjust the `VOICE_MODE_INSTRUCTIONS` text.
   Common adjustments:
   - Lower the word count target if summaries run long
   - Add more examples of good vs bad summaries
   - Emphasize "what matters most" over "what was covered"

4. **Multi-agent test**: Enable TTS on different agents (Engineering Manager,
   Programmer, Marketing Manager). Verify each agent produces appropriate
   summaries for their domain — a code review summary should differ in style
   from a marketing status update.

5. **Edge case verification**:
   - Agent response is ONLY code (no explanation) → should speak something like
     "Here's the code you asked for, it's on screen"
   - Agent uses tool calls → summary should cover the result, not the tool call
   - Agent response has markdown formatting → summary should be clean speech text

### Verification
```bash
# Run all dual-stream voice tests
cd /home/alton/projects/agora
python -m pytest tests/unit/test_voice_dual_stream.py -v

# Run full test suite to confirm no regressions
python -m pytest tests/ -v --timeout=30
```
