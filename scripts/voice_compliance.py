#!/usr/bin/env python3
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

"""Voice-tag compliance harness for Phase 7.7c.

Drives the **shim directly** with scripted prompts (skipping the STT
path, which would inject transcription noise into the compliance
signal) and measures voice-tag emission rates + length compliance
across multiple agents.

Per the 7.7c prompt's locked decisions:

- **3 agents × 5 prompts** — 15 runs total.
- Agents: ``agora-engineering-manager``, ``agora-programmer``,
  ``tool-proxy`` (representative spread of voice + tool patterns).
- Prompts: 2 single-turn (no tool calls), 2 multi-turn (one tool
  call each), 1 multi-turn (>= 3 tool calls — exercises
  ``voice_progress``).
- Metrics per run: ack present, summary present (when full response
  >= 60 words), progress count, ack word-count, summary word-count.
- Output: a JSON report under ``tests/integration/reports/`` AND a
  short summary table on stdout. The full table goes into
  ``docs/VOICE_TUNING.md``.

Usage:

    # Stack must be up: Postgres, shim, Unmute Docker stack.
    # AGORA_VOICE_SHIM_API_KEY must be set (the same key Unmute uses).
    python scripts/voice_compliance.py

    # Or with a custom shim URL:
    SHIM_URL=http://localhost:8002 python scripts/voice_compliance.py

The harness EXITS NONZERO if compliance for a mandatory tag (ack on
any run, summary on any qualifying run) falls below 90%. This is the
``stop-and-discuss`` trigger from the 7.7c prompt — the operator
sees a clear failure and brings the data back for discussion before
shipping tuning fixes.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

_SHIM_URL = os.environ.get("SHIM_URL", "http://localhost:8002")
_SHIM_KEY = os.environ.get("AGORA_VOICE_SHIM_API_KEY", "")

# Agents chosen per the 7.7c locked decision (representative spread).
_AGENTS = [
    "agora-engineering-manager",
    "agora-programmer",
    "tool-proxy",
]

# Prompt mix per locked decision — single-turn, single-tool,
# multi-tool. We can't FORCE the agent into a multi-tool path; we
# ask questions likely to trigger one. The compliance harness just
# observes what the agent actually does.
_PROMPTS = [
    # 2 single-turn (no tool calls expected)
    "Say hello.",
    "What is two plus two?",
    # 2 multi-turn (one tool call each expected)
    "What's in your workspace?",
    "Run a quick health check and report back.",
    # 1 multi-turn (≥ 3 tool calls likely)
    "Look at the latest bus messages, check workspace files, "
    "and summarise what the team is currently doing.",
]

# Locked from §4 of the design doc.
_ACK_TARGET_WORDS = 25
_PROGRESS_TARGET_WORDS = 20
_SUMMARY_TARGET_WORDS = 50
_SUMMARY_REQUIRED_WHEN_GE_WORDS = 60

# Stop-and-discuss threshold per the 7.7c prompt.
_COMPLIANCE_FLOOR = 0.90

_REPORTS_DIR = (
    Path(__file__).resolve().parent.parent / "tests" / "integration" / "reports"
)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    agent: str
    prompt: str
    full_text: str
    ack_text: str | None
    progress_texts: list[str] = field(default_factory=list)
    summary_text: str | None = None
    total_words: int = 0
    ack_words: int = 0
    summary_words: int = 0

    @property
    def ack_present(self) -> bool:
        return self.ack_text is not None

    @property
    def summary_required(self) -> bool:
        return self.total_words >= _SUMMARY_REQUIRED_WHEN_GE_WORDS

    @property
    def summary_present_when_required(self) -> bool:
        if not self.summary_required:
            return True  # not required, can't fail
        return self.summary_text is not None

    @property
    def ack_within_limit(self) -> bool:
        if not self.ack_present:
            return False
        return self.ack_words <= _ACK_TARGET_WORDS

    @property
    def summary_within_limit(self) -> bool:
        if self.summary_text is None:
            return True  # not present; length check N/A
        return self.summary_words <= _SUMMARY_TARGET_WORDS


# ---------------------------------------------------------------------------
# Shim driver
# ---------------------------------------------------------------------------


def _shim_chat(agent_id: str, prompt: str, *, timeout: float = 60.0) -> str:
    """Submit one prompt to the shim's /v1/chat/completions and
    return the concatenated text response. Streams via SSE."""
    headers = {
        "Content-Type": "application/json",
    }
    if _SHIM_KEY:
        headers["Authorization"] = f"Bearer {_SHIM_KEY}"

    payload = {
        "model": agent_id,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "extra_body": {"voice_mode": True},
    }

    out: list[str] = []
    with httpx.Client(timeout=timeout) as client:
        with client.stream(
            "POST",
            f"{_SHIM_URL}/v1/chat/completions",
            headers=headers,
            json=payload,
        ) as response:
            if response.status_code != 200:
                raise RuntimeError(
                    f"shim returned {response.status_code}: "
                    f"{response.read().decode('utf-8', 'replace')[:200]}"
                )
            for line in response.iter_lines():
                if not line:
                    continue
                if not line.startswith("data: "):
                    continue
                payload_str = line[len("data: "):].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload_str)
                except json.JSONDecodeError:
                    continue
                delta = (
                    chunk.get("choices", [{}])[0]
                    .get("delta", {})
                    .get("content", "")
                )
                if delta:
                    out.append(delta)

    return "".join(out)


# ---------------------------------------------------------------------------
# Voice-tag extraction
# ---------------------------------------------------------------------------


_ACK_PATTERN = re.compile(r"<voice_ack>(.*?)</voice_ack>", re.DOTALL)
_PROGRESS_PATTERN = re.compile(r"<voice_progress>(.*?)</voice_progress>", re.DOTALL)
_SUMMARY_PATTERN = re.compile(r"<voice_summary>(.*?)</voice_summary>", re.DOTALL)


def _strip_tags(text: str) -> str:
    text = _ACK_PATTERN.sub("", text)
    text = _PROGRESS_PATTERN.sub("", text)
    text = _SUMMARY_PATTERN.sub("", text)
    return text.strip()


def _wc(s: str) -> int:
    return len(s.split())


def _extract(text: str, agent: str, prompt: str) -> RunResult:
    ack_match = _ACK_PATTERN.search(text)
    progress_matches = _PROGRESS_PATTERN.findall(text)
    summary_match = _SUMMARY_PATTERN.search(text)
    ack_text = ack_match.group(1).strip() if ack_match else None
    summary_text = summary_match.group(1).strip() if summary_match else None

    return RunResult(
        agent=agent,
        prompt=prompt,
        full_text=text,
        ack_text=ack_text,
        progress_texts=[p.strip() for p in progress_matches],
        summary_text=summary_text,
        total_words=_wc(_strip_tags(text)) + (
            _wc(ack_text) if ack_text else 0
        ) + sum(_wc(p) for p in progress_matches) + (
            _wc(summary_text) if summary_text else 0
        ),
        ack_words=_wc(ack_text) if ack_text else 0,
        summary_words=_wc(summary_text) if summary_text else 0,
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    if not _SHIM_KEY:
        print(
            "WARNING: AGORA_VOICE_SHIM_API_KEY not set in env; the shim "
            "will reject the request with 401 unless it's been started "
            "without auth.",
            file=sys.stderr,
        )

    runs: list[RunResult] = []
    print(
        f"Running {len(_AGENTS)} agents × {len(_PROMPTS)} prompts "
        f"= {len(_AGENTS) * len(_PROMPTS)} runs against {_SHIM_URL}…"
    )
    start = time.monotonic()

    for agent in _AGENTS:
        for prompt in _PROMPTS:
            print(f"  [{agent}]  {prompt[:60]!r}…")
            try:
                text = _shim_chat(agent, prompt)
            except Exception as exc:
                print(f"    ERROR: {exc}", file=sys.stderr)
                continue
            runs.append(_extract(text, agent, prompt))

    elapsed = time.monotonic() - start

    # ── Compliance summary ────────────────────────────────────────────
    n = len(runs)
    if n == 0:
        print("\nNo successful runs. Cannot compute compliance.")
        return 2

    ack_rate = sum(r.ack_present for r in runs) / n
    summary_rate = sum(r.summary_present_when_required for r in runs) / n
    ack_len_rate = sum(r.ack_within_limit for r in runs if r.ack_present) / max(
        1, sum(r.ack_present for r in runs)
    )
    summary_len_rate = sum(r.summary_within_limit for r in runs if r.summary_text) / max(
        1, sum(1 for r in runs if r.summary_text)
    )
    progress_runs = sum(1 for r in runs if r.progress_texts)

    print("\n══════ Voice-tag compliance ══════")
    print(f"Runs              : {n}")
    print(f"Wall time         : {elapsed:.1f}s")
    print(f"voice_ack present : {ack_rate:.0%}  (target ≥ {_COMPLIANCE_FLOOR:.0%})")
    print(f"voice_summary OK  : {summary_rate:.0%}  (target ≥ {_COMPLIANCE_FLOOR:.0%})")
    print(f"voice_progress on : {progress_runs}/{n} runs")
    print(f"ack ≤ 25 words    : {ack_len_rate:.0%}")
    print(f"summary ≤ 50 words: {summary_len_rate:.0%}")

    # ── Per-agent breakdown ───────────────────────────────────────────
    print("\nPer-agent breakdown:")
    print(f"  {'agent':40} {'ack':>5} {'sum':>5} {'progress':>9}")
    per_agent: dict[str, dict] = {}
    for agent in _AGENTS:
        agent_runs = [r for r in runs if r.agent == agent]
        if not agent_runs:
            continue
        a_rate = sum(r.ack_present for r in agent_runs) / len(agent_runs)
        s_rate = sum(r.summary_present_when_required for r in agent_runs) / len(agent_runs)
        p_count = sum(1 for r in agent_runs if r.progress_texts)
        per_agent[agent] = {
            "ack_rate": a_rate,
            "summary_rate": s_rate,
            "progress_runs": p_count,
            "total_runs": len(agent_runs),
        }
        print(
            f"  {agent:40} {a_rate:>4.0%}  {s_rate:>4.0%}  "
            f"{p_count}/{len(agent_runs):>4}"
        )

    # ── Write report ──────────────────────────────────────────────────
    _REPORTS_DIR.mkdir(exist_ok=True, parents=True)
    report = {
        "agents": _AGENTS,
        "prompts": _PROMPTS,
        "runs": [asdict(r) for r in runs],
        "summary": {
            "ack_rate": ack_rate,
            "summary_rate": summary_rate,
            "ack_within_limit_rate": ack_len_rate,
            "summary_within_limit_rate": summary_len_rate,
            "progress_runs": progress_runs,
            "wall_time_s": elapsed,
        },
        "per_agent": per_agent,
        "thresholds": {
            "compliance_floor": _COMPLIANCE_FLOOR,
            "ack_max_words": _ACK_TARGET_WORDS,
            "summary_max_words": _SUMMARY_TARGET_WORDS,
            "summary_required_when_ge_words": _SUMMARY_REQUIRED_WHEN_GE_WORDS,
        },
    }
    path = _REPORTS_DIR / "voice_compliance.json"
    path.write_text(json.dumps(report, indent=2))
    print(f"\nReport → {path}")

    # ── Stop-and-discuss trigger ──────────────────────────────────────
    if ack_rate < _COMPLIANCE_FLOOR or summary_rate < _COMPLIANCE_FLOOR:
        print(
            f"\n[STOP-AND-DISCUSS] Compliance below {_COMPLIANCE_FLOOR:.0%} "
            "floor — bring the report back for review before drafting "
            "tuning fixes (per 7.7c prompt).",
            file=sys.stderr,
        )
        return 1
    print("\n[OK] Compliance above threshold.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
