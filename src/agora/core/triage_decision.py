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

"""Parser for tool-proxy triage decisions.

Lenient regex parse of the structured text format Phase 5 Prompts 3–4
define. Unparseable responses default to escalate with a low
confidence score so the event surfaces to the operator rather than
silently dropping.

Defense against cross-wired responses: the parser requires an
EVENT_ID line and the caller verifies it matches the event_id the
triage was requested for; a mismatch triggers the same default.

Expected on-wire format (exact labels, colon-space separator,
one field per line — extra text before/between/after labels is
tolerated):

    EVENT_ID: <event_id>
    DECISION: forward | forward_with_context | drop | escalate
    REASON: <one or two sentences>
    CONFIDENCE: high | medium | low
    CONTEXT: <required iff DECISION=forward_with_context; empty otherwise>

Limitation (v1): REASON and CONTEXT are single-line. The tool-proxy
system prompt already instructs "one or two sentences." Multi-line
support can be added later if operators report needing more than one
line of reasoning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class TriageDecisionType(StrEnum):
    FORWARD = "forward"
    FORWARD_WITH_CONTEXT = "forward_with_context"
    DROP = "drop"
    ESCALATE = "escalate"


class TriageConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass
class TriageDecision:
    event_id: str
    decision: TriageDecisionType
    reason: str
    confidence: TriageConfidence
    context: str = ""


_DECISION_VALUES = {d.value for d in TriageDecisionType}
_CONFIDENCE_VALUES = {c.value for c in TriageConfidence}


def _extract(label: str, content: str) -> str | None:
    """Pull a single-line value for a given label.

    Matches ``^LABEL:\\s*(.*)$`` (MULTILINE). Returns the stripped
    value or None if the label is absent.
    """
    pattern = re.compile(rf"^{re.escape(label)}:\s*(.*)$", re.MULTILINE)
    m = pattern.search(content)
    if m is None:
        return None
    return m.group(1).strip()


def _escalate_default(
    expected_event_id: str, reason: str,
) -> TriageDecision:
    return TriageDecision(
        event_id=expected_event_id,
        decision=TriageDecisionType.ESCALATE,
        reason=reason,
        confidence=TriageConfidence.LOW,
        context="",
    )


def parse_decision(
    content: str,
    *,
    expected_event_id: str,
) -> TriageDecision:
    """Parse decision content. Never raises.

    On any of: missing EVENT_ID, mismatched EVENT_ID, missing or
    unparseable DECISION, DECISION=forward_with_context with empty
    CONTEXT, returns an ESCALATE/LOW default with a specific diagnostic
    in ``reason``. The caller cannot tell a genuine escalate from a
    parse-failure escalate from this return value alone — the reason
    string carries that signal for humans reviewing the log.
    """
    if not content:
        return _escalate_default(
            expected_event_id, "unparseable triage response (empty content)",
        )

    event_id = _extract("EVENT_ID", content)
    if not event_id:
        return _escalate_default(
            expected_event_id, "unparseable triage response (missing EVENT_ID)",
        )
    if event_id != expected_event_id:
        return _escalate_default(
            expected_event_id,
            "unparseable triage response (EVENT_ID mismatch: "
            f"expected {expected_event_id[:8]}, got {event_id[:8]})",
        )

    decision_raw = _extract("DECISION", content)
    if not decision_raw:
        return _escalate_default(
            expected_event_id, "unparseable triage response (missing DECISION)",
        )
    decision_norm = decision_raw.lower().strip()
    if decision_norm not in _DECISION_VALUES:
        return _escalate_default(
            expected_event_id,
            f"unparseable triage response (unknown DECISION: {decision_raw!r})",
        )

    reason = _extract("REASON", content) or ""
    confidence_raw = _extract("CONFIDENCE", content) or ""
    confidence_norm = confidence_raw.lower().strip()
    if confidence_norm not in _CONFIDENCE_VALUES:
        # Missing or unknown confidence → treat as low so a genuine
        # high-confidence decision doesn't get inflated.
        confidence_norm = TriageConfidence.LOW.value

    context = _extract("CONTEXT", content) or ""

    decision_enum = TriageDecisionType(decision_norm)
    confidence_enum = TriageConfidence(confidence_norm)

    # forward_with_context requires a non-empty CONTEXT per the Prompt 3
    # protocol. Empty CONTEXT on a forward_with_context reply is a
    # parse failure — escalate.
    if decision_enum is TriageDecisionType.FORWARD_WITH_CONTEXT and not context:
        return _escalate_default(
            expected_event_id,
            "unparseable triage response "
            "(forward_with_context without CONTEXT)",
        )

    return TriageDecision(
        event_id=expected_event_id,
        decision=decision_enum,
        reason=reason,
        confidence=confidence_enum,
        context=context,
    )
