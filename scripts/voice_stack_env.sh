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

# Voice stack environment helper.
#
# Sources sensible defaults and validates required vars for the
# Phase 7 voice stack: voice shim + Unmute Docker stack + audio
# service. Intended to be SOURCED (not executed) so the exports
# land in your current shell:
#
#   source scripts/voice_stack_env.sh
#
# Secrets that can't have defaults (HF token) come from an untracked
# `.env.voice_stack` file at the repo root. If you don't have one,
# the script tells you exactly what to put in it.

# ── Required-but-defaultable ────────────────────────────────────────

# Operator's clone of kyutai-labs/unmute (used by docker-compose.unmute.yml
# build directives). Default ~/unmute matches the path documented in
# DEPLOYMENT.md.
export AGORA_UNMUTE_REPO_DIR="${AGORA_UNMUTE_REPO_DIR:-$HOME/unmute}"

# Shared API key. Same string flows to the shim (auth gate) AND to
# unmute-backend (Bearer for LLM calls — closes the 7.7a §13 gap).
# Default is fine for single-workstation dev; override in
# .env.voice_stack for anything else.
export AGORA_VOICE_SHIM_API_KEY="${AGORA_VOICE_SHIM_API_KEY:-dev-only-not-real-secret}"

# Optional — which agent Unmute pins as its LLM model. Defaults to
# the engineering manager; override here or in .env.voice_stack to
# point voice at a different agent.
export AGORA_DEFAULT_AGENT_ID="${AGORA_DEFAULT_AGENT_ID:-agora-engineering-manager}"

# Force voice-mode on shim requests that don't specify it (F2,
# 2026-06-12). The pinned Unmute commit (4f1e394) cannot send
# extra_body.voice_mode -- its OpenAI client is a plain
# chat.completions.create -- so without this the live voice stack runs
# agents in NON-voice mode: no voice instructions, no
# ack/progress/summary tags, and Unmute reads entire raw replies
# aloud. Requests that DO set extra_body.voice_mode (harnesses, direct
# clients) keep their explicit value. Set 0 to disable; retire when
# upstream Unmute gains extra-field passthrough.
export AGORA_VOICE_SHIM_FORCE_VOICE_MODE="${AGORA_VOICE_SHIM_FORCE_VOICE_MODE:-1}"

# ── Required-no-default (secrets) ───────────────────────────────────

# Source per-operator overrides AFTER the defaults so they can pin
# things like a different HF token without losing the other defaults.
if [[ -f .env.voice_stack ]]; then
    # shellcheck disable=SC1091
    source .env.voice_stack
fi

# ── Validate ───────────────────────────────────────────────────────

_missing=()
[[ -d "$AGORA_UNMUTE_REPO_DIR" ]] || _missing+=("AGORA_UNMUTE_REPO_DIR points at a non-existent path: $AGORA_UNMUTE_REPO_DIR")
[[ -n "$HUGGING_FACE_HUB_TOKEN" ]] || _missing+=("HUGGING_FACE_HUB_TOKEN (not set — needed by moshi-server STT/TTS for HF model pulls)")

if [[ ${#_missing[@]} -gt 0 ]]; then
    echo "voice_stack_env: missing/invalid environment:" >&2
    for m in "${_missing[@]}"; do
        echo "  - $m" >&2
    done
    echo "" >&2
    echo "Fix by creating .env.voice_stack at the repo root with:" >&2
    echo "" >&2
    echo "    export HUGGING_FACE_HUB_TOKEN=hf_..." >&2
    echo "    # Optional overrides:" >&2
    echo "    # export AGORA_UNMUTE_REPO_DIR=\$HOME/some/other/path" >&2
    echo "    # export AGORA_VOICE_SHIM_API_KEY=\$(openssl rand -hex 32)" >&2
    echo "    # export AGORA_DEFAULT_AGENT_ID=agora-programmer" >&2
    echo "" >&2
    echo "(.env.voice_stack is in .gitignore — secrets never leak.)" >&2
    return 1 2>/dev/null || exit 1
fi

# ── Report ─────────────────────────────────────────────────────────

cat >&2 <<EOF
voice_stack_env: exports ready
  AGORA_UNMUTE_REPO_DIR     = $AGORA_UNMUTE_REPO_DIR
  HUGGING_FACE_HUB_TOKEN    = ${HUGGING_FACE_HUB_TOKEN:0:7}…
  AGORA_VOICE_SHIM_API_KEY  = ${AGORA_VOICE_SHIM_API_KEY:0:8}…
  AGORA_DEFAULT_AGENT_ID    = $AGORA_DEFAULT_AGENT_ID
  AGORA_VOICE_SHIM_FORCE_VOICE_MODE = $AGORA_VOICE_SHIM_FORCE_VOICE_MODE
EOF
