# Phase 7.1 — Voice Tag Parser Refactor

**Target session:** Claude Code
**Project:** Agora at `/home/alton/projects/agora/`
**Sub-phase:** 7.1 of the Phase 7 voice redesign
**Estimated effort:** 1 session

---

## Required reading (in order, before writing any code)

1. `docs/phase7_voice_redesign.md` — sections 4 (The Three Voice Tags), 5 (System Prompt Design), 6 (Streaming Pipeline), and the 7.1 entry in section 11. These contain all design decisions; do not deviate from them.
2. `src/agora/voice/__init__.py` — current parser implementation. You are extending it without breaking it.
3. `tests/unit/test_voice.py` — existing test patterns and assertions. Follow these conventions for any new tests.

After reading these three sources, confirm in your first response that you understand:
- The three tags and their routing rules
- The state machine for token-level parsing
- The backward compatibility requirement for `parse_voice_summary`

Then proceed with implementation.

---

## Goal

Add a streaming voice tag parser that handles three tags (`voice_ack`, `voice_progress`, `voice_summary`) emitted at token granularity by the agent runtime. Preserve the existing `parse_voice_summary(response)` function as a backward-compatible wrapper that internally uses the new streaming parser.

---

## Out of scope (do NOT touch these files)

- `src/agora/core/runtime.py` — runtime integration is sub-phase 7.3
- `src/agora/ui/widgets/chat_widget.py` — GUI consumer changes are sub-phase 7.3
- `src/agora/voice/tts_client.py` and `stt_client.py` — no changes required
- The system prompt `VOICE_MODE_INSTRUCTIONS` block — that is sub-phase 7.2
- Any voice shim work — that is sub-phase 7.4

The streaming parser is implementable as a pure module with no runtime, GUI, or LLM dependencies. Keep it that way.

---

## Deliverables

### 1. New file: `src/agora/voice/streaming.py`

**`VoiceStreamEvent` dataclass:**
- `type`: `Literal` of these exact strings:
  - `"display_text"` — content for the chat bubble, NOT for TTS
  - `"ack_open"`, `"ack_text"`, `"ack_close"` — voice_ack lifecycle
  - `"progress_open"`, `"progress_text"`, `"progress_close"` — voice_progress lifecycle
  - `"summary_open"`, `"summary_text"`, `"summary_close"` — voice_summary lifecycle
- `content: str = ""` — text payload (empty for `*_open` and `*_close` events)

**`StreamingVoiceParser` class:**
- `feed(token: str) -> Iterator[VoiceStreamEvent]` — consume one token, yield zero or more events
- `finalize() -> Iterator[VoiceStreamEvent]` — flush remaining buffer at end of stream
- Internal state enum with these states: `OUTSIDE`, `POTENTIAL_OPEN`, `IN_ACK`, `IN_PROGRESS`, `IN_SUMMARY`, `POTENTIAL_CLOSE`
- Word-boundary chunking: never emit partial words in `*_text` events. Buffer characters until whitespace is reached, then emit the complete word.

**Robustness requirements:**
- Mid-token tag splits — a single feed call might contain `<voi`; the next might contain `ce_ack>R`. The parser must handle this.
- False starts — `<not_a_real_tag>foo` should emit as display_text without losing characters.
- Literal `<` in content — the parser must not lose any characters when buffering for potential tag matching.
- Unclosed tag at end of stream — `finalize()` must emit any buffered content sensibly (recommend: treat unclosed tag content as if it had been closed at end-of-stream, emit `*_close` event).

### 2. Modified file: `src/agora/voice/__init__.py`

`parse_voice_summary(response: str) -> Tuple[str, str | None]` continues to exist with the same signature and behavior. Reimplement it internally:

```python
def parse_voice_summary(response: str) -> Tuple[str, str | None]:
    parser = StreamingVoiceParser()
    events = list(parser.feed(response)) + list(parser.finalize())
    # Reconstruct (display_text, voice_text) from events
    ...
```

The output for any input must be byte-identical to the current implementation. The existing `_FALLBACK_MAX_WORDS = 40` short-response and fallback-extraction behavior must be preserved.

### 3. New test file: `tests/unit/test_voice_streaming.py`

Minimum 15 distinct test cases covering:

- Single complete `voice_ack` tag, single complete `voice_progress` tag, single complete `voice_summary` tag (3 cases)
- Composite response with all three tags in sequence (1 case)
- Multiple `voice_progress` tags in one response (1 case)
- No tag at all — pure display_text emission (1 case)
- Mid-token tag boundary — feed the response one character at a time and verify identical output to feeding the whole string (1 case)
- Mid-token tag boundary — feed in chunks of 2 and 3 characters (1 case)
- Malformed tag, no closing — verify graceful finalize behavior (1 case)
- False start — `<not_a_tag>foo` emits as display_text (1 case)
- Literal `<` in display content (e.g., `x < y`) — must not lose the character (1 case)
- Empty input (1 case)
- Word-boundary chunking — feed `voice_ack` content character-by-character and verify `ack_text` events break on whitespace (1 case)
- Nested tag (e.g., `<voice_ack>foo<voice_summary>bar</voice_summary>baz</voice_ack>`) — define and document expected behavior; recommend treating nested as literal text (1 case)
- Multiple tag types interleaved with display content (1 case)

Use parameterized tests where it improves readability.

### 4. Unchanged: `tests/unit/test_voice.py`

All existing tests must continue to pass without modification. This is the backward-compatibility guarantee.

---

## Implementation notes

- Use `dataclasses.dataclass(frozen=True)` for `VoiceStreamEvent`.
- Use `enum.Enum` for parser states. Do not use string constants — they are error-prone for state machines.
- Implement the state machine as a method that dispatches on `self.state`. Prefer readability over cleverness.
- The character buffer for "potentially in a tag" should be small (max ~20 chars — long enough for `<voice_progress>` plus safety margin). If the buffer grows beyond this without resolving to a known tag, flush as display_text.
- Use `typing.Iterator` from `typing` (not `collections.abc`) for compatibility with the existing codebase.

---

## Working environment

- Python 3.11+, virtualenv at `.venv/`
- Run targeted tests: `.venv/bin/python -m pytest tests/unit/test_voice_streaming.py tests/unit/test_voice.py -x -q --tb=short`
- After targeted tests pass, run full unit suite: `.venv/bin/python -m pytest tests/unit/ -q --tb=no`
- Lint: `.venv/bin/ruff check src/agora/voice/ tests/unit/test_voice_streaming.py`
- Type check: `.venv/bin/mypy src/agora/voice/`

---

## Definition of done

- All deliverables in place
- All targeted tests pass (`-x` exits cleanly)
- Full unit suite shows no regressions
- ruff and mypy report no errors on modified files
- Brief end-of-session report covering:
  - Files created and modified (with line counts)
  - Test count added
  - Any deviations from this prompt or open questions
  - Any cleanup flags accumulated for the cleanup section in `phase7_voice_redesign.md`

---

*Prompt drafted by the Agora Engineering Manager session, 2026-05-08.*
