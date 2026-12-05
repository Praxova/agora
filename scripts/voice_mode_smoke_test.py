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

"""Phase 7.2 voice-mode prompt compliance smoke test.

Manually invokes three representative cloud agents with voice mode
active and reports how well each one complies with the three-tag
format. Used after editing VOICE_MODE_INSTRUCTIONS to confirm Claude
still emits well-shaped responses; not part of CI.

Usage
-----

    export ANTHROPIC_API_KEY=sk-ant-...
    ./.venv/bin/python scripts/voice_mode_smoke_test.py

Optional overrides::

    --prompt "..."            # alternative user prompt
    --max-tokens 600          # default 600
    --agent <agent_id>        # restrict to one agent (repeatable)

What the script does
--------------------

For each of:
  - agora-engineering-manager
  - agora-programmer
  - tool-proxy

it loads the agent's YAML config, builds the system prompt as
``config.system_prompt + "\\n\\n---\\n\\n" + VOICE_MODE_INSTRUCTIONS``,
calls the Anthropic Messages API directly (NOT through AgentRuntime,
so no DB / orchestrator setup is required), feeds the response
through :class:`StreamingVoiceParser`, and reports:

  - whether each of the three tags was emitted
  - the word count of each tag's content, flagging any over the
    25 / 20 / 50 limits from docs/phase7_voice_redesign.md §4
  - a one-line summary table across all three agents

A passing run means every agent emitted ``<voice_ack>`` and
``<voice_summary>`` within their respective word caps. ``<voice_progress>``
is optional and not required to fire on a short prompt.

Cost estimate
-------------

Three Claude Sonnet 4.5 calls × ~600 output tokens + ~1500 input
tokens each ≈ $0.05 - $0.08 USD per run at current pricing
(2026 list rate). Cheap enough to re-run freely while tuning the
prompt; still not for CI.

Not for CI
----------

This script makes real, billable Anthropic API calls. Do NOT wire
it into pytest or any automated pipeline. Run it manually when
you change VOICE_MODE_INSTRUCTIONS or want to verify a new model
release still complies.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass

import yaml

from agora.core.config import paths
from agora.core.runtime import VOICE_MODE_INSTRUCTIONS
from agora.voice.streaming import StreamingVoiceParser, VoiceStreamEvent

# Word limits per docs/phase7_voice_redesign.md §4.
ACK_LIMIT = 25
PROGRESS_LIMIT = 20
SUMMARY_LIMIT = 50

# Default agent ids to probe (operator-curated representative sample).
DEFAULT_AGENTS = (
    "agora-engineering-manager",
    "agora-programmer",
    "tool-proxy",
)

DEFAULT_PROMPT = (
    "In one paragraph, describe what you would do if I asked you to "
    "review a pull request."
)


@dataclass
class TagReport:
    """Per-tag compliance summary for a single agent's response."""
    present: bool
    word_count: int
    over_limit: bool
    content: str = ""

    @classmethod
    def from_events(
        cls,
        events: Iterable[VoiceStreamEvent],
        text_event: str,
        limit: int,
    ) -> TagReport:
        text = "".join(
            ev.content for ev in events if ev.type == text_event
        ).strip()
        lifecycle_open = text_event.replace("_text", "_open")
        present = any(ev.type == lifecycle_open for ev in events)
        words = len(text.split()) if text else 0
        return cls(
            present=present,
            word_count=words,
            over_limit=words > limit,
            content=text,
        )


@dataclass
class AgentReport:
    agent_id: str
    error: str | None
    ack: TagReport | None
    progress: TagReport | None
    summary: TagReport | None


# ---------------------------------------------------------------------------
# Agent loading
# ---------------------------------------------------------------------------


def _load_agent_yaml(agent_id: str) -> dict:
    path = paths.agents_config_dir / f"{agent_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(
            f"agent config not found: {path} — pass --agent <id> to "
            "restrict to agents that exist on this checkout"
        )
    with path.open() as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a YAML mapping")
    return data


# ---------------------------------------------------------------------------
# Anthropic call
# ---------------------------------------------------------------------------


def _call_anthropic(
    *,
    system_prompt: str,
    user_prompt: str,
    model: str,
    max_tokens: int,
    api_key: str,
) -> str:
    """One-shot Anthropic Messages API call. Returns assistant text."""
    # Import lazily so a missing optional dependency only fails when
    # the script is actually run, not at import time.
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    response = client.messages.create(
        model=model,
        system=system_prompt,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": user_prompt}],
    )
    parts = [block.text for block in response.content if block.type == "text"]
    return "".join(parts)


# ---------------------------------------------------------------------------
# Per-agent flow
# ---------------------------------------------------------------------------


