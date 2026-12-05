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

"""Result Consolidator — autoDream-inspired output validation.

Applies a consolidation step between local LLM task completion and
bus delivery. Instead of injecting raw local LLM output directly
into the requesting agent's context, the consolidator:

1. Validates the output addresses the original prompt
2. Produces a structured summary with confidence assessment
3. Flags low-quality or incoherent results
4. Enriches metadata for the receiving agent's decision-making

Design principles (from Claude Code autoDream analysis):
- Run consolidation SEPARATE from the active agent context
- Treat local LLM output as a "hint" that must be verified
- Write-after-confirm: only deliver validated results
- Keep output concise — the receiving agent gets a summary,
  not the full raw dump (unless requested)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum

import httpx

from agora.core.config import (
    LOCAL_TASK_DEFAULT_MODEL,
    LOCAL_TASK_OLLAMA_ENDPOINT,
)

logger = logging.getLogger(__name__)


class ConsolidationQuality(StrEnum):
    """Quality assessment of the consolidated result."""
    HIGH = "high"          # Clear, addresses prompt, coherent
    MEDIUM = "medium"      # Partially addresses prompt or minor issues
    LOW = "low"            # Weak relevance or coherence problems
    FAILED = "failed"      # Consolidation itself failed; raw output used


@dataclass
class ConsolidatedResult:
    """Output of the consolidation pipeline."""
    summary: str                          # Consolidated text for delivery
    raw_output: str                       # Original local LLM output (preserved)
    quality: ConsolidationQuality = ConsolidationQuality.HIGH
    confidence: float = 0.0               # 0.0–1.0 self-assessed confidence
    warnings: list[str] = field(default_factory=list)
    was_truncated: bool = False           # True if raw output was too long
    consolidation_model: str = ""         # Which model did consolidation


# Maximum raw output length before truncation for consolidation
_MAX_RAW_FOR_CONSOLIDATION = 8000  # chars — keeps consolidation prompt small
_MIN_RAW_LENGTH = 10               # Below this, output is likely garbage

CONSOLIDATION_PROMPT = """You are a result validator. You receive:
1. The ORIGINAL TASK that was delegated
2. The RAW OUTPUT from a local LLM

Your job is to produce a CONSOLIDATED RESULT. Follow these rules:

- Determine if the raw output actually addresses the original task
- Extract the key findings, answer, or deliverable
- Assess your confidence that the output is correct and useful
- Note any caveats, gaps, or quality issues

Respond in EXACTLY this format (no markdown fences, no extra text):

QUALITY: high|medium|low
CONFIDENCE: 0.0-1.0
SUMMARY:
<your consolidated summary here — concise, actionable, ready for
the requesting agent to use directly>
WARNINGS:
<any caveats, one per line, or "none">

