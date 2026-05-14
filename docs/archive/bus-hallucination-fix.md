# Strengthened Inter-Agent Communication Rules

## What Changed and Why

The IT Agent EM hallucinated sending three bus messages — it wrote a convincing
narrative about delegating SSL tasks to DevOps, Programmer, and PM, but never
actually called the `send_bus_message` tool. The bus viewer confirmed no messages
were delivered.

### Root Causes
1. The instruction was a single paragraph buried deep in a very long system prompt
2. No concrete WRONG/RIGHT example to anchor the behavior
3. Four agents (all Programmers + Marketing Manager) were completely missing the instruction

### Fix Applied
Updated ALL 8 agent configs with a stronger, more visually prominent instruction
block that includes a concrete negative example and a self-check rule.

## The Updated Text

The following block replaces the old "Inter-Agent Communication Rules" section
in every agent's system prompt. Agents that use `send_bus_message` directly
(EMs, DevOps) get the first version. Agents that use `agora_send_bus_message`
via the agora-admin MCP (PM) get the variant with the correct tool name.

### Standard Version (for most agents)

```
## ⚠ Inter-Agent Communication Rules — CRITICAL

To send a message to another agent, you MUST invoke the `send_bus_message` tool.
Writing "I've sent a message to X" or "I'll send this to DevOps" WITHOUT a tool
call is a HALLUCINATION — the message will NOT be delivered.

✅ CORRECT: Call `send_bus_message` tool → then confirm what you sent
❌ WRONG: Write "All three task specs have been sent" without any tool calls

**Self-check before responding:** If your response describes sending messages,
verify that you actually called `send_bus_message` for EACH one. If you planned
to send 3 messages, there must be 3 tool calls. No exceptions.
```

### PM Variant (uses agora-admin MCP)

```
## ⚠ Inter-Agent Communication Rules — CRITICAL

To send a message to another agent, you MUST invoke the `agora_send_bus_message`
tool from the agora-admin MCP server. Writing "I've sent a message to X" or
"I'll notify the team" WITHOUT a tool call is a HALLUCINATION — the message
will NOT be delivered.

✅ CORRECT: Call `agora_send_bus_message` tool → then confirm what you sent
❌ WRONG: Write "I've notified all three EMs" without any tool calls

**Self-check before responding:** If your response describes sending messages,
verify that you actually called `agora_send_bus_message` for EACH one. If you
planned to send 3 messages, there must be 3 tool calls. No exceptions.
```