def probe_agent(
    agent_id: str,
    *,
    user_prompt: str,
    max_tokens: int,
    api_key: str,
) -> AgentReport:
    try:
        cfg = _load_agent_yaml(agent_id)
    except (FileNotFoundError, ValueError) as exc:
        return AgentReport(agent_id, str(exc), None, None, None)

    base_prompt = cfg.get("system_prompt", "").strip()
    if not base_prompt:
        return AgentReport(
            agent_id,
            f"{agent_id}.yaml has no system_prompt — skipping",
            None, None, None,
        )

    # The runtime's assembly is "base prompt + ... + voice block";
    # we approximate that here without the full registry / workspace
    # injection (those don't affect tag compliance).
    system_prompt = base_prompt + "\n\n---\n\n" + VOICE_MODE_INSTRUCTIONS

    model = cfg.get("model", "claude-sonnet-4-5-20250929")

    try:
        text = _call_anthropic(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=model,
            max_tokens=max_tokens,
            api_key=api_key,
        )
    except Exception as exc:  # noqa: BLE001 — surface to operator
        return AgentReport(
            agent_id, f"Anthropic call failed: {exc}", None, None, None,
        )

    parser = StreamingVoiceParser()
    events = list(parser.feed(text)) + list(parser.finalize())

    return AgentReport(
        agent_id=agent_id,
        error=None,
        ack=TagReport.from_events(events, "ack_text", ACK_LIMIT),
        progress=TagReport.from_events(
            events, "progress_text", PROGRESS_LIMIT,
        ),
        summary=TagReport.from_events(
            events, "summary_text", SUMMARY_LIMIT,
        ),
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _flag(tag: TagReport | None, limit: int) -> str:
    if tag is None:
        return "—"
    if not tag.present:
        return "MISSING"
    marker = "!" if tag.over_limit else " "
    return f"{tag.word_count:>3}/{limit}{marker}"


def render_table(reports: list[AgentReport]) -> str:
    lines = []
    lines.append("=" * 76)
    lines.append(
        f"{'Agent':<32}  "
        f"{'ack':>9}  {'progress':>9}  {'summary':>9}  status"
    )
    lines.append("-" * 76)
    for r in reports:
        if r.error:
            lines.append(
                f"{r.agent_id:<32}  {'—':>9}  {'—':>9}  {'—':>9}  "
                f"ERROR: {r.error}"
            )
            continue
        status_bits = []
        if r.ack and not r.ack.present:
            status_bits.append("no ack")
        if r.summary and not r.summary.present:
            status_bits.append("no summary")
        if r.ack and r.ack.over_limit:
            status_bits.append("ack over")
        if r.progress and r.progress.over_limit:
            status_bits.append("progress over")
        if r.summary and r.summary.over_limit:
            status_bits.append("summary over")
        status = ", ".join(status_bits) if status_bits else "ok"
        lines.append(
            f"{r.agent_id:<32}  "
            f"{_flag(r.ack, ACK_LIMIT):>9}  "
            f"{_flag(r.progress, PROGRESS_LIMIT):>9}  "
            f"{_flag(r.summary, SUMMARY_LIMIT):>9}  {status}"
        )
    lines.append("=" * 76)
    lines.append(
        "Legend: <words>/<limit>; '!' = over limit; '—' = no data; "
        "'MISSING' = tag absent"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Phase 7.2 voice-mode smoke test — probe three agents "
            "with voice_mode=True and report tag compliance."
        ),
    )
    parser.add_argument(
        "--prompt", default=DEFAULT_PROMPT,
        help="user prompt sent to each agent (default: PR review prompt)",
    )
    parser.add_argument(
        "--max-tokens", type=int, default=600,
        help="cap on Anthropic max_tokens per response (default: 600)",
    )
    parser.add_argument(
        "--agent", action="append", default=None,
        help=(
            "restrict to one or more agent ids (repeatable). "
            f"defaults: {', '.join(DEFAULT_AGENTS)}"
        ),
    )
    args = parser.parse_args(argv)

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print(
            "ERROR: ANTHROPIC_API_KEY not set. This script makes real "
            "billable Anthropic API calls.",
            file=sys.stderr,
        )
        return 2

    agents = args.agent or list(DEFAULT_AGENTS)

    reports: list[AgentReport] = []
    for agent_id in agents:
        print(f"[probe] {agent_id} ...", file=sys.stderr)
        report = probe_agent(
            agent_id,
            user_prompt=args.prompt,
            max_tokens=args.max_tokens,
            api_key=api_key,
        )
        reports.append(report)

    print()
    print(render_table(reports))

    # Non-zero exit when any required tag was missing or over limit,
    # so a human running this can chain it with `&& :` checks.
    any_failure = any(
        r.error is not None
        or (r.ack is not None
            and (not r.ack.present or r.ack.over_limit))
        or (r.summary is not None
            and (not r.summary.present or r.summary.over_limit))
        for r in reports
    )
    return 1 if any_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