Rules:
- If the raw output is gibberish, off-topic, or empty: QUALITY: low, CONFIDENCE: 0.0
- If it partially answers: QUALITY: medium
- If it fully and correctly answers: QUALITY: high
- Keep SUMMARY under 500 words — be concise
- Do NOT add information that isn't in the raw output
- Do NOT hallucinate or speculate beyond what the output says"""


class ResultConsolidator:
    """Validates and consolidates local LLM output before delivery.

    Uses the local LLM itself for consolidation (cheap — no cloud
    API cost). Falls back to raw output with warnings if consolidation
    fails, ensuring delivery is never blocked.
    """

    def __init__(
        self,
        model: str = LOCAL_TASK_DEFAULT_MODEL,
        endpoint: str = LOCAL_TASK_OLLAMA_ENDPOINT,
        enabled: bool = True,
    ):
        self.model = model
        self.endpoint = endpoint
        self.enabled = enabled

    async def consolidate(
        self,
        original_prompt: str,
        raw_output: str,
        task_type: str = "general",
    ) -> ConsolidatedResult:
        """Run the consolidation pipeline on raw local LLM output.

        Returns a ConsolidatedResult with summary, quality, and metadata.
        Falls back to raw output if consolidation fails.
        """
        # --- Pre-flight checks (no LLM needed) ---
        if not self.enabled:
            return ConsolidatedResult(
                summary=raw_output,
                raw_output=raw_output,
                quality=ConsolidationQuality.HIGH,
                confidence=1.0,
                warnings=["consolidation_disabled"],
            )

        preflight = self._preflight_check(raw_output)
        if preflight is not None:
            return preflight

        # --- Truncate if needed ---
        was_truncated = False
        consolidation_input = raw_output
        if len(raw_output) > _MAX_RAW_FOR_CONSOLIDATION:
            consolidation_input = raw_output[:_MAX_RAW_FOR_CONSOLIDATION] + "\n\n[... truncated]"
            was_truncated = True

        # --- Call local LLM for consolidation ---
        prompt = (
            f"{CONSOLIDATION_PROMPT}\n\n"
            f"---\n\n"
            f"ORIGINAL TASK ({task_type}):\n{original_prompt}\n\n"
            f"---\n\n"
            f"RAW OUTPUT:\n{consolidation_input}"
        )

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{self.endpoint}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "stream": False,
                    },
                )
                resp.raise_for_status()
                llm_response = resp.json().get("response", "")

            return self._parse_consolidation(
                llm_response, raw_output, was_truncated,
            )
        except Exception as exc:
            logger.warning(
                "Consolidation failed (%s), falling back to raw output",
                exc,
            )
            return ConsolidatedResult(
                summary=raw_output,
                raw_output=raw_output,
                quality=ConsolidationQuality.FAILED,
                confidence=0.0,
                warnings=[f"consolidation_error: {exc}"],
                was_truncated=was_truncated,
            )

    def _preflight_check(self, raw_output: str) -> ConsolidatedResult | None:
        """Quick checks that don't need an LLM call.

        Returns a ConsolidatedResult if the output fails preflight,
        or None if it should proceed to full consolidation.
        """
        stripped = raw_output.strip()

        if not stripped:
            return ConsolidatedResult(
                summary="[Local LLM returned empty output]",
                raw_output=raw_output,
                quality=ConsolidationQuality.LOW,
                confidence=0.0,
                warnings=["empty_output"],
            )

        if len(stripped) < _MIN_RAW_LENGTH:
            return ConsolidatedResult(
                summary=f"[Local LLM output too short: '{stripped}']",
                raw_output=raw_output,
                quality=ConsolidationQuality.LOW,
                confidence=0.1,
                warnings=["output_too_short"],
            )

        return None  # Proceed to full consolidation

    def _parse_consolidation(
        self,
        llm_response: str,
        raw_output: str,
        was_truncated: bool,
    ) -> ConsolidatedResult:
        """Parse the structured consolidation response from the local LLM.

        Expected format:
            QUALITY: high|medium|low
            CONFIDENCE: 0.0-1.0
            SUMMARY:
            <text>
            WARNINGS:
            <text or "none">

        Falls back gracefully if parsing fails.
        """
        quality = ConsolidationQuality.MEDIUM
        confidence = 0.5
        summary = ""
        warnings: list[str] = []

        lines = llm_response.strip().splitlines()
        section = None  # Track which section we're in

        for line in lines:
            line_stripped = line.strip()
            upper = line_stripped.upper()

            if upper.startswith("QUALITY:"):
                val = line_stripped.split(":", 1)[1].strip().lower()
                if val in ("high", "medium", "low"):
                    quality = ConsolidationQuality(val)
            elif upper.startswith("CONFIDENCE:"):
                try:
                    confidence = float(line_stripped.split(":", 1)[1].strip())
                    confidence = max(0.0, min(1.0, confidence))
                except ValueError:
                    pass
            elif upper.startswith("SUMMARY:"):
                section = "summary"
                # Check if there's inline content after "SUMMARY:"
                rest = line_stripped.split(":", 1)[1].strip()
                if rest:
                    summary = rest
            elif upper.startswith("WARNINGS:"):
                section = "warnings"
                rest = line_stripped.split(":", 1)[1].strip()
                if rest and rest.lower() != "none":
                    warnings.append(rest)
            elif section == "summary":
                summary += ("\n" + line_stripped) if summary else line_stripped
            elif section == "warnings":
                if line_stripped and line_stripped.lower() != "none":
                    warnings.append(line_stripped)

        # Fallback: if parsing produced no summary, use raw output
        if not summary.strip():
            logger.debug("Consolidation produced no summary, using raw output")
            summary = raw_output
            warnings.append("consolidation_parse_empty")
            quality = ConsolidationQuality.FAILED

        if was_truncated:
            warnings.append("raw_output_truncated")

        return ConsolidatedResult(
            summary=summary.strip(),
            raw_output=raw_output,
            quality=quality,
            confidence=confidence,
            warnings=warnings,
            was_truncated=was_truncated,
            consolidation_model=self.model,
        )
