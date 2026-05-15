# V2 Feature: Dual-Stream Voice Output

## Problem Statement

When TTS is active, Agora (and every other voice-enabled AI product) reads the
full text response verbatim through the speaker. A 500-word technical explanation
that reads well on screen takes 3-4 minutes to *listen to*, and is completely
unusable as speech. Humans don't communicate this way — they hand you a document
and give you a 15-second verbal summary of what it says.

## Solution: The "Hand Them the Document" Pattern

When voice mode is active, agents produce **two streams** per response:

1. **Written stream** — Full detailed response rendered to the chat screen (the "document")
2. **Spoken stream** — A 2-3 sentence conversational summary sent to TTS (the "handoff")

These are fundamentally different communication modes. The written content can be
long, structured, and reference-heavy. The spoken content must land in 10-20 seconds,
be conversational, and point the human to the screen for details.

## Architecture

### Data Flow

```
                        ┌─────────────────────┐
                        │   Agent Response     │
                        │                      │
                        │ Full text content... │
                        │ ...paragraphs...     │
                        │ ...code blocks...    │
                        │                      │
                        │ <voice_summary>      │
                        │ Brief spoken summary │
                        │ </voice_summary>     │
                        └──────────┬───────────┘
                                   │
                          ┌────────┴────────┐
                          │  Response Parser │
                          └────────┬────────┘
                                   │
                    ┌──────────────┼──────────────┐
                    │                              │
              ┌─────▼─────┐                 ┌──────▼──────┐
              │  Screen    │                │  Kokoro TTS │
              │  (full     │                │  (summary   │
              │  text,     │                │  only, <50  │
              │  tag       │                │  words)     │
              │  stripped) │                │             │
              └────────────┘                └─────────────┘
```

### Component Changes

**1. AgentConfig / Session State** — `voice_mode: bool` flag
- Propagated from ChatWidget → Runtime when TTS toggle is active
- Runtime uses it to decide whether to inject voice instructions into system prompt

**2. Runtime — `assemble_system_prompt()`** — Voice mode instruction injection
- When `voice_mode=True`, append a voice instruction block to the system prompt
- Instructions tell the agent to include `<voice_summary>` tags
- Calibrated for 30-50 words (~10-20 seconds of speech)

**3. ChatWidget — Response parser** — Extract and route voice summary
- After streaming completes, scan response for `<voice_summary>` tags
- Send only the summary content to Kokoro TTS
- Strip the `<voice_summary>` tags from the displayed text
- If response is short enough (< ~60 words), skip summary — full text IS the summary

**4. Existing TTS/audio pipeline** — No changes needed
- `TTSClient.synthesize()` already accepts arbitrary text
- `AudioPlayer.play_async()` already handles non-blocking playback
- Per-agent `voice` field in YAML already selects Kokoro voice

### Voice Instruction Prompt

The instruction block injected when voice mode is active:

```
## Voice Mode Active

The human is listening via text-to-speech. You must include a spoken summary
in your response for the TTS system.

**Rules:**
- Write your full detailed response as normal (this goes to the screen)
- At the END of your response, add a `<voice_summary>` block
- The voice summary must be 2-3 sentences, under 50 words
- Speak as if handing someone a document: "Here's the deployment plan.
  The key change is switching to blue-green deployments, which should
  eliminate downtime. Check the screen for the full rollback procedure."
- Be conversational, not robotic. This is speech, not text.
- If your response is very short (a yes/no, a single sentence), skip
  the voice_summary tag entirely — your full response IS the summary.

**Format:**
Your detailed response text here...

<voice_summary>
Your brief spoken summary here (under 50 words).
</voice_summary>
```

### Smart Summary Behavior

Not every response needs a separate summary:

| Response Type | Summary Behavior |
|---------------|------------------|
| Short answer (< ~60 words) | No `<voice_summary>` tag — speak full text |
| Code + explanation | Summarize the explanation, skip the code |
| Multi-topic response | Highlight the most important item |
| Error/warning | Speak the key issue and what to check |
| Status update | Speak the headline, details on screen |

### Edge Cases

- **Streaming**: The `<voice_summary>` tag arrives at the end of the response
  during streaming. TTS waits for stream completion before speaking. This is
  actually desirable — the user reads the streaming text while it arrives, then
  hears the verbal summary as a wrap-up.

- **Agent doesn't include the tag**: Fall back to current behavior (speak full
  text if short, or speak nothing and let the user read). Don't break if the
  agent forgets — degrade gracefully.

- **Tag in the middle of response**: Parser should handle this — extract content
  between first `<voice_summary>` and `</voice_summary>`, regardless of position.

## Implementation Phases

### Prompt 1: Voice Mode Plumbing (Core)
- Add `voice_mode` flag to runtime
- Build voice instruction prompt
- Inject into `assemble_system_prompt()` when active
- Wire ChatWidget TTS toggle → runtime voice_mode

### Prompt 2: Response Parser + TTS Routing
- Build `<voice_summary>` parser
- Route summary to TTS, strip tag from display
- Short-response detection (skip summary for brief answers)
- Graceful fallback when tag is missing

### Prompt 3: Polish + Testing
- Test with multiple agents and response types
- Tune the instruction prompt wording based on real results
- Add unit tests for parser, prompt assembly, flag propagation
- Handle edge cases (empty summary, malformed tags, etc.)
