#!/usr/bin/env bash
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

# Agora Project Bootstrap Script
# Run this once to set up the project structure and virtual environment.
#
# Usage: bash setup.sh
#
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="python3.12"

echo "=== Agora Project Setup ==="
echo "Project root: $PROJECT_ROOT"
echo ""

# Check Python 3.12
if ! command -v "$PYTHON_BIN" &> /dev/null; then
    echo "ERROR: $PYTHON_BIN not found."
    echo "Install it with: sudo apt install python3.12 python3.12-venv python3.12-dev"
    exit 1
fi

echo "Using: $($PYTHON_BIN --version)"

# Create project directory structure
echo ""
echo "Creating directory structure..."

mkdir -p "$PROJECT_ROOT"/{src/agora/{core,agents,mcp,cli,ui,providers,pm,voice,code},tests/{unit,integration},docs,config/agents,data,scripts}

# Create Python package __init__.py files
touch "$PROJECT_ROOT/src/agora/__init__.py"
touch "$PROJECT_ROOT/src/agora/core/__init__.py"
touch "$PROJECT_ROOT/src/agora/agents/__init__.py"
touch "$PROJECT_ROOT/src/agora/mcp/__init__.py"
touch "$PROJECT_ROOT/src/agora/cli/__init__.py"
touch "$PROJECT_ROOT/src/agora/ui/__init__.py"
touch "$PROJECT_ROOT/tests/__init__.py"
touch "$PROJECT_ROOT/tests/unit/__init__.py"
touch "$PROJECT_ROOT/tests/integration/__init__.py"

# Create virtual environment
echo "Creating virtual environment..."
$PYTHON_BIN -m venv "$PROJECT_ROOT/.venv"
source "$PROJECT_ROOT/.venv/bin/activate"

# Install dependencies (pyproject.toml is the authoritative dependency list)
pip install --upgrade pip
pip install -e "$PROJECT_ROOT[dev]"

echo ""
echo "=== Setup Complete ==="
echo ""
echo "To activate the environment:"
echo "  cd $PROJECT_ROOT && source .venv/bin/activate"
echo ""
echo "To run tests:"
echo "  pytest"
echo ""
echo "To run Agora CLI:"
echo "  agora --help"
echo ""
echo "Directory structure:"
find "$PROJECT_ROOT" -type f -name "*.py" -o -name "*.txt" -o -name "*.toml" -o -name "*.md" -o -name "*.yaml" | sort | head -40
