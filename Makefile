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

# Agora — development shortcuts
# Usage: make test, make lint, make chat, etc.

.PHONY: install-desktop test test-quick test-integration lint lint-fix type-check clean chat status agents bus reinstall voice-compliance voice-stress

# Override PYTHONPATH to avoid ROS plugin conflicts
export PYTHONPATH :=

# Qt tests must not open real windows / QtWebEngine on the desktop session
# (an unset display or GPU context can abort the interpreter).
export QT_QPA_PLATFORM := offscreen

test:
	.venv/bin/python -m pytest tests/ -v

test-quick:
	.venv/bin/python -m pytest tests/ -q

# Phase 7.7c — live-stack integration tests. Requires Postgres + voice
# shim + Unmute Docker stack to be up. The PYTHONPATH empty-assignment
# at the top of this Makefile clears ROS's Python 3.10 site-packages
# leak from /opt/ros/humble so the pytest plugin loader doesn't trip
# on incompatible hooks (cf. `pyproject.toml` addopts).
test-integration:
	.venv/bin/python -m pytest tests/integration -m integration -v $(ARGS)

voice-compliance:
	.venv/bin/python scripts/voice_compliance.py

voice-stress:
	.venv/bin/python scripts/voice_stress.py

lint:
	.venv/bin/python -m ruff check src/ tests/

lint-fix:
	.venv/bin/python -m ruff check --fix src/ tests/

type-check:
	.venv/bin/python -m mypy src/agora/

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .pytest_cache .mypy_cache

reinstall:
	.venv/bin/pip install -e ".[dev]" --quiet

chat:
	@echo "Usage: make chat AGENT=engineering-manager"
	@echo "       make chat AGENT=programmer"
	.venv/bin/agora chat $(AGENT)

status:
	.venv/bin/agora status

agents:
	.venv/bin/agora agents

bus:
	.venv/bin/agora bus list

# Install the desktop launcher with this checkout's path filled in.
install-desktop:
	mkdir -p $(HOME)/.local/share/applications
	sed "s|@AGORA_DIR@|$(CURDIR)|g" agora.desktop > $(HOME)/.local/share/applications/agora.desktop
	@echo "Installed $(HOME)/.local/share/applications/agora.desktop"
