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

"""Tests for the Mission Control shadow-corpus parser
(Mission Control brief, Unit 4).

Pure-Python, no Qt: ``parse_decision_corpus`` reads a JSONL fixture and
returns the gate-2 training summary; missing files yield ``None`` (the
card renders "corpus: n/a"). Also covers the header label formatter and
env-based path resolution.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from agora.ui.widgets.mission_control import (
    CORPUS_PATH_ENV_VAR,
    DEFAULT_CORPUS_PATH,
    _corpus_label,
    parse_decision_corpus,
    resolve_corpus_path,
)

_NOW = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
_NOW_TS = _NOW.timestamp()


def _write_jsonl(path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def _gate2(verdict: str, *, ts: float, mode: str | None = None) -> dict:
    rec = {"kind": "decision", "gate": "gate2", "verdict": verdict, "ts": ts}
    if mode is not None:
        rec["mode"] = mode
    return rec


def _gate1(*, ts: float) -> dict:
    return {"kind": "decision", "gate": "gate1", "verdict": "SILENT", "ts": ts}


# ---------------------------------------------------------------------------
# parse_decision_corpus
# ---------------------------------------------------------------------------


class TestParse:
    def test_missing_file_returns_none(self, tmp_path):
        assert parse_decision_corpus(tmp_path / "nope.jsonl") is None

    def test_counts_gate2_only(self, tmp_path):
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [
            _gate2("LOCAL", ts=_NOW_TS),
            _gate2("ESCALATE", ts=_NOW_TS),
            _gate1(ts=_NOW_TS),          # not gate2 → excluded from total
            {"kind": "outcome", "ts": _NOW_TS},  # not a decision
        ])
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["total_gate2"] == 2

    def test_local_escalate_split(self, tmp_path):
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [
            _gate2("LOCAL", ts=_NOW_TS),
            _gate2("LOCAL", ts=_NOW_TS),
            _gate2("LOCAL", ts=_NOW_TS),
            _gate2("ESCALATE", ts=_NOW_TS),
        ])
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["local_pct"] == pytest.approx(75.0)
        assert summary["escalate_pct"] == pytest.approx(25.0)

    def test_split_zero_when_no_decisive_verdicts(self, tmp_path):
        f = tmp_path / "log.jsonl"
        # gate2 rows whose verdict is neither LOCAL nor ESCALATE.
        _write_jsonl(f, [
            _gate2("BACKCHANNEL", ts=_NOW_TS),
        ])
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["total_gate2"] == 1
        assert summary["local_pct"] == 0.0
        assert summary["escalate_pct"] == 0.0

    def test_shadow_rows_counted(self, tmp_path):
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [
            _gate2("LOCAL", ts=_NOW_TS, mode="shadow"),
            _gate2("ESCALATE", ts=_NOW_TS, mode="live"),
            _gate2("LOCAL", ts=_NOW_TS, mode="shadow"),
        ])
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["shadow_rows"] == 2

    def test_turns_24h_windowed(self, tmp_path):
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [
            _gate2("LOCAL", ts=_NOW_TS - 3600),         # 1h ago — in
            _gate2("ESCALATE", ts=_NOW_TS - 23 * 3600),  # 23h ago — in
            _gate2("LOCAL", ts=_NOW_TS - 30 * 3600),     # 30h ago — out
        ])
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["total_gate2"] == 3
        assert summary["turns_24h"] == 2

    def test_malformed_lines_skipped(self, tmp_path):
        f = tmp_path / "log.jsonl"
        f.write_text(
            json.dumps(_gate2("LOCAL", ts=_NOW_TS)) + "\n"
            + "this is not json\n"
            + "\n"
            + json.dumps(_gate2("ESCALATE", ts=_NOW_TS)) + "\n"
        )
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["total_gate2"] == 2

    def test_empty_file(self, tmp_path):
        f = tmp_path / "log.jsonl"
        f.write_text("")
        summary = parse_decision_corpus(f, now=_NOW)
        assert summary["total_gate2"] == 0
        assert summary["shadow_rows"] == 0
        assert summary["turns_24h"] == 0


# ---------------------------------------------------------------------------
# _corpus_label
# ---------------------------------------------------------------------------


class TestCorpusLabel:
    def test_none_is_na(self):
        assert _corpus_label(None) == "corpus: n/a"

    def test_populated(self):
        label = _corpus_label({
            "total_gate2": 18, "shadow_rows": 1,
            "local_pct": 61.1, "escalate_pct": 38.9, "turns_24h": 2,
        })
        assert "18 gate-2" in label
        assert "1 shadow" in label
        assert "61% local" in label
        assert "2 in 24h" in label


# ---------------------------------------------------------------------------
# resolve_corpus_path
# ---------------------------------------------------------------------------


class TestResolvePath:
    def test_default(self, monkeypatch):
        monkeypatch.delenv(CORPUS_PATH_ENV_VAR, raising=False)
        assert resolve_corpus_path() == DEFAULT_CORPUS_PATH

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv(CORPUS_PATH_ENV_VAR, "/tmp/custom.jsonl")
        assert resolve_corpus_path() == "/tmp/custom.jsonl"


# ---------------------------------------------------------------------------
# Widget integration — corpus flows to snapshot + provider annotations
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _reset_registry():
    from agora.ui_context.registry import reset_registry_for_tests
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


def _widget_with_corpus(corpus_path):
    from agora.ui.widgets.mission_control import MissionControl
    sm = MagicMock()
    sm.list_all = AsyncMock(return_value=[])
    dm = MagicMock()
    dm.list_all = AsyncMock(return_value=[])
    em = MagicMock()
    em.list_recent = AsyncMock(return_value=[])
    em.count_active = AsyncMock(return_value=0)
    w = MissionControl(
        schedule_manager=sm,
        dispatch_rule_manager=dm,
        execution_manager=em,
        corpus_path=str(corpus_path),
    )
    w.stop()
    return w


class TestWidgetCorpusIntegration:
    def test_snapshot_carries_corpus_and_provider_surfaces_it(
        self, qapp, tmp_path,
    ):
        pytest.importorskip("PySide6.QtWidgets")
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [
            _gate2("LOCAL", ts=datetime.now(UTC).timestamp()),
            _gate2("ESCALATE", ts=datetime.now(UTC).timestamp(), mode="shadow"),
        ])
        w = _widget_with_corpus(f)

        async def _drive():
            await w.refresh()
            node = w.context_serialize(detail="summary")
            return w._shadow_corpus, node

        corpus, node = asyncio.new_event_loop().run_until_complete(_drive())
        assert corpus["total_gate2"] == 2
        assert corpus["shadow_rows"] == 1
        # The provider surfaces the same numbers the screen shows.
        assert node.annotations["shadow_corpus"]["total_gate2"] == 2

    def test_missing_corpus_yields_none_not_error(self, qapp, tmp_path):
        pytest.importorskip("PySide6.QtWidgets")
        w = _widget_with_corpus(tmp_path / "does-not-exist.jsonl")

        async def _drive():
            await w.refresh()
            return w._shadow_corpus, w.context_serialize(detail="summary")

        corpus, node = asyncio.new_event_loop().run_until_complete(_drive())
        assert corpus is None
        assert "shadow_corpus" not in node.annotations

    def test_mtime_cache_avoids_reparse(self, qapp, tmp_path):
        pytest.importorskip("PySide6.QtWidgets")
        f = tmp_path / "log.jsonl"
        _write_jsonl(f, [_gate2("LOCAL", ts=datetime.now(UTC).timestamp())])
        w = _widget_with_corpus(f)

        async def _drive():
            # refresh() populates self._shadow_corpus from the first
            # parse. A subsequent _load_corpus with unchanged mtime must
            # return that SAME object (identity) — no re-parse.
            await w.refresh()
            cached = w._shadow_corpus
            again = w._load_corpus()
            return cached, again

        cached, again = asyncio.new_event_loop().run_until_complete(_drive())
        assert cached is not None
        assert again is cached
