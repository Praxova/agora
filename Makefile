# Agora — development shortcuts
# Usage: make test, make lint, make chat, etc.

.PHONY: test lint type-check clean chat status

# Override PYTHONPATH to avoid ROS plugin conflicts
export PYTHONPATH :=

test:
	cd /home/alton/projects/agora && .venv/bin/python -m pytest tests/ -v

test-quick:
	cd /home/alton/projects/agora && .venv/bin/python -m pytest tests/ -q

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
