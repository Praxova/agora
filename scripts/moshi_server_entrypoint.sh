#!/bin/bash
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

# Override for upstream services/moshi-server/start_moshi_server_public.sh.
#
# Bind-mounted into the moshi-server container at
# /app/start_moshi_server_public.sh (the path the upstream
# ENTRYPOINT references) by docker-compose.unmute.yml.
#
# Why this override exists
# ------------------------
# Upstream's script calls:
#
#   uvx --from 'huggingface_hub[cli]' huggingface-cli login --token $HF_TOKEN
#
# HuggingFace turned `huggingface-cli` into a hint-only no-op in 2026;
# the legacy command now prints a "use `hf` instead" warning and exits
# non-zero. Combined with the script's `set -e`, the container aborts
# at that step in a tight restart loop and never reaches `cargo
# install` or the moshi-server binary.
#
# This override:
#   - exports HF_TOKEN so the Rust hf-hub crate inside moshi-server
#     reads the credential straight from the env (the load-bearing
#     channel for actual model downloads);
#   - calls `hf auth login` as a belt-and-braces measure for any code
#     path that still expects the on-disk credential file.
#
# Remove this override (and the bind mount in docker-compose.unmute.yml)
# when upstream switches to `hf auth login`. Tracked in §13 of
# docs/phase7_voice_redesign.md.

set -ex

export LD_LIBRARY_PATH=$(python3 -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')
export HF_TOKEN="${HUGGING_FACE_HUB_TOKEN}"

# Best-effort persistent login; the env var is the real workhorse.
hf auth login --token "$HF_TOKEN" 2>/dev/null || true

CARGO_TARGET_DIR=/app/target cargo install --features cuda moshi-server@0.6.4

/root/.cargo/bin/moshi-server "$@"
