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

"""Tests for Result Consolidator (autoDream-inspired validation).

Tests preflight checks, response parsing, LLM call integration,
and the daemon's consolidation pipeline.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora.core.consolidator import (
    ConsolidatedResult,
    ConsolidationQuality,
    ResultConsolidator,
    _MAX_RAW_FOR_CONSOLIDATION,
    _MIN_RAW_LENGTH,
)


@pytest.fixture
def consolidator():
    """Create a consolidator for testing."""
    return ResultConsolidator(enabled=True)


@pytest.fixture
def disabled_consolidator():
    return ResultConsolidator(enabled=False)


# ---------------------------------------------------------------------------
# Preflight checks (no LLM call needed)
# ---------------------------------------------------------------------------


class TestPreflightChecks:
    async def test_empty_output_returns_low_quality(self, consolidator):
        result = await consolidator.consolidate(
            original_prompt="Summarize something",
            raw_output="",
        )
        assert result.quality == ConsolidationQuality.LOW
        assert result.confidence == 0.0
        assert "empty_output" in result.warnings

    async def test_whitespace_only_returns_low_quality(self, consolidator):
        result = await consolidator.consolidate(
            original_prompt="Summarize",
            raw_output="   \n\t  \n  ",
        )
        assert result.quality == ConsolidationQuality.LOW
        assert "empty_output" in result.warnings

    async def test_too_short_output(self, consolidator):
        result = await consolidator.consolidate(
            original_prompt="Summarize",
            raw_output="Ok",
        )
        assert result.quality == ConsolidationQuality.LOW
        assert result.confidence == 0.1
        assert "output_too_short" in result.warnings


class TestDisabledConsolidator:
    async def test_disabled_passes_through(self, disabled_consolidator):
        result = await disabled_consolidator.consolidate(
            original_prompt="Task",
            raw_output="The full raw output here",
        )
        assert result.summary == "The full raw output here"
        assert result.quality == ConsolidationQuality.HIGH
        assert result.confidence == 1.0
        assert "consolidation_disabled" in result.warnings


# ---------------------------------------------------------------------------
# Response parsing (unit tests for _parse_consolidation)
# ---------------------------------------------------------------------------


class TestParseConsolidation:
    def test_well_formed_response(self, consolidator):
        llm_response = (
            "QUALITY: high\n"
            "CONFIDENCE: 0.9\n"
            "SUMMARY:\n"
            "The PR adds a new caching layer that reduces DB queries by 40%.\n"
            "Key changes are in cache.py and middleware.py.\n"
            "WARNINGS:\n"
            "none"
        )
        result = consolidator._parse_consolidation(
            llm_response, "raw stuff", was_truncated=False,
        )
        assert result.quality == ConsolidationQuality.HIGH
        assert result.confidence == 0.9
        assert "caching layer" in result.summary
        assert result.warnings == []

    def test_medium_quality_with_warnings(self, consolidator):
        llm_response = (
            "QUALITY: medium\n"
            "CONFIDENCE: 0.5\n"
            "SUMMARY:\n"
            "Partial answer about deployment.\n"
            "WARNINGS:\n"
            "Missing details about rollback procedure\n"
            "No mention of monitoring setup"
        )
        result = consolidator._parse_consolidation(
            llm_response, "raw", was_truncated=False,
        )
        assert result.quality == ConsolidationQuality.MEDIUM
        assert result.confidence == 0.5
        assert len(result.warnings) == 2
        assert "rollback" in result.warnings[0]

    def test_low_quality_detection(self, consolidator):
        llm_response = (
            "QUALITY: low\n"
            "CONFIDENCE: 0.1\n"
            "SUMMARY:\n"
            "The output doesn't address the original task.\n"
            "WARNINGS:\n"
            "Off-topic response"
        )
        result = consolidator._parse_consolidation(
            llm_response, "raw", was_truncated=False,
        )
        assert result.quality == ConsolidationQuality.LOW
        assert result.confidence == 0.1

    def test_empty_summary_falls_back_to_raw(self, consolidator):
        llm_response = "QUALITY: high\nCONFIDENCE: 0.8\nSUMMARY:\nWARNINGS:\nnone"
        result = consolidator._parse_consolidation(
            llm_response, "the raw output", was_truncated=False,
        )
        assert result.summary == "the raw output"
        assert result.quality == ConsolidationQuality.FAILED
        assert "consolidation_parse_empty" in result.warnings

    def test_truncation_flag_carried(self, consolidator):
        llm_response = (
            "QUALITY: high\n"
            "CONFIDENCE: 0.7\n"
            "SUMMARY:\n"
            "Good result.\n"
            "WARNINGS:\n"
            "none"
        )
        result = consolidator._parse_consolidation(
            llm_response, "raw", was_truncated=True,
        )
        assert result.was_truncated is True
        assert "raw_output_truncated" in result.warnings

    def test_confidence_clamped(self, consolidator):
        llm_response = "QUALITY: high\nCONFIDENCE: 5.0\nSUMMARY:\nGood.\nWARNINGS:\nnone"
        result = consolidator._parse_consolidation(
            llm_response, "raw", was_truncated=False,
        )
        assert result.confidence == 1.0

    def test_garbage_response_falls_back(self, consolidator):
        """If the LLM produces unparseable output, fall back to raw."""
        result = consolidator._parse_consolidation(
            "I don't understand the format you want.",
            "the raw output",
            was_truncated=False,
        )
        # No SUMMARY section found → falls back to raw
        assert result.summary == "the raw output"
        assert result.quality == ConsolidationQuality.FAILED

    def test_inline_summary_content(self, consolidator):
        """SUMMARY: with content on the same line."""
        llm_response = (
            "QUALITY: high\n"
            "CONFIDENCE: 0.85\n"
            "SUMMARY: The deployment was successful.\n"
            "WARNINGS: none"
        )
        result = consolidator._parse_consolidation(
            llm_response, "raw", was_truncated=False,
        )
        assert result.summary == "The deployment was successful."
        assert result.quality == ConsolidationQuality.HIGH


# ---------------------------------------------------------------------------
# Full consolidation with mocked LLM
# ---------------------------------------------------------------------------


class TestConsolidateWithMockedLLM:
    async def test_successful_consolidation(self, consolidator):
        """Mock Ollama returning a well-formed consolidation."""
        mock_response = (
            "QUALITY: high\n"
            "CONFIDENCE: 0.85\n"
            "SUMMARY:\n"
            "Sprint velocity was 42 points across 8 stories.\n"
            "WARNINGS:\n"
            "none"
        )
        with patch("agora.core.consolidator.httpx.AsyncClient") as MockClient:
            mock_instance = AsyncMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": mock_response}
            mock_resp.raise_for_status = lambda: None
            mock_instance.post.return_value = mock_resp
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await consolidator.consolidate(
                original_prompt="Summarize sprint results",
                raw_output="We completed 8 stories totaling 42 story points this sprint.",
                task_type="summarize",
            )

        assert result.quality == ConsolidationQuality.HIGH
        assert result.confidence == 0.85
        assert "42 points" in result.summary
        assert result.raw_output == "We completed 8 stories totaling 42 story points this sprint."

    async def test_llm_failure_falls_back_to_raw(self, consolidator):
        """If Ollama is down, fall back to raw output with FAILED quality."""
        with patch("agora.core.consolidator.httpx.AsyncClient") as MockClient:
            mock_instance = AsyncMock()
            mock_instance.post.side_effect = Exception("Connection refused")
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await consolidator.consolidate(
                original_prompt="Task",
                raw_output="The raw result that should be preserved",
            )

        assert result.quality == ConsolidationQuality.FAILED
        assert result.summary == "The raw result that should be preserved"
        assert any("consolidation_error" in w for w in result.warnings)

    async def test_long_output_truncated(self, consolidator):
        """Raw output exceeding limit should be truncated for consolidation."""
        long_output = "x" * (_MAX_RAW_FOR_CONSOLIDATION + 1000)

        mock_response = (
            "QUALITY: medium\n"
            "CONFIDENCE: 0.6\n"
            "SUMMARY:\n"
            "Long document summarized.\n"
            "WARNINGS:\n"
            "Output was truncated"
        )
        with patch("agora.core.consolidator.httpx.AsyncClient") as MockClient:
            mock_instance = AsyncMock()
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": mock_response}
            mock_resp.raise_for_status = lambda: None
            mock_instance.post.return_value = mock_resp
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await consolidator.consolidate(
                original_prompt="Summarize",
                raw_output=long_output,
            )

        assert result.was_truncated is True
        assert "raw_output_truncated" in result.warnings
        # Verify the prompt sent to Ollama was truncated
        call_args = mock_instance.post.call_args
        sent_prompt = call_args[1]["json"]["prompt"]
        assert "[... truncated]" in sent_prompt


# ---------------------------------------------------------------------------
# Daemon integration — consolidated delivery
# ---------------------------------------------------------------------------


class TestDaemonConsolidatedDelivery:
    """Test that the daemon uses consolidation before delivering."""

    async def test_high_quality_delivers_summary(
        self, db, bus, task_manager,
    ):
        """High quality consolidation → summary delivered."""
        from agora.core.local_tasks import LocalTaskDaemon

        mock_consolidator = AsyncMock(spec=ResultConsolidator)
        mock_consolidator.consolidate.return_value = ConsolidatedResult(
            summary="Clean summary of the result",
            raw_output="verbose raw output...",
            quality=ConsolidationQuality.HIGH,
            confidence=0.9,
        )

        daemon = LocalTaskDaemon(db, bus, task_manager, mock_consolidator)

        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Summarize PR",
        )
        await task_manager.claim_task(task.task_id, "test-model")
        await task_manager.complete_task(task.task_id, "verbose raw output...")

        await daemon._deliver_result(task.task_id)

        pending = await bus.get_pending("agent-a")
        assert len(pending) == 1
        assert "Clean summary of the result" in pending[0].content
        assert "get_local_task_result" in pending[0].content
        assert pending[0].metadata["consolidation_quality"] == "high"
        assert pending[0].metadata["consolidation_confidence"] == 0.9

    async def test_low_quality_adds_warning_prefix(
        self, db, bus, task_manager,
    ):
        """Low quality consolidation → warning prefix in content."""
        from agora.core.local_tasks import LocalTaskDaemon

        mock_consolidator = AsyncMock(spec=ResultConsolidator)
        mock_consolidator.consolidate.return_value = ConsolidatedResult(
            summary="Sketchy result",
            raw_output="raw",
            quality=ConsolidationQuality.LOW,
            confidence=0.1,
            warnings=["off_topic"],
        )

        daemon = LocalTaskDaemon(db, bus, task_manager, mock_consolidator)

        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Task",
        )
        await task_manager.claim_task(task.task_id, "model")
        await task_manager.complete_task(task.task_id, "raw")

        await daemon._deliver_result(task.task_id)

        pending = await bus.get_pending("agent-a")
        assert len(pending) == 1
        assert "low quality" in pending[0].content.lower()
        assert "skepticism" in pending[0].content.lower()
        assert pending[0].metadata["consolidation_quality"] == "low"

    async def test_failed_consolidation_delivers_raw(
        self, db, bus, task_manager,
    ):
        """Failed consolidation → raw output with warning prefix."""
        from agora.core.local_tasks import LocalTaskDaemon

        mock_consolidator = AsyncMock(spec=ResultConsolidator)
        mock_consolidator.consolidate.return_value = ConsolidatedResult(
            summary="",
            raw_output="the important raw result",
            quality=ConsolidationQuality.FAILED,
            confidence=0.0,
            warnings=["consolidation_error: timeout"],
        )

        daemon = LocalTaskDaemon(db, bus, task_manager, mock_consolidator)

        task = await task_manager.create_task(
            requesting_agent="agent-a", prompt="Task",
        )
        await task_manager.claim_task(task.task_id, "model")
        await task_manager.complete_task(task.task_id, "the important raw result")

        await daemon._deliver_result(task.task_id)

        pending = await bus.get_pending("agent-a")
        assert len(pending) == 1
        # Failed consolidation delivers raw output
        assert "the important raw result" in pending[0].content
        assert "consolidation failed" in pending[0].content.lower()
        assert pending[0].metadata["consolidation_quality"] == "failed"
