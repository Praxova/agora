# Agora — development shortcuts
# Usage: make test, make lint, make chat, etc.

.PHONY: test test-quick test-integration lint lint-fix type-check clean chat status agents bus reinstall voice-compliance voice-stress

# Override PYTHONPATH to avoid ROS plugin conflicts
export PYTHONPATH :=

test:
	cd /home/alton/projects/agora && .venv/bin/python -m pytest tests/ -v

test-quick:
	cd /home/alton/projects/agora && .venv/bin/python -m pytest tests/ -q

# Phase 7.7c — live-stack integration tests. Requires Postgres + voice
# shim + Unmute Docker stack to be up. The PYTHONPATH empty-assignment
# at the top of this Makefile clears ROS's Python 3.10 site-packages
# leak from /opt/ros/humble so the pytest plugin loader doesn't trip
# on incompatible hooks (cf. `pyproject.toml` addopts).
test-integration:
	cd /home/alton/projects/agora && \
		.venv/bin/python -m pytest tests/integration -m integration -v $(ARGS)

voice-compliance:
	cd /home/alton/projects/agora && .venv/bin/python scripts/voice_compliance.py

voice-stress:
	cd /home/alton/projects/agora && .venv/bin/python scripts/voice_stress.py

lint:
	cd /home/alton/projects/agora && .venv/bin/python -m ruff check src/ tests/

lint-fix:
	cd /home/alton/projects/agora && .venv/bin/python -m ruff check --fix src/ tests/

type-check:
	cd /home/alton/projects/agora && .venv/bin/python -m mypy src/agora/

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
